"""Exploratory look at each stream's update history (not part of the monitor).

Question it answers: before building any scheduling model, is there a
pattern to predict? It reads the monitor's own ``events.jsonl`` (filled by
``check`` and ``backfill``) and summarizes the last year per stream:

- ``output/history.csv``: one row per upstream update in the window, with
  its ``origin`` (check or backfill). The CSV of update timestamps.
- ``output/summary.csv``: per stream, how often it updates and how many
  hourly checks would find nothing.
- ``output/timeline.png``: every update over the year, one row per stream.
- ``output/patterns.png``: updates by day of week and hour of day (UTC).

Run ``bridgewatch-monitor backfill`` first so the history is there. Then,
from ``monitor/`` (matplotlib is only needed here, so it is pulled in for
this run rather than added to the monitor's dependencies; no network or
token needed):

    uv run --with matplotlib python analysis/explore_history.py
"""

import csv
import statistics
from datetime import UTC, datetime, timedelta
from pathlib import Path

import matplotlib

matplotlib.use("Agg")  # write files; no window
import matplotlib.pyplot as plt

from bridgewatch_monitor.registry import load_sources
from bridgewatch_monitor.store import Store

WINDOW_DAYS = 365
OUTPUT = Path(__file__).resolve().parent / "output"

# Short labels for the charts, keyed by stream key.
LABELS = {
    "stripe-openapi:commits:latest/openapi.spec3.json": "Stripe spec, latest/",
    "stripe-openapi:commits:openapi/spec3.json": "Stripe spec, openapi/",
    "github-rest-api:commits:descriptions/api.github.com": "GitHub REST spec",
    "twilio-oai:releases": "Twilio OAI releases",
    "openai-python:releases": "OpenAI Python releases",
}
# Categorical colors in fixed order, one per stream (validated reference palette).
COLORS = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4"]
SURFACE, INK, MUTED, GRID = "#fcfcfb", "#1f1f1e", "#6b6a64", "#e6e5e0"


def main() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    since = now - timedelta(days=WINDOW_DAYS)
    store = Store()  # monitor/data, or $MONITOR_DATA_DIR
    keys = {source.stream_key(stream) for source in load_sources() for stream in source.streams}

    rows = []
    seen_ids = set()
    for event in store.load_events():
        key = _stream_key(event)
        # Skip streams no longer in the registry, events outside the window,
        # and repeats (possible if a backfill overlapped a scheduled check).
        if key not in keys or parse(event.occurred_at) < since or event.event_id in seen_ids:
            continue
        seen_ids.add(event.event_id)
        rows.append(
            {
                "stream_key": key,
                "stream": event.stream,
                "ref": event.ref,
                "title": event.title,
                "occurred_at": event.occurred_at,
                "prerelease": "" if event.prerelease is None else event.prerelease,
                "origin": event.origin,
            }
        )
    if not rows:
        raise SystemExit(f"No events in {store.events_path} for the last {WINDOW_DAYS} days; run backfill first.")
    for key in sorted(keys):
        print(f"{key}: {sum(1 for row in rows if row['stream_key'] == key)} updates since {since:%Y-%m-%d}")

    OUTPUT.mkdir(exist_ok=True)
    rows.sort(key=lambda row: (row["stream_key"], row["occurred_at"]))
    write_csv(OUTPUT / "history.csv", rows)

    by_stream = {key: [parse(r["occurred_at"]) for r in rows if r["stream_key"] == key] for key in LABELS}
    summary = [summarize(key, times, since, now) for key, times in by_stream.items()]
    write_csv(OUTPUT / "summary.csv", summary)
    print_table(summary)

    plot_timeline(by_stream, since, now)
    plot_patterns(by_stream)
    print(f"\nWrote {OUTPUT}/history.csv, summary.csv, timeline.png, patterns.png")


def _stream_key(event) -> str:
    """Rebuild the stream key (same format as ``Source.stream_key``) from an event."""
    key = f"{event.source_id}:{event.stream}"
    return f"{key}:{event.path}" if event.path is not None else key


# -- summarizing -------------------------------------------------------------


