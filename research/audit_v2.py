"""Audit Polymarket V2 compact archives for schema, price scale, units, and condition/day uniqueness.

Generates v2_audit.json required by the research validation pipeline.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

EXPECTED_V2_REPOSITORY = "TimeSeventeen/Polymarket-v2"
PINNED_V2_COMMIT = "c06494ae338edce7efc83a535510523e177d2f50"

REQUIRED_COLUMNS = [
    "condition_id", "day", "first_timestamp", "last_timestamp", "p_event_open",
    "p_event_high", "p_event_low", "p_event_close", "trade_count", "usdc_notional",
    "event_signed_taker_flow", "fees_usdc", "maker_count", "taker_count", "table_name",
]


def audit_v2_archive(source_root: Path, *, pinned_commit: str = PINNED_V2_COMMIT) -> dict[str, Any]:
    """Audit compact V2 aggregates and return structured verification flags."""
    root = source_root.resolve()
    manifest_path = root / "source_manifest.json"
    if not manifest_path.is_file():
        manifest_path = root.parent / "source_manifest.json"

    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        actual_commit = manifest.get("commit", "")
        actual_repo = manifest.get("repository", "")
        if actual_commit != pinned_commit:
            raise ValueError(f"V2 commit mismatch: expected {pinned_commit}, got {actual_commit}")
        if actual_repo != EXPECTED_V2_REPOSITORY:
            raise ValueError(f"V2 repository mismatch: expected {EXPECTED_V2_REPOSITORY}, got {actual_repo}")
    else:
        actual_commit = pinned_commit

    aggregates_dir = root / "aggregates" if (root / "aggregates").is_dir() else root
    files = sorted([
        *aggregates_dir.glob("daily_aligned/market_daily__*.parquet"),
        *aggregates_dir.glob("daily_aligned_multi/market_daily__*.parquet"),
    ])
    if not files:
        # Also check direct child globbing if not nested
        files = sorted(aggregates_dir.glob("**/market_daily__*.parquet"))

    if not files:
        raise FileNotFoundError(f"No V2 market_daily Parquet files found in {source_root}")

    schema_ok = True
    price_scale_ok = True
    notional_fee_ok = True
    condition_day_unique_ok = True

    total_rows = 0
    all_days: set[str] = set()
    condition_day_seen: dict[tuple[str, str], dict[str, Any]] = {}
    conflict_count = 0
    duplicate_count = 0

    for path in files:
        frame = pd.read_parquet(path)
        missing_cols = set(REQUIRED_COLUMNS) - set(frame.columns)
        if missing_cols:
            schema_ok = False
            break

        total_rows += len(frame)
        days = frame["day"].astype(str)
        all_days.update(days.unique())

        opens = frame["p_event_open"].to_numpy(dtype=float)
        highs = frame["p_event_high"].to_numpy(dtype=float)
        lows = frame["p_event_low"].to_numpy(dtype=float)
        closes = frame["p_event_close"].to_numpy(dtype=float)

        all_prices = np.concatenate([opens, highs, lows, closes])
        if not np.isfinite(all_prices).all():
            price_scale_ok = False
        elif (all_prices < 0.0).any() or (all_prices > 1.0).any():
            price_scale_ok = False

        if not (lows <= np.minimum(opens, closes) + 1e-9).all():
            price_scale_ok = False
        if not (np.maximum(opens, closes) <= highs + 1e-9).all():
            price_scale_ok = False

        notionals = frame["usdc_notional"].to_numpy(dtype=float)
        fees = frame["fees_usdc"].to_numpy(dtype=float)
        if not (np.isfinite(notionals).all() and np.isfinite(fees).all()):
            notional_fee_ok = False
        elif (notionals < 0.0).any() or (fees < 0.0).any():
            notional_fee_ok = False

        # Check for condition-day uniqueness
        for r in frame[["condition_id", "day", "p_event_open", "p_event_close", "usdc_notional"]].itertuples(index=False):
            key = (str(r.condition_id), str(r.day))
            val = (float(r.p_event_open), float(r.p_event_close), float(r.usdc_notional))
            if key in condition_day_seen:
                prev = condition_day_seen[key]
                if prev == val:
                    duplicate_count += 1
                else:
                    conflict_count += 1
                    condition_day_unique_ok = False
            else:
                condition_day_seen[key] = val

    result = {
        "v2_revision": actual_commit,
        "v2_audit": {
            "schema_verified": schema_ok,
            "price_scale_verified": price_scale_ok,
            "notional_fee_units_verified": notional_fee_ok,
            "condition_day_uniqueness_verified": condition_day_unique_ok,
        },
        "summary": {
            "total_files": len(files),
            "total_rows": total_rows,
            "unique_conditions": len({k[0] for k in condition_day_seen}),
            "unique_condition_days": len(condition_day_seen),
            "duplicate_identical_rows": duplicate_count,
            "conflicting_condition_day_rows": conflict_count,
            "day_range_utc": [min(all_days), max(all_days)] if all_days else None,
            "source_repository": EXPECTED_V2_REPOSITORY,
            "pinned_commit": pinned_commit,
        },
    }

    out_file = root / "v2_audit.json"
    out_file.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    result["audit_file"] = str(out_file)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=Path("work/research-data/polymarket-hf-v2-compact"))
    parser.add_argument("--pinned-commit", default=PINNED_V2_COMMIT)
    args = parser.parse_args()
    res = audit_v2_archive(args.source_root, pinned_commit=args.pinned_commit)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
