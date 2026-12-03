from __future__ import annotations

from datetime import datetime, timezone
from math import isclose

from research.build_examples import DAY_SECONDS, event_family, examples_for_market


def _ts(day: int) -> int:
    return int(datetime(2025, 1, day, tzinfo=timezone.utc).timestamp())


def test_features_use_only_prices_at_or_before_decision() -> None:
    decision = _ts(15)
    prior = [(decision - 86400, 0.30), (decision - 6 * 3600, 0.40), (decision - 3600, 0.45), (decision, 0.50)]
    exit_point = (decision + DAY_SECONDS, 0.70)
    before = examples_for_market("event-123", _ts(30), prior + [exit_point], grid_start=decision, grid_end=decision)
    after = examples_for_market("event-123", _ts(30), prior + [(decision + 1800, 0.99), exit_point], grid_start=decision, grid_end=decision)

    assert len(before) == len(after) == 1
    fields = ("price", "change_1h", "change_6h", "change_24h", "variability_24h", "observations_24h")
    assert {key: before[0][key] for key in fields} == {key: after[0][key] for key in fields}
    assert isclose(after[0]["future_price_change_24h"], 0.2)
    assert after[0]["label_ts"] == datetime.fromtimestamp(decision + DAY_SECONDS, timezone.utc).isoformat()


def test_rejects_stale_entry_lag_and_missing_observations() -> None:
    decision = _ts(15)
    stale_entry = [(decision - 86400, 0.3), (decision - 6 * 3600, 0.35), (decision - 4 * 3600, 0.4), (decision - 3 * 3600, 0.45)]
    assert examples_for_market("market", _ts(30), stale_entry, grid_start=decision, grid_end=decision) == []

    stale_lag = [(decision - 86400 - 3 * 3600, 0.3), (decision - 6 * 3600, 0.4), (decision - 3600, 0.45), (decision, 0.5)]
    assert examples_for_market("market", _ts(30), stale_lag + [(decision + DAY_SECONDS, 0.6)], grid_start=decision, grid_end=decision) == []

    only_two = [(decision - 86400, 0.4), (decision, 0.5), (decision + DAY_SECONDS, 0.6)]
    assert examples_for_market("market", _ts(30), only_two, grid_start=decision, grid_end=decision) == []


def test_rejects_late_label_and_market_resolved_before_exit() -> None:
    decision = _ts(15)
    prior = [(decision - 86400, 0.3), (decision - 6 * 3600, 0.4), (decision - 3600, 0.45), (decision, 0.5)]
    late = prior + [(decision + DAY_SECONDS + 3 * 3600, 0.6)]
    assert examples_for_market("market", _ts(30), late, grid_start=decision, grid_end=decision) == []

    exact = prior + [(decision + DAY_SECONDS, 0.6)]
    assert examples_for_market("market", decision + DAY_SECONDS, exact, grid_start=decision, grid_end=decision) == []


def test_event_family_strips_numeric_and_date_slug_tokens() -> None:
    assert event_family("sample-event-2025-01-15-482") == "sample-event"


def test_rejects_conflicting_prices_at_same_timestamp() -> None:
    decision = _ts(15)
    points = [(decision - 86400, 0.3), (decision - 6 * 3600, 0.4), (decision - 3600, 0.45), (decision, 0.5), (decision, 0.6), (decision + DAY_SECONDS, 0.7)]
    rejected = {}
    assert examples_for_market("market", _ts(30), points, grid_start=decision, grid_end=decision, rejection_counts=rejected) == []
    assert rejected == {"duplicate_timestamp_conflict": 1}