def summarize(key: str, times: list[datetime], since: datetime, now: datetime) -> dict:
    """How often a stream updates, and what hourly polling would cost it."""
    times = sorted(times)
    gaps = [(b - a).total_seconds() / 86400 for a, b in zip(times, times[1:], strict=False)]
    hours = WINDOW_DAYS * 24
    # Hourly checks that would find something = distinct hours with an update.
    busy_hours = len({t.replace(minute=0, second=0) for t in times})
    return {
        "stream": LABELS[key],
        "updates": len(times),
        "per_week": round(len(times) / (WINDOW_DAYS / 7), 1),
        "median_gap_days": round(statistics.median(gaps), 1) if gaps else "",
        "p90_gap_days": round(statistics.quantiles(gaps, n=10)[-1], 1) if len(gaps) >= 2 else "",
        "hourly_checks_finding_nothing_pct": round(100 * (1 - busy_hours / hours), 2),
        "hourly_checks_per_detected_change": round(hours / busy_hours) if busy_hours else "",
    }


def print_table(summary: list[dict]) -> None:
    columns = [
        ("stream", "Stream", 24),
        ("updates", "Updates", 8),
        ("per_week", "Per week", 9),
        ("median_gap_days", "Median gap (d)", 15),
        ("p90_gap_days", "P90 gap (d)", 12),
        ("hourly_checks_finding_nothing_pct", "Hourly: empty %", 16),
        ("hourly_checks_per_detected_change", "Checks/change", 14),
    ]
    print()
    print("".join(f"{title:<{width}}" for _, title, width in columns))
    for row in summary:
        print("".join(f"{str(row[key]):<{width}}" for key, _, width in columns))


# -- charts ------------------------------------------------------------------


def style(ax) -> None:
    """Recessive axes: no box, light grid, muted ink."""
    ax.set_facecolor(SURFACE)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.tick_params(colors=MUTED, labelsize=9, length=0)
    ax.grid(axis="x" if ax.name == "timeline" else "y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)


def plot_timeline(by_stream: dict[str, list[datetime]], since: datetime, now: datetime) -> None:
    fig, ax = plt.subplots(figsize=(11, 3.6), facecolor=SURFACE)
    keys = list(LABELS)
    for row, (key, color) in enumerate(zip(keys, COLORS, strict=False)):
        times = by_stream[key]
        ax.scatter(times, [row] * len(times), s=22, color=color, alpha=0.75, linewidths=0)
        ax.text(now + timedelta(days=4), row, f"{len(times)}", va="center", fontsize=9, color=MUTED)
    ax.set_yticks(range(len(keys)), [LABELS[k] for k in keys], color=INK)
    ax.set_ylim(len(keys) - 0.5, -0.5)
    ax.set_xlim(since, now + timedelta(days=14))
    ax.spines["top"].set_visible(False)
    for side in ("right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.tick_params(colors=MUTED, labelsize=9, length=0)
    ax.tick_params(axis="y", colors=INK)
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    ax.set_facecolor(SURFACE)
    ax.set_title(
        f"Every upstream update in the last {WINDOW_DAYS} days (one dot each; count at right)",
        loc="left", fontsize=11, color=INK,
    )
    fig.tight_layout()
    fig.savefig(OUTPUT / "timeline.png", dpi=160)
    plt.close(fig)


def plot_patterns(by_stream: dict[str, list[datetime]]) -> None:
    keys = list(LABELS)
    fig, axes = plt.subplots(len(keys), 2, figsize=(11, 2.0 * len(keys)), facecolor=SURFACE,
                             gridspec_kw={"width_ratios": [1, 2.4]})
    days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    for row, (key, color) in enumerate(zip(keys, COLORS, strict=False)):
        times = by_stream[key]
        weekday = [sum(1 for t in times if t.weekday() == d) for d in range(7)]
        hour = [sum(1 for t in times if t.hour == h) for h in range(24)]
        for ax, labels, counts in ((axes[row][0], days, weekday), (axes[row][1], [str(h) for h in range(24)], hour)):
            ax.bar(range(len(counts)), counts, color=color, width=0.8)
            ax.set_xticks(range(len(counts)), labels)
            style(ax)
        axes[row][0].set_title(f"{LABELS[key]}  ·  by day of week", loc="left", fontsize=10, color=INK)
        axes[row][1].set_title("by hour of day (UTC)", loc="left", fontsize=10, color=INK)
    fig.suptitle("When do updates happen? (last 365 days, counts)", x=0.01, ha="left", fontsize=12, color=INK)
    fig.tight_layout()
    fig.savefig(OUTPUT / "patterns.png", dpi=160)
    plt.close(fig)


# -- small helpers -----------------------------------------------------------


def parse(timestamp: str) -> datetime:
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00"))


def write_csv(path: Path, rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main()
