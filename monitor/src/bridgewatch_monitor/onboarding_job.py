"""Start a repository's onboarding review right away, as its own Kubernetes Job.

The webhook queues an onboarding message when a repository connects (see
``installations.sync_repository``). Without this module, the message waits
for the hourly pipeline. With it, the webhook also asks Kubernetes for a
one-off Job that runs only the worker, only for that repository's
onboarding message, so the review starts within seconds of connecting.

The Job is built from the ``pipeline`` CronJob's own template, so it runs
the same worker image, settings, secrets and storage as the hourly run, with
no second copy of that configuration to keep in step. The monitor and
ingest steps (and the Cloud SQL proxy that only ingest uses) are removed:
the worker reaches the database through the API, over HTTP.

Enabled by ``BRIDGEWATCH_ONBOARDING_CRONJOB`` (the CronJob's name), which
only the cluster sets. Elsewhere (a laptop, tests) nothing is started and
the hourly run handles the message. A failure here is logged and never
raised: the message is already queued, so the worst case is the old
behavior (the next hourly run reviews it).

Talks to the Kubernetes API directly with the pod's service account
(mounted by Kubernetes at ``/var/run/secrets/kubernetes.io/serviceaccount``);
a Role in ``k8s/webhook.yaml`` lets that account read the one CronJob and
create Jobs in this namespace, nothing more.
"""

from __future__ import annotations

import copy
import logging
import os
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

CRONJOB_VARIABLE = "BRIDGEWATCH_ONBOARDING_CRONJOB"
ACCOUNT_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
WORKER_CONTAINER = "worker"
# Finished onboarding Jobs (and their pods, logs) are deleted after a day.
TTL_SECONDS = 86_400
# One onboarding review; the hourly run's 3-hour limit is far more than needed.
DEADLINE_SECONDS = 3_600
TIMEOUT_SECONDS = 10.0


def onboarding_job(cronjob: dict[str, Any], repository: str) -> dict[str, Any]:
    """Build the Job manifest for one repository's onboarding review from the CronJob.

    Raises:
        ValueError: The CronJob has no worker container to run.
    """
    spec = copy.deepcopy(cronjob["spec"]["jobTemplate"]["spec"])
    pod = spec["template"]["spec"]
    # Only the worker: no monitor, no ingest, no database proxy.
    pod.pop("initContainers", None)
    workers = [container for container in pod.get("containers", []) if container.get("name") == WORKER_CONTAINER]
    if not workers:
        raise ValueError(f"the CronJob has no {WORKER_CONTAINER!r} container")
    worker = workers[0]
    pod["containers"] = [worker]
    outbox = _option(worker.get("command", []), "--outbox") or "/data/monitor/outbox"
    worker["command"] = [
        "bridgewatch-agent-analyze", "--outbox", outbox,
        "--repository", repository, "--onboarding", "--limit", "1",
    ]
    spec["ttlSecondsAfterFinished"] = TTL_SECONDS
    spec["activeDeadlineSeconds"] = DEADLINE_SECONDS
    spec["backoffLimit"] = 0
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            # Kubernetes appends a random suffix: one Job per connection.
            "generateName": "onboarding-",
            "labels": {"app.kubernetes.io/name": "onboarding", "app.kubernetes.io/part-of": "bridgewatch"},
            # A label value can't hold "/", an annotation can.
            "annotations": {"bridgewatch.dev/repository": repository},
        },
        "spec": spec,
    }


def launch_onboarding(repository: str, *, client: httpx.Client | None = None) -> str | None:
    """Start the onboarding Job for ``repository``; return its name, or ``None`` if not started."""
    cronjob_name = os.environ.get(CRONJOB_VARIABLE, "").strip()
    if not cronjob_name:
        return None
    host, port = os.environ.get("KUBERNETES_SERVICE_HOST"), os.environ.get("KUBERNETES_SERVICE_PORT", "443")
    try:
        token = (ACCOUNT_DIR / "token").read_text().strip()
        namespace = (ACCOUNT_DIR / "namespace").read_text().strip()
    except OSError as error:
        logger.warning("onboarding job for %s not started: no service account (%s)", repository, error)
        return None
    if not host:
        logger.warning("onboarding job for %s not started: not running in Kubernetes", repository)
        return None
    http = client or httpx.Client(
        base_url=f"https://{host}:{port}", verify=str(ACCOUNT_DIR / "ca.crt"), timeout=TIMEOUT_SECONDS
    )
    headers = {"Authorization": f"Bearer {token}"}
    try:
        response = http.get(f"/apis/batch/v1/namespaces/{namespace}/cronjobs/{cronjob_name}", headers=headers)
        response.raise_for_status()
        manifest = onboarding_job(response.json(), repository)
        response = http.post(f"/apis/batch/v1/namespaces/{namespace}/jobs", headers=headers, json=manifest)
        response.raise_for_status()
        name = response.json()["metadata"]["name"]
    except (httpx.HTTPError, KeyError, ValueError) as error:
        logger.warning("onboarding job for %s not started (the hourly run will review it): %s", repository, error)
        return None
    finally:
        if client is None:
            http.close()
    logger.info("started onboarding job %s for %s", name, repository)
    return name


def _option(command: list[str], flag: str) -> str | None:
    """The value after ``flag`` in a command list, if any."""
    for index, part in enumerate(command[:-1]):
        if part == flag:
            return command[index + 1]
    return None
