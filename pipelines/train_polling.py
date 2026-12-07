"""Fit per-stream median release intervals and score future gaps against a pooled baseline."""

import argparse
import hashlib
import json
import statistics
from collections import defaultdict
from datetime import datetime
from pathlib import Path


def train(data):
    streams = defaultdict(dict)
    for line in data.splitlines():
        row = json.loads(line)
        stamp = datetime.fromisoformat(row["time"])
        if stamp.utcoffset() is None:
            raise ValueError("Expected timezone-aware release timestamps")
        refs = streams[row["stream"]]
        if refs.setdefault(row["ref"], stamp) != stamp:
            raise ValueError("Conflicting release records")
    if len(streams) < 2:
        raise ValueError("Need at least two release streams")
    # Split each stream independently; fit the baseline only on that stream's
    # training-era peers to avoid comparing asynchronous time windows.
    forecasts, evaluation = {}, []
    for stream, refs in sorted(streams.items()):
        stamps = sorted(set(refs.values()))
        split = int(len(stamps) * 0.8)
        if split < 20 or len(stamps) - split < 5:
            raise ValueError(f"Insufficient release history for {stream}")
        gaps = [(b - a).total_seconds() / 3600 for a, b in zip(stamps, stamps[1:])]
        forecasts[stream] = statistics.median(gaps[: split - 1])
        baseline_gaps = []
        for peer in streams.values():
            past = sorted(
                {stamp for stamp in peer.values() if stamp <= stamps[split - 1]}
            )
            baseline_gaps.extend(
                (b - a).total_seconds() / 3600 for a, b in zip(past, past[1:])
            )
        baseline = statistics.median(baseline_gaps)
        evaluation.extend(
            (abs(gap - forecasts[stream]), abs(gap - baseline))
            for gap in gaps[split - 1 :]
        )
    mae, baseline_mae = map(statistics.mean, zip(*evaluation))
    metrics = dict(
        holdout=len(evaluation), mae_hours=mae, baseline_mae_hours=baseline_mae
    )
    print(json.dumps(metrics))
    if baseline_mae <= 0 or mae > 0.95 * baseline_mae:
        raise ValueError("Candidate must improve pooled baseline MAE by at least 5%")
    return dict(
        training_sha256=hashlib.sha256(data).hexdigest(),
        median_hours=forecasts,
        metrics=metrics,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    model = train(args.data.read_bytes())
    args.output.write_text(json.dumps(model, indent=2, sort_keys=True) + "\n")
