import json
from datetime import UTC, datetime, timedelta

import pytest

from pipelines.train_polling import train


def history(swapped=False):
    rows = []
    for stream, hours in [("slow", 24), ("fast", 2)]:
        stamp = datetime(2024, 1, 1, tzinfo=UTC)
        for i in range(40):
            stamp += timedelta(hours=26 - hours if swapped and i >= 32 else hours)
            rows.append(
                json.dumps(dict(time=stamp.isoformat(), ref=str(i), stream=stream))
            )
    return "\n".join(rows).encode()


def test_fit_separate_intervals_with_temporal_holdout():
    model = train(history())
    assert model["median_hours"] == {"slow": 24, "fast": 2}
    assert model["metrics"]["holdout"] == 16
    assert model["metrics"]["mae_hours"] == 0


def test_promotion_rejects_degraded_candidate():
    with pytest.raises(ValueError, match="baseline"):
        train(history(swapped=True))
