"""Provision identities, deploy authenticated Cloud Run, and save real evidence.

Subprocesses receive argument lists, and passwords/tokens are never printed.
All mutating commands support --dry-run. preflight only reads cloud metadata.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
APIS = ["aiplatform.googleapis.com", "run.googleapis.com", "cloudbuild.googleapis.com",
        "artifactregistry.googleapis.com", "secretmanager.googleapis.com", "sqladmin.googleapis.com",
        "cloudresourcemanager.googleapis.com", "logging.googleapis.com"]


def run(arguments: list[str], *, dry_run: bool = False, capture: bool = False):
    if dry_run:
        print(json.dumps({"command": arguments, "dry_run": True}))
        return ""
    result = subprocess.run(arguments, cwd=ROOT, check=True, text=True, capture_output=capture)
    return result.stdout.strip() if capture else ""


def gcloud_json(arguments: list[str]):
    return json.loads(run(["gcloud", *arguments, "--format=json", "--quiet"], capture=True))


def identity(project: str, kind: str) -> str:
    return f"bridgewatch-{kind}@{project}.iam.gserviceaccount.com"


def preflight(args):
    report = {"checked_at": datetime.now(timezone.utc).isoformat(), "project": args.project,
              "success": False, "checks": {}, "errors": []}
    for name, arguments in (
        ("billing", ["billing", "projects", "describe", args.project]),
        ("sql", ["sql", "instances", "describe", args.sql_instance, "--project", args.project]),
        ("apis", ["services", "list", "--enabled", "--project", args.project]),
    ):
        try:
            value = gcloud_json(arguments)
            if name == "billing":
                enabled = bool(value.get("billingEnabled"))
                report["checks"][name] = {"billing_enabled": enabled}
                if not enabled:
                    report["errors"].append("Project billing is not enabled/open")
            elif name == "sql":
                report["checks"][name] = {"state": value.get("state"),
                                          "suspension_reason": value.get("suspensionReason", [])}
                if value.get("state") != "RUNNABLE" or value.get("suspensionReason"):
                    report["errors"].append("Cloud SQL is not RUNNABLE or has suspension reasons")
            else:
                enabled = {item.get("config", {}).get("name", "") for item in value}
                missing = sorted(set(APIS) - enabled)
                report["checks"][name] = {"missing": missing}
                if missing:
                    report["errors"].append("Required Google Cloud APIs are not enabled")
        except subprocess.CalledProcessError as error:
            # gcloud read failures cannot turn into evidence of a running service.
            report["errors"].append(f"{name}: gcloud read failed (exit {error.returncode}); check account authentication/permissions")
    report["success"] = not report["errors"]
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return 0 if report["success"] else 1


def setup(args):
    run(["gcloud", "services", "enable", *APIS, "--project", args.project, "--quiet"], dry_run=args.dry_run)
    def apply(arguments):
        # Fresh service accounts can take a moment to propagate to Storage IAM.
        for attempt in range(4):
            try:
                return run([*arguments, "--format=none"], dry_run=args.dry_run, capture=True)
            except subprocess.CalledProcessError:
                if attempt == 3:
                    raise
                time.sleep(5 * (attempt + 1))

    accounts = {kind: identity(args.project, kind) for kind in ("api", "pipeline")}
    for kind, email in accounts.items():
        exists = False
        if not args.dry_run:
            try:
                run(["gcloud", "iam", "service-accounts", "describe", email,
                     "--project", args.project, "--format=value(email)"], capture=True)
                exists = True
            except subprocess.CalledProcessError:
                pass
        if not exists:
            apply(["gcloud", "iam", "service-accounts", "create", f"bridgewatch-{kind}",
                   "--project", args.project, "--display-name", f"Bridgewatch {kind}"])
        for role in ("roles/aiplatform.user", "roles/cloudsql.client"):
            apply(["gcloud", "projects", "add-iam-policy-binding", args.project,
                   "--member", f"serviceAccount:{email}", "--role", role, "--quiet"])
    for role in ("roles/storage.objectUser", "roles/storage.legacyBucketReader"):
        apply(["gcloud", "storage", "buckets", "add-iam-policy-binding", f"gs://{args.bucket}",
               "--member", f"serviceAccount:{accounts['pipeline']}", "--role", role])
    if not args.skip_secret_bindings:
        for kind, email in accounts.items():
            apply(["gcloud", "secrets", "add-iam-policy-binding", f"bridgewatch-{kind}-db-password",
                   "--project", args.project, "--member", f"serviceAccount:{email}",
                   "--role", "roles/secretmanager.secretAccessor"])
    exists = False
    if not args.dry_run:
        try:
            run(["gcloud", "artifacts", "repositories", "describe", args.repository,
                 "--location", args.region, "--project", args.project], capture=True)
            exists = True
        except subprocess.CalledProcessError:
            pass
    if not exists:
        apply(["gcloud", "artifacts", "repositories", "create", args.repository,
               "--repository-format", "docker", "--location", args.region,
               "--project", args.project])
    apply(["gcloud", "artifacts", "repositories", "add-iam-policy-binding", args.repository,
           "--location", args.region, "--project", args.project,
           "--member", f"serviceAccount:{accounts['pipeline']}",
           "--role", "roles/artifactregistry.reader"])
    if not args.dry_run:
        project_number = run(["gcloud", "projects", "describe", args.project,
                              "--format=value(projectNumber)"], capture=True)
        # The managed launcher pulls images independently of the task identity.
        for suffix in ("gcp-sa-aiplatform", "gcp-sa-aiplatform-cc"):
            email = f"service-{project_number}@{suffix}.iam.gserviceaccount.com"
            try:
                run(["gcloud", "iam", "service-accounts", "describe", email,
                     "--project", args.project, "--format=value(email)"], capture=True)
            except subprocess.CalledProcessError:
                continue
            apply(["gcloud", "artifacts", "repositories", "add-iam-policy-binding", args.repository,
                   "--location", args.region, "--project", args.project,
                   "--member", f"serviceAccount:{email}", "--role", "roles/artifactregistry.reader"])
    print(json.dumps({"service_accounts": accounts, "region": args.region,
                      "artifact_repository": args.repository, "dry_run": args.dry_run}, indent=2))


def deploy_command(args) -> list[str]:
    if "@sha256:" not in args.image_uri:
        raise ValueError("Use an immutable image digest for deployment")
    if ":" not in args.db_password_secret or args.db_password_secret.rsplit(":", 1)[1] == "latest":
        raise ValueError("Pin the database password secret to a numbered version")
    settings = {
        "GCP_PROJECT": args.project, "GCP_REGION": args.region,
        "PGHOST": f"/cloudsql/{args.sql_connection_name}", "PGPORT": "5432",
        "PGDATABASE": args.db_name, "PGUSER": args.db_user,
        "TENANT_ID": args.tenant, "SEARCH_COLLECTIONS": args.collection,
        "EMBEDDING_MODEL": args.embedding_model, "UPLOADS_ENABLED": "false",
        "RETRIEVAL_MODE": args.mode, "DATASET_SHA256": args.dataset_sha256,
        "CORPUS_VERSION": args.corpus_sha256,
        "RETRIEVAL_CANDIDATES": str(args.candidates), "RETRIEVAL_RRF_K": str(args.rrf_k),
        "SOURCE_COMMIT": args.source_commit,
    }
    # The custom delimiter preserves comma-separated collection values.
    encoded = "^|^" + "|".join(f"{key}={value}" for key, value in settings.items())
    return ["gcloud", "run", "deploy", args.service, "--project", args.project,
            "--region", args.region, "--image", args.image_uri,
            "--service-account", args.service_account or identity(args.project, "api"),
            "--port", "8000", "--execution-environment", "gen2",
            "--add-cloudsql-instances", args.sql_connection_name,
            "--set-env-vars", encoded, "--set-secrets", f"PGPASSWORD={args.db_password_secret}",
            "--no-allow-unauthenticated", "--min-instances", "0", "--max-instances", "2",
            "--cpu", "1", "--memory", "512Mi", "--concurrency", "8", "--timeout", "120",
            "--quiet"]


def smoke(args):
    if not args.url.startswith("https://"):
        raise ValueError("Smoke test requires the deployed HTTPS service URL")
    payload = {"query": args.query, "limit": 3, "source_type": args.source_type}
    if args.provider:
        payload["provider"] = args.provider
    started = time.monotonic()
    report = {"checked_at": datetime.now(timezone.utc).isoformat(), "url": args.url,
              "request": payload, "success": False}
    try:
        token = run(["gcloud", "auth", "print-identity-token"], capture=True)
        request = Request(args.url.rstrip("/") + "/search", data=json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        with urlopen(request, timeout=120) as response:
            report["http_status"] = response.status
            report["response_headers"] = {name: response.headers[name] for name in
                                          ("X-Request-ID", "X-Corpus-Version", "Content-Type")
                                          if response.headers.get(name)}
            body = json.load(response)
        report["response"] = body
        version_request = Request(args.url.rstrip("/") + "/version",
                                  headers={"Authorization": f"Bearer {token}"})
        with urlopen(version_request, timeout=30) as response:
            report["service_version"] = json.load(response)
        report["success"] = bool(body.get("results")) and all(
            row.get("source_uri") and row.get("content") for row in body.get("results", []))
        expected = {"corpus_version": args.expected_corpus_sha256,
                    "source_commit": args.expected_source_commit,
                    "retrieval_mode": args.expected_mode}
        report["expected_version"] = {key: value for key, value in expected.items() if value}
        mismatches = [key for key, value in expected.items()
                      if value and report["service_version"].get(key) != value]
        if mismatches:
            report["success"] = False
            report["error"] = "Deployed version mismatch: " + ", ".join(mismatches)
    except HTTPError as error:
        report["http_status"] = error.code
        report["error"] = error.read().decode("utf-8", errors="replace")[:2000]
    except (URLError, TimeoutError, ValueError) as error:
        report["error"] = f"{type(error).__name__}: {error}"
    except subprocess.CalledProcessError:
        report["error"] = "Could not obtain an authenticated identity token; check gcloud account access"
    report["seconds"] = round(time.monotonic() - started, 3)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return 0 if report["success"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("preflight", "setup", "build", "deploy", "invokers", "logs"):
        command = sub.add_parser(action)
        command.add_argument("--project", required=True)
        command.add_argument("--region", default="us-east1")
        if action in ("setup", "build", "deploy", "invokers"):
            command.add_argument("--dry-run", action="store_true")
        if action in ("deploy", "invokers", "logs"):
            command.add_argument("--service", default="bridgewatch-rag")
        if action in ("build", "deploy"):
            command.add_argument("--image-uri", required=True)
            command.add_argument("--source-commit", required=True)
            command.add_argument("--service-account")
        if action == "preflight":
            command.add_argument("--sql-instance", default="bridgewatch-pg")
            command.add_argument("--output", type=Path)
        elif action == "setup":
            command.add_argument("--bucket", required=True)
            command.add_argument("--repository", default="bridgewatch")
            command.add_argument("--skip-secret-bindings", action="store_true")
        elif action == "deploy":
            for name in ("sql-connection-name", "collection", "dataset-sha256", "corpus-sha256", "db-password-secret"):
                command.add_argument(f"--{name}", required=True)
            command.add_argument("--db-name", default="bridgewatch")
            command.add_argument("--db-user", default="bridgewatch_search")
            command.add_argument("--tenant", default="local-demo")
            command.add_argument("--mode", default="hybrid", choices=("vector", "hybrid"))
            command.add_argument("--embedding-model", default="gemini-embedding-001")
            command.add_argument("--candidates", type=int, default=50)
            command.add_argument("--rrf-k", type=int, default=60)
        elif action == "invokers":
            command.add_argument("--email", action="append", required=True,
                                 help="An explicitly authorized Google account; repeat for several")
    command = sub.add_parser("smoke")
    command.add_argument("--url", required=True)
    command.add_argument("--query", default="What parameters can I provide when creating a Stripe customer?")
    command.add_argument("--provider")
    command.add_argument("--source-type", default="external", choices=("external", "internal"))
    command.add_argument("--output", type=Path, default=Path("artifacts/milestone3/deployed-response.json"))
    command.add_argument("--expected-corpus-sha256")
    command.add_argument("--expected-source-commit")
    command.add_argument("--expected-mode", choices=("vector", "hybrid"))
    args = parser.parse_args(argv)
    if args.action == "preflight":
        return preflight(args)
    if args.action == "setup":
        setup(args)
    elif args.action == "build":
        invocation = ["gcloud", "builds", "submit", ".", "--project", args.project,
                      "--config", "deploy/cloudbuild.yaml", "--substitutions",
                      f"_IMAGE_URI={args.image_uri},_SOURCE_COMMIT={args.source_commit}"]
        if args.service_account:
            invocation += ["--service-account", f"projects/{args.project}/serviceAccounts/{args.service_account}"]
        run(invocation, dry_run=args.dry_run)
    elif args.action == "deploy":
        run(deploy_command(args), dry_run=args.dry_run)
    elif args.action == "invokers":
        for email in args.email:
            if not email or "@" not in email or any(character.isspace() for character in email):
                raise ValueError("Expected a Google account email")
            run(["gcloud", "run", "services", "add-iam-policy-binding", args.service,
                 "--project", args.project, "--region", args.region,
                 "--member", f"user:{email}", "--role", "roles/run.invoker",
                 "--format=none"], dry_run=args.dry_run)
    elif args.action == "logs":
        query = f'resource.type="cloud_run_revision" AND resource.labels.service_name="{args.service}"'
        run(["gcloud", "logging", "read", query, "--project", args.project, "--limit", "30",
             "--format=json(timestamp,severity,httpRequest,jsonPayload,textPayload)"])
    elif args.action == "smoke":
        return smoke(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
