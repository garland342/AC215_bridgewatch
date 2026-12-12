"""Tests for starting a repository's onboarding review as its own Kubernetes Job."""

import json

import httpx
import pytest

from bridgewatch_monitor import onboarding_job
from bridgewatch_monitor.onboarding_job import launch_onboarding

CRONJOB = {"spec": {"jobTemplate": {"spec": {
    "backoffLimit": 0,
    "activeDeadlineSeconds": 10800,
    "template": {
        "metadata": {"annotations": {"gke-gcsfuse/volumes": "true"}},
        "spec": {
            "serviceAccountName": "pipeline",
            "initContainers": [{"name": "cloud-sql-proxy"}, {"name": "monitor"}, {"name": "ingest"}],
            "containers": [{
                "name": "worker", "image": "agent:abc",
                "command": ["bridgewatch-agent-analyze", "--outbox", "/data/monitor/outbox", "--limit", "3"],
                "env": [{"name": "BRIDGEWATCH_APP_ID", "value": "1"}],
            }],
            "volumes": [{"name": "state"}],
        },
    },
}}}}


def test_the_job_runs_only_the_worker_for_one_repository():
    job = onboarding_job.onboarding_job(CRONJOB, "acme/app")
    pod = job["spec"]["template"]["spec"]
    assert "initContainers" not in pod
    (worker,) = pod["containers"]
    assert worker["command"] == ["bridgewatch-agent-analyze", "--outbox", "/data/monitor/outbox",
                                 "--repository", "acme/app", "--onboarding", "--limit", "1"]
    # Everything else is the hourly run's: image, settings, account, storage.
    assert worker["image"] == "agent:abc" and worker["env"] == [{"name": "BRIDGEWATCH_APP_ID", "value": "1"}]
    assert pod["serviceAccountName"] == "pipeline" and pod["volumes"] == [{"name": "state"}]
    assert job["spec"]["template"]["metadata"]["annotations"] == {"gke-gcsfuse/volumes": "true"}
    assert job["metadata"]["generateName"] == "onboarding-"
    assert job["metadata"]["annotations"] == {"bridgewatch.dev/repository": "acme/app"}
    assert job["spec"]["ttlSecondsAfterFinished"] == 86400
    assert CRONJOB["spec"]["jobTemplate"]["spec"]["template"]["spec"]["initContainers"]  # input untouched


def test_a_cronjob_without_a_worker_is_refused():
    broken = json.loads(json.dumps(CRONJOB))
    broken["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"] = [{"name": "other"}]
    with pytest.raises(ValueError):
        onboarding_job.onboarding_job(broken, "acme/app")


@pytest.fixture
def in_cluster(tmp_path, monkeypatch):
    (tmp_path / "token").write_text("sa-token\n")
    (tmp_path / "namespace").write_text("bridgewatch\n")
    monkeypatch.setattr(onboarding_job, "ACCOUNT_DIR", tmp_path)
    monkeypatch.setenv("BRIDGEWATCH_ONBOARDING_CRONJOB", "pipeline")
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")


def test_launch_reads_the_cronjob_and_creates_the_job(in_cluster):
    requests = []

    def handler(request):
        requests.append((request.method, request.url.path, request.headers["Authorization"]))
        if request.method == "GET":
            return httpx.Response(200, json=CRONJOB)
        body = json.loads(request.content)
        assert body["kind"] == "Job"
        return httpx.Response(201, json={"metadata": {"name": "onboarding-x7k2p"}})

    client = httpx.Client(base_url="https://k8s", transport=httpx.MockTransport(handler))
    assert launch_onboarding("acme/app", client=client) == "onboarding-x7k2p"
    assert requests == [
        ("GET", "/apis/batch/v1/namespaces/bridgewatch/cronjobs/pipeline", "Bearer sa-token"),
        ("POST", "/apis/batch/v1/namespaces/bridgewatch/jobs", "Bearer sa-token"),
    ]


def test_launch_failures_never_raise(in_cluster):
    client = httpx.Client(base_url="https://k8s", transport=httpx.MockTransport(lambda r: httpx.Response(403)))
    assert launch_onboarding("acme/app", client=client) is None


def test_outside_the_cluster_nothing_is_started(monkeypatch):
    monkeypatch.delenv("BRIDGEWATCH_ONBOARDING_CRONJOB", raising=False)
    assert launch_onboarding("acme/app") is None
