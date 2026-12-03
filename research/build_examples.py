"""Build a retrospective, price-only weekly research set from the legacy V2 DB.

The input is opened read-only. Sampled historical prices are observations, not
quotes or proof of executable fills. Final market metadata can contain hindsight.
"""

from __future__ import annotations

import argparse
from bisect import bisect_left, bisect_right
import json
import math
import re
import sqlite3
from collections.abc import Iterable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

DEFAULT_DB = Path("/Users/crimsonprof/Documents/archive/polymarket-bot/model/data/research.sqlite3")
DEFAULT_OUTPUT = Path("work/research-data/legacy-examples.parquet")
WEEK_SECONDS = 7 * 24 * 60 * 60
MONDAY_ANCHOR_TS = 4 * 24 * 60 * 60
DAY_SECONDS = 86400
MAX_AGE_SECONDS = 2 * 60 * 60
MAX_LABEL_LAG_SECONDS = 2 * 60 * 60
LAGS_SECONDS = {"change_1h": 3600, "change_6h": 6 * 3600, "change_24h": DAY_SECONDS}
OUTPUT_COLUMNS = [
    "market_slug", "event_family", "decision_ts", "label_ts", "price",
    "change_1h", "change_6h", "change_24h", "variability_24h",
    "observations_24h", "future_price_change_24h",
]
LIMITATIONS = [
    "Retrospective sample from legacy V2 market and sampled price tables; it is not a point-in-time replay.",
    "Price samples are not quotes and do not prove an order could execute or its fill price.",
    "Market slugs and final end_ts are used for grouping and label eligibility; final labels are hindsight.",
    "The legacy source has no historical metadata snapshots, observation-receive timestamps, or revision history.",
    "The target is a sampled YES price change, not a return net of fees, slippage, or executable exit costs.",
]


def utc_iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def event_family(slug: str) -> str:
    """Conservatively group slug variants after removing numeric/date tokens."""
    parts = re.split(r"[-_]+", slug.lower())
    kept = [p for p in parts if p and not re.fullmatch(r"\d+|\d{4}[a-z]{3,9}\d{0,2}|\d{4}-?\d{2}-?\d{2}", p)]
    return "-".join(kept) or slug.lower()


def _asof(points: Sequence[tuple[int, float]], ts: int) -> tuple[int, float] | None:
    idx = bisect_right(points, (ts, math.inf)) - 1
    return points[idx] if idx >= 0 else None


def _nearby_prior_price(points: Sequence[tuple[int, float]], target_ts: int, decision_ts: int) -> float | None:
    point = _asof(points, target_ts)
    if point is None or point[0] > decision_ts or target_ts - point[0] > MAX_AGE_SECONDS:
        return None
    return point[1]


