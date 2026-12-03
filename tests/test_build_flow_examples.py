from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from math import isclose, log1p
from pathlib import Path

from research.build_flow_examples import examples_for_records


def _row(day: date, *, first_hour: int = 1, open_price: float = 0.2, high: float = 0.4, low: float = 0.1, close: float = 0.3, notional: float = 10.0, flow: float = 2.0) -> dict:
    midnight = datetime.combine(day, time.min, tzinfo=timezone.utc)
    return {
        "condition_id": "condition-1",
        "day": day.isoformat(),
        "first_timestamp": int((midnight + timedelta(hours=first_hour)).timestamp()),
        "last_timestamp": int((midnight + timedelta(hours=first_hour, minutes=2)).timestamp()),
        "p_event_open": open_price,
        "p_event_high": high,
        "p_event_low": low,
        "p_event_close": close,
        "trade_count": 9,
        "usdc_notional": notional,
        "event_signed_taker_flow": flow,
        "fees_usdc": 0.0,
        "maker_count": 4,
        "taker_count": 3,
        "table_name": "daily_aligned",
    }


def test_builds_flow_features_from_completed_prior_day_and_adjacent_opens() -> None:
    t = date(2025, 1, 10)
    previous = _row(t - timedelta(days=1), close=0.25)
    feature = _row(t, open_price=0.2, high=0.5, low=0.1, close=0.4, notional=19.0, flow=-9.5)
    entry = _row(t + timedelta(days=1), first_hour=0, open_price=0.55)
    entry["first_timestamp"] = int((datetime.combine(t + timedelta(days=1), time.min, tzinfo=timezone.utc) + timedelta(minutes=5)).timestamp())
    exit_ = _row(t + timedelta(days=2), first_hour=0, open_price=1.0)

    out = examples_for_records([previous, feature, entry, exit_])

    assert len(out) == 2  # The following completed day can itself be a feature day.
    example = next(row for row in out if row["p_close_prev"] == 0.4)
    assert example["market_slug"] == example["event_family"] == "condition-1"
    assert example["price"] == 0.55
    assert example["p_close_prev"] == 0.4
    assert isclose(example["change_1d"], 0.2)
    assert isclose(example["range_1d"], 0.4)
    assert isclose(example["signed_flow_ratio"], -0.5)
    assert isclose(example["log_notional"], log1p(19.0))
    assert isclose(example["change_prev_close"], 0.15)
    assert example["has_prev_close"] == 1.0
    assert isclose(example["future_price_change_24h"], 0.45)
    assert example["label_status"] == "labeled"


def test_filters_entry_before_feature_availability_and_keeps_missing_exit_unlabeled() -> None:
    t = date(2025, 1, 10)
    feature = _row(t)
    too_early_entry = _row(t + timedelta(days=1), first_hour=0)
    too_early_entry["first_timestamp"] -= 60
    counts = {}
    assert examples_for_records([feature, too_early_entry], rejection_counts=counts) == []
    assert counts["entry_before_feature_availability"] == 1

    available_entry = _row(t + timedelta(days=1), first_hour=0)
    available_entry["first_timestamp"] = int((datetime.combine(t + timedelta(days=1), time.min, tzinfo=timezone.utc) + timedelta(minutes=5)).timestamp())
    counts = {}
    out = examples_for_records([feature, available_entry], rejection_counts=counts)
    assert len(out) == 1
    assert out[0]["label_status"] == "missing_nextday_trade"
    assert out[0]["label_ts"] is None
    assert out[0]["future_price_change_24h"] != out[0]["future_price_change_24h"]
    assert counts["missing_nextday_trade"] == 1


