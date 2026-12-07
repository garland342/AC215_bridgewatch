"""Run frozen ingestion and tracked evaluation, preserving every stage result.

Run from any directory. Environment comes from the caller (for example
``uv run --project rag --all-groups --env-file .env python rag/scripts/run_evaluation.py``).
No live document fetching is performed by this workflow.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import yaml

from bridgewatch_rag.evaluation import load_dataset, validate_settings
from bridgewatch_rag.snapshots import corpus_fingerprint, load_manifest

ROOT = Path(__file__).resolve().parents[2]


def resolve(path: str | Path) -> Path:
    path = Path(path)
    return path.resolve() if path.is_absolute() else (ROOT / path).resolve()


def load_plan(dataset: Path, params_path: Path, modes: list[str] | None = None) -> dict:
    manifest = dataset / "corpus/manifest.json"
    sources = load_manifest(manifest)
    if not sources:
        raise ValueError("frozen corpus must contain documents")
    if any("snapshot_path" not in item or "sha256" not in item for item in sources):
        raise ValueError("every evaluation document must be a verified frozen snapshot")
    params = yaml.safe_load(params_path.read_text())
    if not isinstance(params, dict) or not isinstance(params.get("retrieval"), dict):
        raise ValueError("params.yaml must define retrieval settings")
    evaluation = params.get("evaluation", {})
    if not isinstance(evaluation, dict):
        raise ValueError("evaluation params must be a mapping")
    selected = modes or [params["retrieval"].get("mode", "hybrid")]
    ranking = params["retrieval"]
    # Fail before schema/ingestion writes, including malformed query labels and
    # parameters that the evaluator would otherwise reject only at its stage.
    validate_settings(collections=["preflight"], modes=selected,
                      limit=ranking.get("limit", 5), candidates=ranking.get("candidates", 50),
                      rrf_k=ranking.get("rrf_k", 60))
    load_dataset(dataset, evaluation.get("split", "test"))
    corpus_hash = corpus_fingerprint(manifest)
    query_hash = hashlib.sha256((dataset / "queries.jsonl").read_bytes()).hexdigest()
    model = os.getenv("EMBEDDING_MODEL", "gemini-embedding-001")
    ingest_code_hash = hashlib.sha256(
        (ROOT / "rag/scripts/ingest.py").read_bytes() + b"\0" +
        (ROOT / "rag/src/bridgewatch_rag/documents.py").read_bytes()
    ).hexdigest()
    identity = {"corpus": corpus_hash, "model": model, "dimensions": 768,
                "ingestion_code_sha256": ingest_code_hash}
    collection = "m3-eval-" + hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:20]
    return {
        "dataset": str(dataset), "manifest": str(manifest),
        "params": str(params_path), "settings": params,
        "corpus_sha256": corpus_hash, "queries_sha256": query_hash,
        "embedding_model": model, "ingestion_code_sha256": ingest_code_hash,
        "collection": collection, "modes": selected,
    }


def run_stage(name: str, command: list[str], directory: Path, env: dict) -> dict:
    started = time.perf_counter()
    log_path = directory / f"{name}.log"
    with log_path.open("w") as log_file:
        process = subprocess.Popen(command, cwd=ROOT / "rag", env=env, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True)
        assert process.stdout is not None
        for line in process.stdout:
            log_file.write(line)
            log_file.flush()
            print(line, end="", flush=True)
        code = process.wait()
    return {"name": name, "returncode": code, "elapsed_seconds": round(time.perf_counter() - started, 3),
            "log": str(log_path.relative_to(directory.parent))}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", default="data/rag-eval")
    parser.add_argument("--params", default="params.yaml")
    parser.add_argument("--output")
    parser.add_argument("--modes", nargs="+", choices=["vector", "hybrid"])
    parser.add_argument("--dry-run", action="store_true", help="Validate inputs and show the plan; no cloud calls.")
    args = parser.parse_args(argv)
    plan = load_plan(resolve(args.dataset), resolve(args.params), args.modes)
    if args.dry_run:
        print(json.dumps({"dry_run": True, "executed": False, **plan}, indent=2))
        return 0
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    output = resolve(args.output) if args.output else ROOT / "rag/artifacts/evaluation" / run_id / "run"
    output.mkdir(parents=True, exist_ok=False)
    stages = output / "stages"
    stages.mkdir()
    env = dict(os.environ)
    # This sibling is a reserved DVC metrics output. Never let a failed new run
    # accidentally advertise the previous successful run's metrics.
    (output.parent / "metrics.json").unlink(missing_ok=True)
    report = {"run_id": run_id, "source_commit": env.get("SOURCE_COMMIT"), "success": False,
              "started_at": datetime.now(UTC).isoformat(), "stages": [], **plan}
    commands = [
        ("01-schema", [sys.executable, str(ROOT / "rag/scripts/init_db.py")]),
        ("02-ingest", [sys.executable, str(ROOT / "rag/scripts/ingest.py"),
                       "--manifest", plan["manifest"], "--repo-id", plan["collection"]]),
        ("03-evaluate", [sys.executable, str(ROOT / "rag/scripts/evaluate.py"),
                         "--dataset", plan["dataset"], "--params", plan["params"],
                         "--output", str(output / "evaluation"), "--collection", plan["collection"],
                         "--run-id", run_id, "--modes", *plan["modes"]]),
    ]
    try:
        if not env.get("SOURCE_COMMIT"):
            env["SOURCE_COMMIT"] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
            report["source_commit"] = env["SOURCE_COMMIT"]
        for name, command in commands:
            result = run_stage(name, command, stages, env)
            report["stages"].append(result)
            if result["returncode"]:
                raise RuntimeError(f"{name} failed with exit code {result['returncode']}")
        metrics = output / "evaluation/metrics.json"
        # A small uncached copy lets DVC compare metrics while caching the full
        # immutable run bundle as a single output without overlapping paths.
        (output.parent / "metrics.json").write_bytes(metrics.read_bytes())
        report["success"] = True
    except Exception as error:
        report["error"] = f"{type(error).__name__}: {error}"
        print(report["error"], file=sys.stderr)
    finally:
        report["finished_at"] = datetime.now(UTC).isoformat()
        (output / "pipeline.json").write_text(json.dumps(report, indent=2) + "\n")
    print(f"Run report: {output / 'pipeline.json'}")
    return 0 if report["success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
