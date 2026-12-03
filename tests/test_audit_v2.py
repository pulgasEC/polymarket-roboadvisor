from __future__ import annotations

from pathlib import Path
import pandas as pd

from research.audit_v2 import audit_v2_archive


def _dummy_df(day: str = "2026-05-01", price: float = 0.5, condition: str = "cond1", notional: float = 100.0) -> pd.DataFrame:
    return pd.DataFrame([{
        "condition_id": condition,
        "day": day,
        "first_timestamp": 1777593600,
        "last_timestamp": 1777680000,
        "p_event_open": price,
        "p_event_high": max(price, 0.6),
        "p_event_low": min(price, 0.4),
        "p_event_close": price,
        "trade_count": 10,
        "usdc_notional": notional,
        "event_signed_taker_flow": 5.0,
        "fees_usdc": 0.1,
        "maker_count": 3,
        "taker_count": 4,
        "table_name": "daily_aligned",
    }])


def test_audit_v2_verifies_valid_archive(tmp_path: Path) -> None:
    agg = tmp_path / "aggregates" / "daily_aligned"
    agg.mkdir(parents=True)
    df = _dummy_df()
    df.to_parquet(agg / "market_daily__daily_aligned__2026_05_01.parquet")

    res = audit_v2_archive(tmp_path, pinned_commit="test-commit")

    assert res["v2_revision"] == "test-commit"
    assert res["v2_audit"]["schema_verified"] is True
    assert res["v2_audit"]["price_scale_verified"] is True
    assert res["v2_audit"]["notional_fee_units_verified"] is True
    assert res["v2_audit"]["condition_day_uniqueness_verified"] is True
    assert (tmp_path / "v2_audit.json").is_file()


def test_audit_v2_catches_invalid_price_scale(tmp_path: Path) -> None:
    agg = tmp_path / "aggregates" / "daily_aligned"
    agg.mkdir(parents=True)
    df = _dummy_df(price=1.5)
    df.to_parquet(agg / "market_daily__daily_aligned__2026_05_01.parquet")

    res = audit_v2_archive(tmp_path, pinned_commit="test-commit")
    assert res["v2_audit"]["price_scale_verified"] is False


def test_audit_v2_catches_conflicting_condition_day(tmp_path: Path) -> None:
    agg = tmp_path / "aggregates" / "daily_aligned"
    agg.mkdir(parents=True)
    df1 = _dummy_df(condition="same-cond", price=0.5, notional=100.0)
    df2 = _dummy_df(condition="same-cond", price=0.7, notional=200.0)
    df1.to_parquet(agg / "market_daily__daily_aligned__2026_05_01.parquet")
    df2.to_parquet(agg / "market_daily__daily_aligned__2026_05_01_b.parquet")

    res = audit_v2_archive(tmp_path, pinned_commit="test-commit")
    assert res["v2_audit"]["condition_day_uniqueness_verified"] is False
    assert res["summary"]["conflicting_condition_day_rows"] > 0
