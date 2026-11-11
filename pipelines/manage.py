"""Package pinned inputs, build an image, or submit a managed evaluation."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def workflow_helpers():
    spec = importlib.util.spec_from_file_location("cloud_workflow", ROOT / "rag/scripts/cloud_workflow.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def command(arguments: list[str], dry_run: bool):
    if dry_run:
        print(json.dumps({"command": arguments, "dry_run": True}))
        return
    subprocess.run(arguments, cwd=ROOT, check=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    pack = sub.add_parser("pack")
    pack.add_argument("--dataset", type=Path, default=Path("data/rag-eval"))
    pack.add_argument("--output", type=Path, required=True)
    pack.add_argument("--upload-uri")
    pack.add_argument("--dry-run", action="store_true")
    build = sub.add_parser("build")
    build.add_argument("--project", required=True)
    build.add_argument("--image-uri", required=True)
    build.add_argument("--source-commit", required=True)
    build.add_argument("--service-account")
    build.add_argument("--dry-run", action="store_true")
    submit = sub.add_parser("submit")
    for name in ("project", "image-uri", "dataset-uri", "dataset-sha256", "source-commit",
                 "pipeline-root", "service-account", "docs-bucket", "sql-connection-name",
                 "db-password-secret"):
        submit.add_argument(f"--{name}", required=True)
    submit.add_argument("--region", default="us-east1")
    submit.add_argument("--run-id")
    submit.add_argument("--collection")
    submit.add_argument("--tenant", default="local-demo")
    submit.add_argument("--db-name", default="bridgewatch")
    submit.add_argument("--db-user", default="postgres")
    submit.add_argument("--split", default="test", choices=("dev", "test", "all"))
    submit.add_argument("--modes", default="vector,hybrid")
    submit.add_argument("--output", type=Path, default=Path("artifacts/milestone3/pipeline-submission.json"))
    submit.add_argument("--network", help="Full VPC network resource; required for private-only SQL")
    submit.add_argument("--dry-run", action="store_true")
    status = sub.add_parser("status")
    status.add_argument("--resource", required=True)
    status.add_argument("--output", type=Path, default=Path("artifacts/milestone3/pipeline-status.json"))
    status.add_argument("--collect", type=Path, help="Download and verify the successful evaluation report bundle")
    args = parser.parse_args(argv)
    if args.action == "status":
        from google.cloud import aiplatform

        job = aiplatform.PipelineJob.get(args.resource)
        details = type(job.gca_resource).to_dict(job.gca_resource, use_integers_for_enums=False)
        tasks = details.get("job_detail", {}).get("task_details", [])
        record = {"resource_name": job.resource_name, "state": job.state.name,
                  "success": job.state.name == "PIPELINE_STATE_SUCCEEDED",
                  "error": details.get("error"), "tasks": tasks}
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(record, indent=2) + "\n")
        print(json.dumps(record, indent=2))
        if args.collect:
            if not record["success"]:
                raise RuntimeError("Only a successful managed run can be collected as success evidence")
            artifacts = [artifact for task in tasks if task.get("task_name") == "evaluate"
                         for value in task.get("outputs", {}).values()
                         for artifact in value.get("artifacts", [])]
            if len(artifacts) != 1:
                raise RuntimeError("Expected one evaluation report artifact")
            helpers = workflow_helpers()
            with tempfile.TemporaryDirectory(prefix="bridgewatch-results-") as temporary:
                archive = Path(temporary) / "report.tar.gz"
                helpers.download(artifacts[0]["uri"], archive)
                helpers.safe_extract(archive, args.collect)
            if not json.loads((args.collect / "run.json").read_text()).get("success"):
                raise RuntimeError("Managed evaluator report does not record success")
        return 1 if job.state.name in {"PIPELINE_STATE_FAILED", "PIPELINE_STATE_CANCELLED"} else 0
    if args.action == "pack":
        helpers = workflow_helpers()
        helpers.validate_dataset(args.dataset)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        helpers.pack_directory(args.dataset, args.output)
        result = {"path": str(args.output), "sha256": helpers.sha256_file(args.output)}
        if args.upload_uri:
            helpers.parse_gcs_uri(args.upload_uri)
            command(["gcloud", "storage", "cp", "--no-clobber", str(args.output), args.upload_uri], args.dry_run)
            result["uri"] = args.upload_uri
        print(json.dumps(result, indent=2))
    elif args.action == "build":
        invocation = ["gcloud", "builds", "submit", ".", "--project", args.project,
                      "--config", "pipelines/cloudbuild.yaml", "--substitutions",
                      f"_IMAGE_URI={args.image_uri},_SOURCE_COMMIT={args.source_commit}"]
        if args.service_account:
            invocation += ["--service-account", f"projects/{args.project}/serviceAccounts/{args.service_account}"]
        command(invocation, args.dry_run)
    else:
        from pipelines.workflow import compile_pipeline

        helpers = workflow_helpers()
        helpers.parse_gcs_uri(args.dataset_uri)
        if not helpers.SHA256.fullmatch(args.dataset_sha256):
            parser.error("--dataset-sha256 must be a full SHA-256")
        if "@sha256:" not in args.image_uri:
            parser.error("--image-uri must pin an Artifact Registry image digest")
        if not helpers.SECRET_VERSION.fullmatch(args.db_password_secret):
            parser.error("--db-password-secret must reference a numbered Secret Manager version")
        run_id = args.run_id or datetime.now(timezone.utc).strftime("m3-%Y%m%d-%H%M%S")
        collection = args.collection or f"m3-eval-{args.dataset_sha256[:12]}-{run_id}"
        parameters = {name: getattr(args, name) for name in (
            "project", "image_uri", "dataset_uri", "dataset_sha256", "source_commit", "region",
            "docs_bucket", "sql_connection_name", "db_password_secret", "tenant", "db_name",
            "db_user", "split", "modes")}
        parameters.update(run_id=run_id, collection=collection)
        with tempfile.TemporaryDirectory(prefix="bridgewatch-pipeline-") as temporary:
            template = Path(temporary) / "pipeline.json"
            compile_pipeline(str(template), args.image_uri)
            record = {"run_id": run_id, "collection": collection, "parameters": parameters,
                      "pipeline_root": args.pipeline_root, "service_account": args.service_account,
                      "compiled_sha256": hashlib.sha256(template.read_bytes()).hexdigest(),
                      "dry_run": args.dry_run}
            if not args.dry_run:
                from google.cloud import aiplatform

                aiplatform.init(project=args.project, location=args.region)
                job = aiplatform.PipelineJob(display_name=run_id, template_path=str(template),
                                             pipeline_root=args.pipeline_root,
                                             parameter_values=parameters, enable_caching=False,
                                             job_id=run_id)
                job.submit(service_account=args.service_account, network=args.network)
                record.update(resource_name=job.resource_name,
                              console_url=f"https://console.cloud.google.com/vertex-ai/locations/{args.region}/pipelines/runs/{run_id}?project={args.project}")
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(record, indent=2) + "\n")
            args.output.with_name(args.output.stem + "-compiled.json").write_bytes(template.read_bytes())
            print(json.dumps(record, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
