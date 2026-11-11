"""Compile the three-stage, artifact-linked Vertex evaluation pipeline."""

from kfp import compiler, dsl


@dsl.container_component
def materialize(image_uri: str, dataset_uri: str, dataset_sha256: str, run_id: str,
                collection: str, source_commit: str, dataset: dsl.Output[dsl.Dataset]):
    return dsl.ContainerSpec(
        image=str(image_uri),
        command=["python", "rag/scripts/cloud_workflow.py", "materialize"],
        args=["--dataset-uri", dataset_uri, "--dataset-sha256", dataset_sha256,
              "--run-id", run_id, "--collection", collection, "--source-commit", source_commit,
              "--output-uri", dataset.uri],
    )


@dsl.container_component
def ingest(image_uri: str, dataset: dsl.Input[dsl.Dataset], dataset_sha256: str,
           run_id: str, collection: str, source_commit: str, project: str,
           region: str, docs_bucket: str, tenant: str, sql_connection_name: str,
           db_name: str, db_user: str, db_password_secret: str,
           state: dsl.Output[dsl.Artifact]):
    return dsl.ContainerSpec(
        image=str(image_uri),
        command=["python", "rag/scripts/cloud_workflow.py", "ingest"],
        args=["--dataset-uri", dataset.uri, "--dataset-sha256", dataset_sha256,
              "--run-id", run_id, "--collection", collection, "--source-commit", source_commit,
              "--project", project, "--region", region, "--docs-bucket", docs_bucket,
              "--tenant", tenant, "--sql-connection-name", sql_connection_name,
              "--db-name", db_name, "--db-user", db_user,
              "--db-password-secret", db_password_secret, "--output-uri", state.uri],
    )


@dsl.container_component
def evaluate(image_uri: str, dataset: dsl.Input[dsl.Dataset], state: dsl.Input[dsl.Artifact],
             dataset_sha256: str, run_id: str, collection: str, source_commit: str,
             project: str, region: str, docs_bucket: str, tenant: str,
             sql_connection_name: str, db_name: str, db_user: str,
             db_password_secret: str, split: str, modes: str,
             report: dsl.Output[dsl.Artifact]):
    return dsl.ContainerSpec(
        image=str(image_uri),
        command=["python", "rag/scripts/cloud_workflow.py", "evaluate"],
        args=["--dataset-uri", dataset.uri, "--state-uri", state.uri,
              "--dataset-sha256", dataset_sha256, "--run-id", run_id,
              "--collection", collection, "--source-commit", source_commit,
              "--project", project, "--region", region, "--docs-bucket", docs_bucket,
              "--tenant", tenant, "--sql-connection-name", sql_connection_name,
              "--db-name", db_name, "--db-user", db_user,
              "--db-password-secret", db_password_secret, "--split", split,
              "--modes", modes, "--output-uri", report.uri],
    )


@dsl.pipeline(name="bridgewatch-rag-evaluation")
def rag_evaluation(image_uri: str, dataset_uri: str, dataset_sha256: str,
                   run_id: str, collection: str, source_commit: str, project: str,
                   docs_bucket: str, sql_connection_name: str, db_password_secret: str,
                   region: str = "us-east1", tenant: str = "local-demo",
                   db_name: str = "bridgewatch", db_user: str = "postgres",
                   split: str = "test", modes: str = "vector,hybrid"):
    restored = materialize(image_uri=image_uri, dataset_uri=dataset_uri,
                           dataset_sha256=dataset_sha256, run_id=run_id,
                           collection=collection, source_commit=source_commit)
    indexed = ingest(image_uri=image_uri, dataset=restored.outputs["dataset"],
                     dataset_sha256=dataset_sha256, run_id=run_id, collection=collection,
                     source_commit=source_commit, project=project, region=region,
                     docs_bucket=docs_bucket, tenant=tenant,
                     sql_connection_name=sql_connection_name, db_name=db_name,
                     db_user=db_user, db_password_secret=db_password_secret)
    measured = evaluate(image_uri=image_uri, dataset=restored.outputs["dataset"],
                        state=indexed.outputs["state"], dataset_sha256=dataset_sha256,
                        run_id=run_id, collection=collection, source_commit=source_commit,
                        project=project, region=region, docs_bucket=docs_bucket,
                        tenant=tenant, sql_connection_name=sql_connection_name,
                        db_name=db_name, db_user=db_user, db_password_secret=db_password_secret,
                        split=split, modes=modes)
    for task in (restored, indexed, measured):
        task.set_caching_options(False)
        task.set_cpu_limit("1")
        task.set_memory_limit("2Gi")


def compile_pipeline(output_path: str, image_uri: str | None = None) -> None:
    compiler.Compiler().compile(pipeline_func=rag_evaluation, package_path=output_path)
    if image_uri:
        # Vertex container image fields use an exact image reference. Resolve
        # this at compilation rather than depending on runtime image expansion.
        import json
        from pathlib import Path

        path = Path(output_path)
        spec = json.loads(path.read_text())
        for executor in spec["deploymentSpec"]["executors"].values():
            executor["container"]["image"] = image_uri
        path.write_text(json.dumps(spec, indent=2) + "\n")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="pipelines/compiled.json")
    parser.add_argument("--image-uri")
    args = parser.parse_args()
    compile_pipeline(args.output, args.image_uri)
