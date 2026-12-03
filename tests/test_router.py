from __future__ import annotations

import numpy as np
import pandas as pd

from research.router import (
    BlendedRegressor,
    ClassificationMetaLabeler,
    HierarchicalMoERouter55,
    HierarchicalRegimeRouter,
)


def _synthetic_flow_df(n_samples: int = 120) -> tuple[pd.DataFrame, np.ndarray]:
    rng = np.random.default_rng(42)
    features = [
        "price", "p_close_prev", "change_1d", "range_1d", "signed_flow_ratio",
        "log_notional", "log_trade_count", "log_maker_count", "log_taker_count",
        "change_prev_close", "has_prev_close",
    ]
    data = rng.normal(size=(n_samples, len(features)))
    df = pd.DataFrame(data, columns=features)
    df["price"] = rng.uniform(0.2, 0.8, size=n_samples)
    df["log_notional"] = rng.uniform(2.0, 10.0, size=n_samples)
    y = 0.1 * df["signed_flow_ratio"] + rng.normal(scale=0.05, size=n_samples)
    return df, y.to_numpy()


def test_blended_regressor_fit_and_predict() -> None:
    X_df, y = _synthetic_flow_df(60)
    blend = BlendedRegressor(n_trees_bart=5, xgb_n_estimators=10, random_state=42)
    blend.fit(X_df.to_numpy(), y)
    preds = blend.predict(X_df.to_numpy()[:10])

    assert len(preds) == 10
    assert np.all(np.isfinite(preds))


def test_classification_meta_labeler_fit_and_predict_proba() -> None:
    X_df, y = _synthetic_flow_df(80)
    meta = ClassificationMetaLabeler(n_estimators=10, random_state=42)
    raw_preds = 0.1 * X_df["signed_flow_ratio"].to_numpy()
    entry_prices = X_df["price"].to_numpy()

    meta.fit_from_signals(X_df, raw_preds, entry_prices, y)
    X_ext = X_df.copy()
    X_ext["raw_prediction"] = raw_preds
    probs = meta.predict_proba(X_ext.to_numpy())

    assert probs.shape == (80, 2)
    assert np.all((probs >= 0.0) & (probs <= 1.0))
    assert np.allclose(np.sum(probs, axis=1), 1.0)


def test_hierarchical_regime_router_end_to_end() -> None:
    X_df, y = _synthetic_flow_df(100)
    router = HierarchicalRegimeRouter(
        threshold=0.03,
        confidence_gate=0.50,
        random_state=42,
    )
    # Configure fast components for test
    router.blend.bart.n_trees = 5
    router.blend.xgb.n_estimators = 10
    router.bart.n_trees = 5
    router.meta_labeler.classifier.n_estimators = 10

    router.fit(X_df, y)
    routed_preds, probs, approved = router.predict_routed_signals(X_df)

    assert len(routed_preds) == 100
    assert len(probs) == 100
    assert len(approved) == 100
    assert np.all(np.isfinite(routed_preds))
    assert np.all((probs >= 0.0) & (probs <= 1.0))
    assert approved.dtype == bool


def test_hierarchical_moe_router_55_predict_and_gating() -> None:
    X_df, y = _synthetic_flow_df(100)
    router = HierarchicalMoERouter55(threshold=0.04, confidence_gate=0.55, random_state=42)
    router.blend.bart.n_trees = 5
    router.blend.xgb.n_estimators = 10
    router.bart.n_trees = 5
    router.meta_labeler.classifier.n_estimators = 10

    # Fit using numpy array to verify array support
    router.fit(X_df.to_numpy(), y)

    # predict() should return floats where approved is True, and 0.0 where False
    predictions = router.predict(X_df.to_numpy())
    probs = router.predict_proba(X_df.to_numpy())

    assert len(predictions) == 100
    assert probs.shape == (100, 2)
    assert np.all((probs >= 0.0) & (probs <= 1.0))

    # Gated predictions must either be 0.0 or have abs >= threshold
    for p in predictions:
        assert p == 0.0 or abs(p) >= 0.04


def test_hierarchical_router_bankroll_simulation_integration() -> None:
    from research.chronological_bankroll import simulate_chronological_bankroll

    X_df, y = _synthetic_flow_df(120)
    router = HierarchicalMoERouter55(threshold=0.03, confidence_gate=0.50, random_state=42)
    router.blend.bart.n_trees = 5
    router.blend.xgb.n_estimators = 10
    router.bart.n_trees = 5
    router.meta_labeler.classifier.n_estimators = 10

    router.fit(X_df, y)
    preds = router.predict(X_df)

    eval_df = X_df.copy()
    eval_df["prediction"] = preds
    eval_df["market_slug"] = [f"test-slug-{i}" for i in range(len(eval_df))]
    eval_df["decision_ts"] = pd.date_range("2026-03-01", periods=len(eval_df), freq="1h")
    eval_df["label_ts"] = eval_df["decision_ts"] + pd.Timedelta(hours=24)
    eval_df["future_price_change_24h"] = y

    result = simulate_chronological_bankroll(
        eval_df,
        initial_bankroll=1000.0,
        stake_per_trade=50.0,
        cost_per_side=0.02,
    )

    assert result["initial_bankroll"] == 1000.0
    assert "ending_cash" in result
    assert "win_rate" in result
    assert "max_drawdown" in result
