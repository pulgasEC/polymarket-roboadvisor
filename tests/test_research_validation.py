from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from research.validate_models import FEATURES, TARGET, _bootstrap, _fit_predict, training_rows, simulate_portfolio, ModelSpec


def _row(slug: str, family: str, decision: str, label: str, price: float, delta: float) -> dict[str, object]:
    return {
        "market_slug": slug,
        "event_family": family,
        "decision_ts": decision,
        "label_ts": label,
        "price": price,
        "change_1h": 0.01,
        "change_6h": 0.02,
        "change_24h": 0.03,
        "variability_24h": 0.04,
        "observations_24h": 6,
        TARGET: delta,
    }


def test_simulation_caps_positions_and_never_borrows() -> None:
    decision = "2025-10-01T00:00:00+00:00"
    label = "2025-10-02T00:00:00+00:00"
    frame = pd.DataFrame([_row(f"market-{i}", f"family-{i}", decision, label, 0.5, 0.1) for i in range(12)])
    result = simulate_portfolio(frame, np.full(len(frame), 0.2), 0.03, 0.01)

    assert result["ending_cash"] >= 0
    assert all(trade["side"] in {"YES", "NO"} for trade in result["trades"])
    assert sum(trade["debit"] for trade in result["trades"]) <= 500.0 + 1e-9
    assert all(trade["debit"] <= 50.0 + 1e-9 for trade in result["trades"])
    assert len(result["trades"]) <= 10  # the 50% daily batch cap and 5% market cap


def test_market_cannot_reenter_before_its_observed_exit() -> None:
    frame = pd.DataFrame([
        _row("same-market", "same-family", "2025-10-01T00:00:00+00:00", "2025-10-02T00:00:00+00:00", 0.5, 0.1),
        _row("same-market", "same-family", "2025-10-01T12:00:00+00:00", "2025-10-02T12:00:00+00:00", 0.6, 0.1),
        _row("same-market", "same-family", "2025-10-02T00:00:00+00:00", "2025-10-03T00:00:00+00:00", 0.6, 0.1),
    ])
    result = simulate_portfolio(frame, np.full(len(frame), 0.2), 0.03, 0.0)

    assert len(result["trades"]) == 2
    first, second = result["trades"]
    assert first["exit_ts"] == second["entry_ts"]
    assert first["entry_ts"] < first["exit_ts"]


def test_no_positions_use_complement_price_for_wins_and_losses() -> None:
    decision = "2025-10-01T00:00:00+00:00"
    label = "2025-10-02T00:00:00+00:00"
    losing = pd.DataFrame([_row("no-loss", "f1", decision, label, 0.8, 0.1)])
    winning = pd.DataFrame([_row("no-win", "f2", decision, label, 0.8, -0.1)])

    loss = simulate_portfolio(losing, np.array([-0.2]), 0.03, 0.0)["trades"][0]
    win = simulate_portfolio(winning, np.array([-0.2]), 0.03, 0.0)["trades"][0]

    assert loss["side"] == win["side"] == "NO"
    assert loss["entry_price"] == pytest.approx(win["entry_price"]) == pytest.approx(0.2)
    assert loss["exit_price"] == pytest.approx(0.1) and loss["pnl"] < 0
    assert win["exit_price"] == pytest.approx(0.3) and win["pnl"] > 0


def test_training_purges_embargo_and_heldout_families() -> None:
    boundary = pd.Timestamp("2025-10-01T00:00:00Z")
    frame = pd.DataFrame([
        _row("eligible", "dev-a", "2025-09-01T00:00:00+00:00", "2025-09-23T00:00:00+00:00", 0.5, 0.1),
        _row("embargo", "dev-b", "2025-09-01T00:00:00+00:00", "2025-09-24T00:00:00+00:00", 0.5, 0.1),
        _row("heldout", "test-family", "2025-09-01T00:00:00+00:00", "2025-09-23T00:00:00+00:00", 0.5, 0.1),
    ])

    kept = training_rows(frame, boundary, {"test-family"})

    assert kept["market_slug"].tolist() == ["eligible"]


def test_prediction_uses_only_declared_features_not_future_label() -> None:
    train = pd.DataFrame([
        _row("a", "fa", "2025-01-01T00:00:00+00:00", "2025-01-02T00:00:00+00:00", 0.2, 0.1),
        _row("b", "fb", "2025-01-03T00:00:00+00:00", "2025-01-04T00:00:00+00:00", 0.8, -0.1),
    ])
    predict = pd.DataFrame([_row("c", "fc", "2025-01-05T00:00:00+00:00", "2025-01-06T00:00:00+00:00", 0.4, 0.1)])
    changed_future = predict.copy()
    changed_future.loc[0, TARGET] = -0.9

    before = _fit_predict(ModelSpec("ridge"), train, predict)
    after = _fit_predict(ModelSpec("ridge"), train, changed_future)

    assert FEATURES == ["price", "change_1h", "change_6h", "change_24h", "variability_24h", "observations_24h"]
    assert np.allclose(before, after)


def test_two_side_cost_is_charged_and_family_cap_is_not_exceeded() -> None:
    decision = "2025-10-01T00:00:00+00:00"
    label = "2025-10-02T00:00:00+00:00"
    frame = pd.DataFrame([_row(f"market-{i}", "one-family", decision, label, 0.5, 0.1) for i in range(4)])
    result = simulate_portfolio(frame, np.full(len(frame), 0.2), 0.03, 0.01)

    assert sum(trade["debit"] for trade in result["trades"]) <= 100.0 + 1e-9
    assert all(trade["debit"] == pytest.approx(50.0) for trade in result["trades"])
    trade = result["trades"][0]
    expected_shares = 50.0 / (0.5 + 0.01)
    assert trade["shares"] == pytest.approx(expected_shares)
    assert trade["pnl"] == pytest.approx(expected_shares * ((0.6 - 0.01) - (0.5 + 0.01)))


def test_small_monthly_bootstrap_reports_no_confidence_interval() -> None:
    summary = _bootstrap([{"return": 0.1}, {"return": -0.1}, {"return": 0.02}], {"family": [0.1]}, trials=15)

    assert summary["replicates"] == 10_000
    assert summary["monthly_sample_size"] == 3
    assert summary["monthly_median_return_bonferroni_ci"] is None
    assert summary["family_cluster_mean_trade_return_bonferroni_ci"] is None


def test_family_bootstrap_samples_observed_trade_clusters() -> None:
    families = {f"family-{i}": [i / 100.0, (i + 1) / 100.0] for i in range(5)}
    summary = _bootstrap([], families, trials=15)

    assert summary["family_count"] == 5
    assert summary["family_cluster_mean_trade_return_bonferroni_ci"] is not None
    assert summary["family_cluster_mean_trade_return_bonferroni_ci"][0] <= summary["family_cluster_mean_trade_return_bonferroni_ci"][1]


def test_month_end_uses_available_unsignaled_prices_and_labels_partial_month() -> None:
    frame = pd.DataFrame([
        _row("held-market", "family", "2025-06-30T00:00:00+00:00", "2025-07-01T00:00:00+00:00", 0.5, 0.1),
        _row("held-market", "family", "2025-06-30T12:00:00+00:00", "2025-07-01T12:00:00+00:00", 0.9, -0.1),
    ])

    result = simulate_portfolio(frame, np.array([0.2, 0.01]), 0.03, 0.0)

    assert result["monthly"][0]["month"] == "2025-06"
    assert result["monthly"][0]["equity"] > 1000.0
    assert result["partial_period"]["month"] == "2025-07"
    assert result["partial_period"]["label"] == "partial; excluded from full-month statistics"
