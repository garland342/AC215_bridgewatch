"""Evaluate production retrieval against the frozen, labeled RAG benchmark."""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

from bridgewatch_rag import config
from bridgewatch_rag.evaluation import ROOT, evaluate, write_json


def repo_path(value: str | Path) -> Path:
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", default="data/rag-eval")
    parser.add_argument("--output", help="New output directory, relative to repository root")
    parser.add_argument("--split", choices=["dev", "test", "all"])
    parser.add_argument("--modes", nargs="+", choices=["vector", "hybrid"])
    parser.add_argument("--collection", action="append", required=True, help="Dedicated frozen corpus collection; repeat for several")
    parser.add_argument("--run-id")
    parser.add_argument("--params", help="YAML configuration, relative to repository root; defaults to optional params.yaml")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--candidates", type=int)
    parser.add_argument("--rrf-k", type=int)
    parser.add_argument("--no-track", action="store_true", help="Explicitly disable DVCLive (debug/offline runs only)")
    args = parser.parse_args(argv)
    run_id = args.run_id or datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    output = repo_path(args.output or f"rag/artifacts/evaluation/{run_id}")
    try:
        parameters = {}
        params_path = repo_path(args.params or "params.yaml")
        if args.params and not params_path.is_file():
            raise FileNotFoundError(f"params file not found: {params_path}")
        if params_path.exists():
            try:
                import yaml
            except ImportError as error:
                raise RuntimeError("PyYAML is required to read --params; install the tracking dependency group") from error
            parameters = yaml.safe_load(params_path.read_text(encoding="utf-8")) or {}
            if not isinstance(parameters, dict):
                raise ValueError("params YAML must contain a mapping")
        ranking = parameters.get("retrieval", {})
        evaluation = parameters.get("evaluation", {})
        if not isinstance(ranking, dict) or not isinstance(evaluation, dict):
            raise ValueError("retrieval and evaluation params must be mappings")
        evaluate(
            repo_path(args.dataset), output, collections=args.collection,
            modes=args.modes or [ranking.get("mode", config.RETRIEVAL_MODE)],
            split=args.split or evaluation.get("split", "test"),
            limit=args.limit if args.limit is not None else ranking.get("limit", 5),
            candidates=args.candidates if args.candidates is not None else ranking.get("candidates", 50),
            rrf_k=args.rrf_k if args.rrf_k is not None else ranking.get("rrf_k", 60),
            run_id=run_id, track=not args.no_track,
        )
    except Exception as error:
        # Configuration errors precede evaluate(); still leave a failed artifact.
        output.mkdir(parents=True, exist_ok=True)
        if not (output / "run.json").exists():
            write_json(output / "run.json", {"run_id": run_id, "success": False,
                                             "error": f"{type(error).__name__}: {error}"})
        print(f"Evaluation failed: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    print(f"Evaluation complete: {output / 'report.html'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