def test_does_not_carry_prices_across_a_missing_calendar_day() -> None:
    t = date(2025, 1, 10)
    feature = _row(t)
    entry = _row(t + timedelta(days=1), first_hour=0)
    entry["first_timestamp"] = int((datetime.combine(t + timedelta(days=1), time.min, tzinfo=timezone.utc) + timedelta(minutes=5)).timestamp())
    later = _row(t + timedelta(days=3), first_hour=0)
    out = examples_for_records([feature, entry, later])
    assert len(out) == 1
    assert out[0]["label_status"] == "missing_nextday_trade"
    assert out[0]["label_ts"] is None


def test_missing_previous_day_close_is_explicit_and_extreme_exit_is_kept() -> None:
    t = date(2025, 1, 10)
    feature = _row(t)
    entry = _row(t + timedelta(days=1), first_hour=0, open_price=0.7)
    entry["first_timestamp"] = int((datetime.combine(t + timedelta(days=1), time.min, tzinfo=timezone.utc) + timedelta(minutes=5)).timestamp())
    exit_ = _row(t + timedelta(days=2), first_hour=0, open_price=0.0)
    example = examples_for_records([feature, entry, exit_])[0]
    assert example["change_prev_close"] == 0.0
    assert example["has_prev_close"] == 0.0
    assert example["future_price_change_24h"] == -0.7
    assert example["label_status"] == "labeled"


def test_conflicting_duplicate_condition_day_is_rejected() -> None:
    t = date(2025, 1, 10)
    row = _row(t)
    duplicate = {**row, "p_event_close": 0.9}
    counts = {}
    assert examples_for_records([row, duplicate], rejection_counts=counts) == []
    assert counts["conditions_rejected_for_duplicate_conflict"] == 1


def test_partial_archive_horizon_is_censored_not_emitted_as_unknown_loss() -> None:
    t = date(2025, 1, 10)
    feature = _row(t)
    entry = _row(t + timedelta(days=1), first_hour=0)
    entry["first_timestamp"] = int((datetime.combine(t + timedelta(days=1), time.min, tzinfo=timezone.utc) + timedelta(minutes=5)).timestamp())
    counts = {}
    rows = examples_for_records([feature, entry], covered_days={t, t + timedelta(days=1)}, rejection_counts=counts)
    assert rows == []
    assert counts["right_censored_horizon"] == 1


def test_missing_exit_inside_fully_covered_archive_is_retained_unlabeled() -> None:
    t = date(2025, 1, 10)
    feature = _row(t)
    entry = _row(t + timedelta(days=1), first_hour=0)
    entry["first_timestamp"] = int((datetime.combine(t + timedelta(days=1), time.min, tzinfo=timezone.utc) + timedelta(minutes=5)).timestamp())
    counts = {}
    rows = examples_for_records([feature, entry], covered_days={t, t + timedelta(days=1), t + timedelta(days=2)}, rejection_counts=counts)
    assert rows[0]["label_status"] == "missing_nextday_trade"
    assert counts["missing_nextday_trade"] == 1


def test_coverage_metadata_reads_v2_audit_file(tmp_path: Path) -> None:
    import json
    from research.build_flow_examples import _coverage_metadata

    (tmp_path / "source_manifest.json").write_text(json.dumps({"commit": "rev1", "files": []}))
    (tmp_path / "progress.json").write_text(json.dumps({"scope": "full", "selected_files": 0, "completed_files": 0}))
    (tmp_path / "processed_ledger_compact.json").write_text(json.dumps({"completed": []}))
    (tmp_path / "inventory.json").write_text(json.dumps({"scope": "full", "selected_files": 0, "processed_files": []}))
    (tmp_path / "v2_audit.json").write_text(json.dumps({
        "v2_revision": "v2-commit",
        "v2_audit": {
            "schema_verified": True,
            "price_scale_verified": True,
            "notional_fee_units_verified": True,
            "condition_day_uniqueness_verified": True,
        },
    }))

    days, info = _coverage_metadata(tmp_path)
    assert info["v2_revision"] == "v2-commit"
    assert info["v2_audit"]["schema_verified"] is True
    assert info["v2_audit"]["price_scale_verified"] is True

