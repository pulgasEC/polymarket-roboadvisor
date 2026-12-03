"""Build daily price-and-flow examples from the compact historical Parquet archive.

This is a retrospective research extract. Aggregated trades are not a replay of
quotes or an execution path, and daily first prints are reference prices only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import pandas as pd
import numpy as np

DEFAULT_SOURCE = Path("work/research-data/polymarket-hf-compact/aggregates")
DEFAULT_OUTPUT = Path("work/research-data/flow-examples.parquet")
SOURCE_COLUMNS = [
    "condition_id", "day", "first_timestamp", "last_timestamp", "p_event_open",
    "p_event_high", "p_event_low", "p_event_close", "trade_count", "usdc_notional",
    "event_signed_taker_flow", "fees_usdc", "maker_count", "taker_count", "table_name",
]
FLOW_FEATURES = [
    "price", "p_close_prev", "change_1d", "range_1d", "signed_flow_ratio",
    "log_notional", "log_trade_count", "log_maker_count", "log_taker_count",
    "change_prev_close", "has_prev_close",
]
OUTPUT_COLUMNS = [
    "market_slug", "source_version", "event_family", "decision_ts", "feature_available_ts", "label_ts",
    "label_status", *FLOW_FEATURES, "future_price_change_24h",
]
REQUIRED_SOURCE_COLUMNS = set(SOURCE_COLUMNS)
MAX_ADJACENT_DAY_SECONDS = 2 * 24 * 60 * 60
FEATURE_AVAILABILITY_DELAY_SECONDS = 5 * 60
LIMITATIONS = [
    "The archive contains compact daily trade aggregates, not point-in-time market metadata, quotes, order books, or a trade-by-trade executable replay.",
    "Features for day T are assumed available at 00:05 UTC on T+1; only markets whose T+1 first trade is at or after that time are retained. This conditions on a future first-trade timestamp and cannot model fills available at 00:05.",
    "Entry and exit references are the first observed trade prices on adjacent calendar days, not executable quotes or guaranteed fills. The elapsed time between those prints varies; timestamps are retained for purge and cash release.",
    "Eligible entry decisions are retained when a fully covered exit day has no market trade, with no label; unknown-exit accounting must use a conservative policy. Incomplete archive horizons are right-censored and omitted.",
    "Condition ID is used as event family for strict condition-level purging; related negative-risk/event markets cannot be grouped because event mapping is absent.",
    "Final resolution and post-trade outcomes are not labels or features; signed flow and daily prices are retrospective aggregates whose source-level availability latency is not recorded.",
    "The available compact archive currently identifies a V1 source revision; no V2 schema, price-scale, fee/notional-unit, or condition/day uniqueness audit is asserted by this builder.",
]


def _day(value: Any) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    return date.fromisoformat(str(value)[:10])


def _midnight_utc(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=timezone.utc)


def _iso_utc(epoch_seconds: int) -> str:
    return datetime.fromtimestamp(int(epoch_seconds), tz=timezone.utc).isoformat()


def _number(row: dict[str, Any], field: str) -> float | None:
    try:
        value = float(row[field])
    except (KeyError, TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def examples_for_records(
    records: Iterable[dict[str, Any]],
    *,
    rejection_counts: Counter[str] | None = None,
    covered_days: set[date] | None = None,
    source_version: str = "unspecified",
    qualify_market_slug: bool = False,
) -> list[dict[str, Any]]:
    """Create adjacent-calendar-day examples; no price or feature is carried forward."""
    count = rejection_counts if rejection_counts is not None else Counter()
    def inc(key: str) -> None:
        count[key] = count.get(key, 0) + 1

    by_condition: dict[str, dict[date, dict[str, Any]]] = defaultdict(dict)
    conflicting: set[str] = set()
    for row in records:
        condition_id = str(row.get("condition_id") or "")
        try:
            day = _day(row.get("day"))
        except (TypeError, ValueError):
            inc("invalid_day")
            continue
        if not condition_id:
            inc("missing_condition_id")
            continue
        previous = by_condition[condition_id].get(day)
        if previous is not None:
            if previous != row:
                conflicting.add(condition_id)
                inc("duplicate_condition_day_conflict")
            else:
                inc("duplicate_condition_day_identical")
            continue
        by_condition[condition_id][day] = row

    output: list[dict[str, Any]] = []
    for condition_id, days in by_condition.items():
        if condition_id in conflicting:
            inc("conditions_rejected_for_duplicate_conflict")
            continue
        for feature_day in sorted(days):
            entry_day = feature_day + timedelta(days=1)
            exit_day = feature_day + timedelta(days=2)
            feature_row = days[feature_day]
            entry_row = days.get(entry_day)
            exit_row = days.get(exit_day)
            if entry_row is None:
                if covered_days is not None and entry_day not in covered_days:
                    inc("right_censored_entry_day")
                    continue
                inc("missing_entry_day_trade")
                continue

            entry_day_start = _midnight_utc(entry_day)
            exit_day_start = _midnight_utc(exit_day)
            try:
                entry_ts = int(entry_row["first_timestamp"])
            except (KeyError, TypeError, ValueError):
                inc("invalid_entry_timestamp")
                continue
            available_ts = int((entry_day_start + timedelta(seconds=FEATURE_AVAILABILITY_DELAY_SECONDS)).timestamp())
            if entry_ts < available_ts:
                inc("entry_before_feature_availability")
                continue
            if not int(entry_day_start.timestamp()) <= entry_ts < int(exit_day_start.timestamp()):
                inc("entry_timestamp_outside_declared_day")
                continue
            open_price = _number(feature_row, "p_event_open")
            high_price = _number(feature_row, "p_event_high")
            low_price = _number(feature_row, "p_event_low")
            close_price = _number(feature_row, "p_event_close")
            entry_price = _number(entry_row, "p_event_open")
            exit_price = _number(exit_row, "p_event_open") if exit_row is not None else None
            notional = _number(feature_row, "usdc_notional")
            signed_flow = _number(feature_row, "event_signed_taker_flow")
            trade_count = _number(feature_row, "trade_count")
            maker_count = _number(feature_row, "maker_count")
            taker_count = _number(feature_row, "taker_count")
            feature_values = [open_price, high_price, low_price, close_price, entry_price,
                              notional, signed_flow, trade_count, maker_count, taker_count]
            if any(value is None for value in feature_values):
                inc("invalid_numeric_source_value")
                continue
            assert open_price is not None and high_price is not None and low_price is not None
            assert close_price is not None and entry_price is not None
            assert notional is not None and signed_flow is not None and trade_count is not None
            assert maker_count is not None and taker_count is not None
            if not all(0.0 <= p <= 1.0 for p in (open_price, high_price, low_price, close_price, entry_price)):
                inc("price_outside_unit_interval")
                continue
            if high_price < low_price or not (low_price <= min(open_price, close_price) <= max(open_price, close_price) <= high_price):
                inc("invalid_feature_ohlc")
                continue
            if not 0.0 < entry_price < 1.0 or notional <= 0 or min(trade_count, maker_count, taker_count) < 0:
                inc("unusable_entry_or_flow_denominator")
                continue

            prior_day_close = _number(days[feature_day - timedelta(days=1)], "p_event_close") if feature_day - timedelta(days=1) in days else None
            has_prev_close = prior_day_close is not None and 0.0 <= prior_day_close <= 1.0
            feature_available_ts = available_ts
            output_market_id = f"{condition_id}@{source_version}" if qualify_market_slug else condition_id
            base = {
                "market_slug": output_market_id,
                "event_family": condition_id,
                "decision_ts": _iso_utc(entry_ts),
                "feature_available_ts": _iso_utc(feature_available_ts),
                "label_ts": None,
                "source_version": source_version,
                "label_status": "missing_nextday_trade",
                "price": entry_price,
                "p_close_prev": close_price,
                "change_1d": close_price - open_price,
                "range_1d": high_price - low_price,
                "signed_flow_ratio": signed_flow / notional,
                "log_notional": math.log1p(notional),
                "log_trade_count": math.log1p(trade_count),
                "log_maker_count": math.log1p(maker_count),
                "log_taker_count": math.log1p(taker_count),
                "change_prev_close": close_price - prior_day_close if has_prev_close else 0.0,
                "has_prev_close": float(has_prev_close),
                "future_price_change_24h": float("nan"),
            }
            if exit_row is None and covered_days is not None and exit_day not in covered_days:
                inc("right_censored_horizon")
                continue
            if exit_row is None or exit_price is None or not 0.0 <= exit_price <= 1.0:
                output.append(base)
                inc("missing_nextday_trade")
                continue
            try:
                exit_ts = int(exit_row["first_timestamp"])
            except (KeyError, TypeError, ValueError):
                output.append(base)
                inc("missing_nextday_trade")
                continue
            if not int(exit_day_start.timestamp()) <= exit_ts < int((exit_day_start + timedelta(days=1)).timestamp()) or exit_ts <= entry_ts:
                output.append(base)
                inc("missing_nextday_trade")
                continue
            base.update({
                "label_ts": _iso_utc(exit_ts),
                "label_status": "labeled",
                "future_price_change_24h": exit_price - entry_price,
            })
            output.append(base)
            inc("accepted")
    return output


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _coverage_metadata(source_root: Path) -> tuple[set[date], dict[str, Any]]:
    metadata_root = source_root
    metadata_names = ("source_manifest.json", "progress.json", "processed_ledger_compact.json")
    if not all((metadata_root / name).is_file() for name in metadata_names):
        metadata_root = source_root.parent
    manifest_path, progress_path, ledger_path = (metadata_root / name for name in metadata_names)
    inventory_path = metadata_root / "inventory.json"
    if not all(path.is_file() for path in (manifest_path, progress_path, ledger_path, inventory_path)):
        return set(), {"coverage_complete": False, "coverage_status": "missing manifest/progress/processed-ledger evidence"}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    progress = json.loads(progress_path.read_text(encoding="utf-8"))
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    expected_files = {str(item["path"]) for item in manifest.get("files", [])}
    completed_items = ledger.get("completed", [])
    completed_paths = {str(item.get("path")) for item in completed_items}
    outputs_exist = all(
        Path(str(item.get("market_output", ""))).is_file()
        for item in completed_items
        if str(item.get("path", "")).startswith(("daily_aligned/", "daily_aligned_multi/"))
    )
    complete = bool(
        expected_files
        and progress.get("scope") == "full"
        and inventory.get("scope") == "full"
        and int(progress.get("selected_files", -1)) == len(expected_files)
        and int(progress.get("completed_files", -1)) == len(expected_files)
        and inventory.get("scope") == "full"
        and int(inventory.get("selected_files", -1)) == len(expected_files)
        and len(inventory.get("processed_files", [])) == len(expected_files)
        and expected_files.issubset(completed_paths)
        and outputs_exist
    )
    expected_by_day: dict[date, set[str]] = defaultdict(set)
    for source_path in expected_files:
        if source_path.startswith(("daily_aligned/", "daily_aligned_multi/")):
            match = re.search(r"(\d{4})_(\d{2})_(\d{2})\.parquet$", source_path)
            if match:
                expected_by_day[date(*(int(part) for part in match.groups()))].add(source_path)
    covered_by_day: dict[date, set[str]] = defaultdict(set)
    for source_path in completed_paths:
        if source_path.startswith(("daily_aligned/", "daily_aligned_multi/")):
            match = re.search(r"(\d{4})_(\d{2})_(\d{2})\.parquet$", source_path)
            if match:
                item = next((row for row in completed_items if row.get("path") == source_path), None)
                if item and Path(str(item.get("market_output", ""))).is_file():
                    covered_by_day[date(*(int(part) for part in match.groups()))].add(source_path)
    covered_days = {day for day, expected in expected_by_day.items() if expected.issubset(covered_by_day.get(day, set()))}
    v2_audit_file = metadata_root / "v2_audit.json"
    if not v2_audit_file.is_file():
        v2_audit_file = source_root / "v2_audit.json"
    v2_revision = None
    v2_audit = {
        "schema_verified": False,
        "price_scale_verified": False,
        "notional_fee_units_verified": False,
        "condition_day_uniqueness_verified": False,
    }
    if v2_audit_file.is_file():
        try:
            v2_data = json.loads(v2_audit_file.read_text(encoding="utf-8"))
            v2_revision = v2_data.get("v2_revision")
            v2_audit = v2_data.get("v2_audit", v2_audit)
        except Exception:
            pass
    return covered_days, {
        "coverage_complete": complete,
        "coverage_status": "complete" if complete else "partial or unverifiable; missing exits are censored, not losses",
        "progress_scope": progress.get("scope"),
        "progress_selected_files": progress.get("selected_files"),
        "progress_completed_files": progress.get("completed_files"),
        "manifest_file_count": len(expected_files),
        "fully_covered_calendar_days": len(covered_days),
        "covered_day_range_utc": [min(covered_days).isoformat(), max(covered_days).isoformat()] if covered_days else None,
        "source_revision": manifest.get("commit", ""),
        "manifest_sha256": _sha256(manifest_path),
        "metadata_hashes": {path.name: _sha256(path) for path in (manifest_path, progress_path, ledger_path, inventory_path)},
        "v2_revision": v2_revision,
        "v2_audit": v2_audit,
    }


def load_source(
    source_roots: list[Path] | Path,
    source_versions: list[str] | None = None,
    *,
    v2_audit_override: dict[str, Any] | None = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    roots = [source_roots] if isinstance(source_roots, Path) else list(source_roots)
    versions = list(source_versions or [])
    if not versions and len(roots) == 1:
        versions = ["v1"]
    if not roots or len(versions) != len(roots) or len(set(versions)) != len(versions):
        raise ValueError("Provide one unique --source-version tag for every --source-root")

    examples: list[dict[str, Any]] = []
    inventories: list[dict[str, Any]] = []
    all_days: list[str] = []
    total_rows = 0
    total_conditions = 0
    flattened_inventory: list[dict[str, Any]] = []
    revisions: list[str] = []
    manifest_hashes: list[str] = []
    for source_root, source_version in zip(roots, versions, strict=True):
        covered_days, coverage_info = _coverage_metadata(source_root)
        files = sorted([*source_root.glob("daily_aligned/market_daily__*.parquet"), *source_root.glob("daily_aligned_multi/market_daily__*.parquet")])
        if not files:
            raise FileNotFoundError(f"No market_daily Parquet files found under {source_root}")
        tables: list[pd.DataFrame] = []
        file_inventory = []
        source_counts: Counter[str] = Counter()
        days: list[str] = []
        for path in files:
            frame = pd.read_parquet(path, columns=SOURCE_COLUMNS)
            missing = REQUIRED_SOURCE_COLUMNS - set(frame.columns)
            if missing:
                raise ValueError(f"{path} is missing columns: {sorted(missing)}")
            source_counts[path.parent.name] += len(frame)
            days.extend(frame["day"].astype(str).tolist())
            tables.append(frame)
            file_inventory.append({"path": str(path.relative_to(source_root)), "bytes": path.stat().st_size, "sha256": _sha256(path), "rows": len(frame)})
            flattened_inventory.append({"path": str(path.resolve()), "bytes": path.stat().st_size, "sha256": file_inventory[-1]["sha256"], "rows": len(frame), "source_version": source_version})
        combined = pd.concat(tables, ignore_index=True)
        rejection_counts: Counter[str] = Counter()
        examples.extend(examples_for_records(
            combined.to_dict(orient="records"), rejection_counts=rejection_counts,
            source_version=source_version, qualify_market_slug=len(roots) > 1, covered_days=covered_days,
        ))
        total_rows += len(combined)
        total_conditions += int(combined["condition_id"].nunique())
        all_days.extend(days)
        revisions.append(str(coverage_info.get("source_revision") or ""))
        manifest_hashes.append(str(coverage_info.get("manifest_sha256") or ""))
        inventories.append({
            "version": source_version,
            "root": str(source_root.resolve()),
            **coverage_info,
            "source_file_count": len(files),
            "source_rows_by_directory": dict(source_counts),
            "source_day_range_utc": [min(days), max(days)] if days else None,
            "input_files": file_inventory,
            "source_rows": len(combined),
            "unique_condition_ids": int(combined["condition_id"].nunique()),
            "source_condition_day_duplicates": int(combined.duplicated(["condition_id", "day"]).sum()),
            "rejection_counts": dict(rejection_counts),
        })
    v2_revision_top = None
    v2_audit_top = {
        "schema_verified": False,
        "price_scale_verified": False,
        "notional_fee_units_verified": False,
        "condition_day_uniqueness_verified": False,
    }
    for inv in inventories:
        if inv.get("v2_revision"):
            v2_revision_top = inv["v2_revision"]
        if inv.get("v2_audit") and any(inv["v2_audit"].values()):
            v2_audit_top = inv["v2_audit"]
    if v2_audit_override:
        v2_revision_top = v2_audit_override.get("v2_revision", v2_revision_top)
        v2_audit_top = v2_audit_override.get("v2_audit", v2_audit_top)

    if len(manifest_hashes) == 1:
        manifest_digest = manifest_hashes[0] if manifest_hashes[0] else ""
    elif manifest_hashes and all(manifest_hashes):
        manifest_digest = hashlib.sha256("".join(sorted(manifest_hashes)).encode("ascii")).hexdigest()
    else:
        manifest_digest = ""

    audit = {
        "source_mode": "read-only Parquet inputs",
        "source_revision": ",".join(sorted(set(revisions))) if revisions and all(revisions) else "unverified",
        "manifest_sha256": manifest_digest,
        "input_files": flattened_inventory,
        "v2_revision": v2_revision_top,
        "v2_audit": v2_audit_top,
        "sources": inventories,
        "coverage_complete": all(source.get("coverage_complete", False) for source in inventories),
        "source_rows": total_rows,
        "unique_condition_ids_across_sources_sum": total_conditions,
        "source_day_range_utc": [min(all_days), max(all_days)] if all_days else None,
        "examples_written": len(examples),
        "labeled_examples": sum(row["label_status"] == "labeled" for row in examples),
        "unlabeled_missing_exit_examples": sum(row["label_status"] == "missing_nextday_trade" for row in examples),
        "feature_availability_assumption": "completed day T features available at 00:05 UTC on T+1; require T+1 first_timestamp >= availability",
        "elapsed_entry_to_label_hours_quantiles": _elapsed_quantiles(examples),
        "features": FLOW_FEATURES,
        "target": "future_price_change_24h (day T+2 first reference price minus day T+1 first reference price); unlabeled missing exits retained with NaN",
        "limitations": LIMITATIONS,
    }
    return pd.DataFrame(examples, columns=OUTPUT_COLUMNS), audit


def _elapsed_quantiles(examples: list[dict[str, Any]]) -> dict[str, float]:
    labeled = [row for row in examples if row["label_ts"] is not None]
    if not labeled:
        return {}
    hours = np.asarray([
        (datetime.fromisoformat(row["label_ts"]) - datetime.fromisoformat(row["decision_ts"])).total_seconds() / 3600
        for row in labeled
    ], dtype=float)
    return {str(q): float(np.quantile(hours, q)) for q in (0.0, 0.1, 0.5, 0.9, 1.0)}


def build(source_root: Path, output_path: Path) -> dict[str, Any]:
    frame, audit = load_source(source_root)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(output_path, index=False)
    audit["output_path"] = str(output_path.resolve())
    audit_path = output_path.with_name("flow-examples-audit.json")
    audit_path.write_text(json.dumps(audit, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    audit["audit_path"] = str(audit_path.resolve())
    return audit


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, action="append")
    parser.add_argument("--source-version", action="append")
    parser.add_argument("--v2-audit", type=Path, default=None)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    roots = args.source_root or [DEFAULT_SOURCE]
    versions = args.source_version or (["v1"] if len(roots) == 1 else [])
    v2_audit_override = json.loads(args.v2_audit.read_text(encoding="utf-8")) if args.v2_audit and args.v2_audit.is_file() else None
    frame, audit = load_source(roots, versions, v2_audit_override=v2_audit_override)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(args.output, index=False)
    audit["output_path"] = str(args.output.resolve())
    audit_path = args.output.with_name("flow-examples-audit.json")
    audit_path.write_text(json.dumps(audit, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    audit["audit_path"] = str(audit_path.resolve())
    print(json.dumps({k: v for k, v in audit.items() if k not in {"sources", "input_files", "limitations"}}, indent=2))


if __name__ == "__main__":
    main()