def examples_for_market(
    slug: str,
    end_ts: int | None,
    raw_points: Iterable[tuple[int, float]],
    *,
    grid_start: int | None = None,
    grid_end: int | None = None,
    rejection_counts: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Create valid daily observations for one YES price series.

    All input prices are timestamped observations. Decision features use only
    points at or before decision_ts; label_ts is the first later point at or
    after 24 hours and within two hours of that target date.
    """
    ordered = sorted(
        ((int(ts), float(price)) for ts, price in raw_points if math.isfinite(float(price)) and 0.0 <= float(price) <= 1.0),
        key=lambda point: point[0],
    )
    points: list[tuple[int, float]] = []
    for ts, price in ordered:
        if points and points[-1][0] == ts:
            if points[-1][1] != price:
                if rejection_counts is not None:
                    rejection_counts["duplicate_timestamp_conflict"] = rejection_counts.get("duplicate_timestamp_conflict", 0) + 1
                return []
            continue
        points.append((ts, price))
    if not points:
        return []
    start = grid_start if grid_start is not None else MONDAY_ANCHOR_TS + max(0, (points[0][0] - MONDAY_ANCHOR_TS + DAY_SECONDS - 1) // DAY_SECONDS) * DAY_SECONDS
    stop = grid_end if grid_end is not None else points[-1][0]
    point_times = [ts for ts, _ in points]
    out: list[dict[str, Any]] = []
    for decision_ts in range(start, stop + 1, DAY_SECONDS):
        if rejection_counts is not None:
            rejection_counts["daily_grid_points"] = rejection_counts.get("daily_grid_points", 0) + 1
        entry = _asof(points, decision_ts)
        if entry is None or decision_ts - entry[0] > MAX_AGE_SECONDS or not 0.0 < entry[1] < 1.0:
            if rejection_counts is not None:
                rejection_counts["stale_or_untradable_entry"] = rejection_counts.get("stale_or_untradable_entry", 0) + 1
            continue
        history_start = bisect_left(point_times, decision_ts - DAY_SECONDS)
        history_end = bisect_right(point_times, decision_ts)
        history = points[history_start:history_end]
        if len(history) < 3:
            if rejection_counts is not None:
                rejection_counts["fewer_than_3_prior_24h_observations"] = rejection_counts.get("fewer_than_3_prior_24h_observations", 0) + 1
            continue
        lag_prices: dict[str, float] = {}
        for name, lag in LAGS_SECONDS.items():
            prior = _nearby_prior_price(points, decision_ts - lag, decision_ts)
            if prior is None:
                break
            lag_prices[name] = prior
        if len(lag_prices) != len(LAGS_SECONDS):
            if rejection_counts is not None:
                rejection_counts["stale_or_missing_lag_price"] = rejection_counts.get("stale_or_missing_lag_price", 0) + 1
            continue

        target_ts = decision_ts + DAY_SECONDS
        exit_idx = bisect_left(point_times, target_ts)
        exit_point = points[exit_idx] if exit_idx < len(points) else None
        if exit_point is None or exit_point[0] - target_ts > MAX_LABEL_LAG_SECONDS:
            if rejection_counts is not None:
                rejection_counts["missing_or_late_24h_label"] = rejection_counts.get("missing_or_late_24h_label", 0) + 1
            continue
        label_ts, exit_price = exit_point
        if end_ts is not None and int(end_ts) <= label_ts:
            if rejection_counts is not None:
                rejection_counts["market_ended_by_label"] = rejection_counts.get("market_ended_by_label", 0) + 1
            continue

        prices_24h = [px for _, px in history]
        mean_price = sum(prices_24h) / len(prices_24h)
        variance = sum((px - mean_price) ** 2 for px in prices_24h) / len(prices_24h)
        out.append({
            "market_slug": slug,
            "event_family": event_family(slug),
            "decision_ts": utc_iso(decision_ts),
            "label_ts": utc_iso(label_ts),
            "price": entry[1],
            "change_1h": entry[1] - lag_prices["change_1h"],
            "change_6h": entry[1] - lag_prices["change_6h"],
            "change_24h": entry[1] - lag_prices["change_24h"],
            "variability_24h": variance**0.5,
            "observations_24h": len(history),
            "future_price_change_24h": exit_price - entry[1],
        })
        if rejection_counts is not None:
            rejection_counts["accepted"] = rejection_counts.get("accepted", 0) + 1
    return out


def read_only_connection(db_path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)


def load_examples(db_path: Path) -> tuple[pd.DataFrame, dict[str, Any]]:
    con = read_only_connection(db_path)
    try:
        market_count = con.execute("SELECT count(*) FROM markets").fetchone()[0]
        price_count, empty_prices = con.execute(
            "SELECT count(*), sum(points_json = '[]') FROM prices"
        ).fetchone()
        rows: list[dict[str, Any]] = []
        eligible_markets = 0
        price_points = 0
        spans_seconds: list[int] = []
        point_timestamps: list[int] = []
        rejection_counts: dict[str, int] = {}
        for slug, end_ts, points_json in con.execute(
            "SELECT m.slug, m.end_ts, p.points_json FROM markets m JOIN prices p ON p.slug=m.slug ORDER BY m.slug"
        ):
            try:
                raw_points = json.loads(points_json)
                points = [(int(ts), float(price)) for ts, price in raw_points]
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            price_points += len(points)
            if points:
                eligible_markets += 1
                timestamps = [ts for ts, _ in points]
                spans_seconds.append(max(timestamps) - min(timestamps))
                point_timestamps.extend(timestamps)
            rows.extend(examples_for_market(str(slug), end_ts, points, rejection_counts=rejection_counts))
    finally:
        con.close()
    frame = pd.DataFrame(rows, columns=OUTPUT_COLUMNS)
    ordered_spans = sorted(spans_seconds)
    span_quantiles = {
        str(q): ordered_spans[min(len(ordered_spans) - 1, int((len(ordered_spans) - 1) * q))] / 86400
        for q in (0.25, 0.5, 0.75, 0.9, 1.0)
    } if ordered_spans else {}
    audit = {
        "source_db": str(db_path.resolve()),
        "source_mode": "SQLite URI mode=ro",
        "markets_total": market_count,
        "markets_with_price_rows": price_count,
        "empty_price_series": int(empty_prices or 0),
        "markets_with_nonempty_price_series": eligible_markets,
        "source_price_points_in_joined_series": price_points,
        "price_point_range_utc": [utc_iso(min(point_timestamps)), utc_iso(max(point_timestamps))] if point_timestamps else None,
        "markets_with_at_least_14_days_of_price_span": sum(span >= 14 * 86400 for span in spans_seconds),
        "price_series_span_days_quantiles": span_quantiles,
        "examples_written": len(frame),
        "rejection_counts": rejection_counts,
        "grid": "daily 00:00 UTC, anchored to Monday",
        "maximum_entry_and_lag_price_age_hours": 2,
        "minimum_prior_observations_24h": 3,
        "label": "first sampled price at or after decision + 24h; max 2h late; market end_ts must be later than label_ts",
        "features": ["price", "change_1h", "change_6h", "change_24h", "variability_24h", "observations_24h"],
        "limitations": LIMITATIONS,
    }
    if not len(frame):
        audit["empty_output_explanation"] = (
            "No daily decision points had all required recent lag observations and a valid 24-hour-ahead label before market resolution."
        )
    return frame, audit


def build(db_path: Path, output_path: Path) -> dict[str, Any]:
    frame, audit = load_examples(db_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(output_path, index=False)
    audit["output_path"] = str(output_path.resolve())
    audit_path = output_path.with_name("legacy-examples-audit.json")
    audit_path.write_text(json.dumps(audit, indent=2) + "\n", encoding="utf-8")
    audit["audit_path"] = str(audit_path.resolve())
    return audit


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    print(json.dumps(build(args.db, args.output), indent=2))


if __name__ == "__main__":
    main()
