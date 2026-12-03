"""Unit tests for the Router Serving platform (research/serving.py)."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from research.router import HierarchicalMoERouter55, ROUTER_FEATURE_NAMES
from research.serving import RouterServing, TradeAnalysis, load_router


def _create_test_router(tmp_path: Path) -> Path:
    rng = np.random.default_rng(42)
    features = [
        "price", "p_close_prev", "change_1d", "range_1d", "signed_flow_ratio",
        "log_notional", "log_trade_count", "log_maker_count", "log_taker_count",
        "change_prev_close", "has_prev_close",
    ]
    data = rng.normal(size=(80, len(features)))
    df = pd.DataFrame(data, columns=features)
    df["price"] = rng.uniform(0.2, 0.8, size=80)
    df["log_notional"] = rng.uniform(2.0, 10.0, size=80)
    y = 0.1 * df["signed_flow_ratio"] + rng.normal(scale=0.05, size=80)

    router = HierarchicalMoERouter55(threshold=0.04, confidence_gate=0.55, random_state=42)
    router.blend.bart.n_trees = 3
    router.blend.xgb.n_estimators = 5
    router.bart.n_trees = 3
    router.meta_labeler.classifier.n_estimators = 5
    router.fit(df, y.to_numpy())

    weights_file = tmp_path / "test_router.joblib"
    import joblib
    joblib.dump(router, weights_file)
    return weights_file


def test_load_router_missing_file_raises_error(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_router(tmp_path / "nonexistent.joblib")


def test_router_serving_analyze_trade(tmp_path: Path) -> None:
    weights_path = _create_test_router(tmp_path)
    server = RouterServing(weights_path=weights_path, metadata_path=None)

    # Candidate 1: High signed flow
    trade_candidate = {
        "price": 0.45,
        "log_notional": 8.0,
        "signed_flow_ratio": 0.60,
        "change_1d": 0.05,
        "range_1d": 0.08,
    }

    analysis = server.analyze_trade(trade_candidate)
    assert isinstance(analysis, TradeAnalysis)
    assert analysis.recommended_side in ("YES", "NO", "PASS")
    assert 0.0 <= analysis.confidence_win_prob <= 1.0
    assert analysis.regime in ("HIGH_LIQUIDITY_BLEND", "LOW_LIQUIDITY_BART")
    assert analysis.entry_price > 0.0
    assert analysis.expected_exit_price > 0.0
    assert isinstance(analysis.reason, str)
    assert "diagnostics" in analysis.to_dict()


def test_router_serving_analyze_batch(tmp_path: Path) -> None:
    weights_path = _create_test_router(tmp_path)
    server = RouterServing(weights_path=weights_path, metadata_path=None)

    batch_df = pd.DataFrame([
        {"price": 0.30, "log_notional": 7.0, "signed_flow_ratio": 0.40},
        {"price": 0.50, "log_notional": 3.0, "signed_flow_ratio": -0.30},
    ])

    results = server.analyze_batch(batch_df)
    assert len(results) == 2
    assert all(isinstance(r, TradeAnalysis) for r in results)


def test_router_serving_as_engine_scorer(tmp_path: Path) -> None:
    weights_path = _create_test_router(tmp_path)
    server = RouterServing(weights_path=weights_path, metadata_path=None)

    scorer = server.as_engine_scorer()
    mock_market = {
        "question": "Will candidate win?",
        "volume": 25000.0,
        "outcomes": [
            {"token_id": "tok-yes", "option": "YES", "price": 0.60},
            {"token_id": "tok-no", "option": "NO", "price": 0.40},
        ],
    }

    probs = scorer(mock_market)
    assert len(probs) == 2
    assert all(0.0 < p < 1.0 for p in probs)
    assert np.isclose(sum(probs), 1.0, atol=1e-5)


def test_router_serving_cli_status(tmp_path: Path, monkeypatch, capsys) -> None:
    weights_path = _create_test_router(tmp_path)
    meta_path = tmp_path / "metadata.json"
    meta_path.write_text(json.dumps({
        "model_name": "HierarchicalMoERouter55",
        "training_samples": 1000,
        "meta_labeler_feature_importances": {"log_notional": 0.20},
    }))

    from research.serving import main
    monkeypatch.setattr("sys.argv", ["serving", "--weights", str(weights_path), "--metadata", str(meta_path), "--status"])
    main()

    captured = capsys.readouterr()
    assert "HIERARCHICAL ROUTER SERVING PLATFORM STATUS" in captured.out
    assert "Weights file:" in captured.out
    assert "log_notional" in captured.out


def test_candidates_contract_exact_compliance(tmp_path: Path) -> None:
    weights_path = _create_test_router(tmp_path)
    server = RouterServing(weights_path=weights_path, metadata_path=None)

    candidate_input = {
        "token_id": "0x123456789abcdef",
        "question": "Will Congress pass the budget bill?",
        "option": "YES",
        "price": 0.40,
        "log_notional": 8.0,
        "signed_flow_ratio": 0.50,
    }

    analysis = server.analyze_trade(candidate_input)
    contract_record = analysis.to_candidate_record()

    # Must have EXACTLY the 5 columns specified in contracts.json["tables"]["candidates"]
    expected_keys = {"token_id", "screening_result", "question", "option", "reason"}
    assert set(contract_record.keys()) == expected_keys
    assert contract_record["token_id"] == "0x123456789abcdef"
    assert contract_record["screening_result"] in ("pass", "fail")
    assert contract_record["question"] == "Will Congress pass the budget bill?"
    assert contract_record["option"] == "YES"
    assert isinstance(contract_record["reason"], str) and len(contract_record["reason"]) > 0

    # Verify direct SQLite insertion into the candidates schema
    import store
    conn = store.connect(":memory:")
    try:
        conn.execute(
            "INSERT OR REPLACE INTO candidates VALUES (?,?,?,?,?)",
            (
                contract_record["token_id"],
                contract_record["screening_result"],
                contract_record["question"],
                contract_record["option"],
                contract_record["reason"],
            ),
        )
        row = conn.execute("SELECT * FROM candidates WHERE token_id=?", (contract_record["token_id"],)).fetchone()
        assert row["token_id"] == "0x123456789abcdef"
        assert row["screening_result"] in ("pass", "fail")
        assert row["question"] == "Will Congress pass the budget bill?"
    finally:
        conn.close()


def test_router_serving_screen_trade_engine_compatibility(tmp_path: Path) -> None:
    from decimal import Decimal
    from engine import Trade
    import store

    weights_path = _create_test_router(tmp_path)
    server = RouterServing(weights_path=weights_path, metadata_path=None)

    trade = Trade(
        token_id="tok-yes",
        question="Will inflation drop below 2%?",
        option="YES",
        ask=Decimal("0.40"),
        bid=Decimal("0.38"),
        tick=Decimal("0.01"),
        min_size=Decimal("1.0"),
        market={
            "question": "Will inflation drop below 2%?",
            "volume": Decimal("50000"),
            "outcomes": [
                {"token_id": "tok-yes", "option": "YES", "price": Decimal("0.40")},
                {"token_id": "tok-no", "option": "NO", "price": Decimal("0.60")},
            ],
        },
    )

    screened_trade = server.screen_trade(trade)

    assert screened_trade.screening_result in ("pass", "fail")
    assert screened_trade.probability is not None
    assert Decimal("0") < screened_trade.probability < Decimal("1")
    assert sum(screened_trade.probabilities) == Decimal("1")
    assert isinstance(screened_trade.reason, str)

    # Must be persistable via store.save_candidate without errors
    conn = store.connect(":memory:")
    try:
        store.save_candidate(conn, screened_trade)
        saved = conn.execute("SELECT * FROM candidates WHERE token_id='tok-yes'").fetchone()
        assert saved["screening_result"] == screened_trade.screening_result
        assert saved["reason"] == screened_trade.reason
    finally:
        conn.close()


def test_router_serving_cli_contract_only(tmp_path: Path, monkeypatch, capsys) -> None:
    weights_path = _create_test_router(tmp_path)
    from research.serving import main

    trade_json = json.dumps({
        "token_id": "tok-abc",
        "question": "Will Fed cut rates?",
        "option": "YES",
        "price": 0.35,
        "log_notional": 7.5,
    })

    monkeypatch.setattr(
        "sys.argv",
        ["serving", "--weights", str(weights_path), "--analyze", trade_json, "--contract-only"],
    )
    main()

    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert set(data.keys()) == {"token_id", "screening_result", "question", "option", "reason"}
    assert data["token_id"] == "tok-abc"
    assert data["screening_result"] in ("pass", "fail")



def _reference_scorer(server: RouterServing, market: dict) -> list[float]:
    """The pre-batch engine scorer: one analyze_trade (one router call) per outcome."""
    outcomes = market.get("outcomes", [])
    if not outcomes:
        raise ValueError("Market contains no outcomes")
    prices = [float(o.get("price", 0.5)) for o in outcomes]
    log_vol = float(np.log1p(max(0.0, float(market.get("volume", 1000.0)))))
    logits = []
    for p in prices:
        a = server.analyze_trade({"price": p, "log_notional": log_vol, "signed_flow_ratio": 0.0,
                                  "change_1d": 0.0, "range_1d": 0.05})
        edge = a.predicted_edge if a.should_bet else 0.0
        logits.append(np.log(max(0.001, min(0.999, p + edge))))
    top = max(logits)
    exps = [np.exp(v - top) for v in logits]
    tot = sum(exps)
    return [float(e / tot) for e in exps]


@pytest.mark.parametrize("gates", [None, (0.0, 0.0)])  # (threshold, confidence_gate) 0/0: every edge approved
def test_batched_market_scoring_is_identical_to_per_outcome_scoring(tmp_path: Path, gates) -> None:
    from decimal import Decimal as D
    server = RouterServing(weights_path=_create_test_router(tmp_path), metadata_path=None)
    if gates:
        server.router.threshold, server.router.confidence_gate = gates
    rng = np.random.default_rng(3)
    markets = []
    for i in range(60):
        k = int(rng.integers(2, 4))
        probs = rng.dirichlet(np.ones(k))
        markets.append({"question": f"q{i}", "volume": D(str(round(float(10 ** rng.uniform(0, 8)), 2))),
                        "outcomes": [{"token_id": f"{i}-{j}", "price": D(str(round(float(p), 3)))}
                                     for j, p in enumerate(probs)]})
    markets.insert(7, {"question": "empty", "outcomes": []})
    batched = server.score_markets(markets)
    for market, got in zip(markets, batched):
        if not market["outcomes"]:
            assert isinstance(got, ValueError)
            continue
        assert got == _reference_scorer(server, market)  # exact, not approximate
    scorer = server.as_engine_scorer()
    assert scorer.batch == server.score_markets
    assert scorer(markets[0]) == _reference_scorer(server, markets[0])
    with pytest.raises(ValueError):
        scorer(markets[7])


def test_bart_posterior_rows_match_the_pre_batch_single_row_prediction(tmp_path: Path) -> None:
    import joblib
    router = joblib.load(_create_test_router(tmp_path))
    X = np.random.default_rng(5).normal(size=(40, 11))
    for bart in (router.bart, router.blend.bart):
        post = bart.predict_posterior(X)
        for i in range(len(X)):  # the old code: validated per-tree sklearn predict on one row
            Xs = bart.scaler_.transform(X[i:i + 1])
            samples = np.asarray([np.sum([t.predict(Xs) for t in trees], axis=0) for trees in bart.trees_])
            assert post.mean[i] == np.mean(samples, axis=0)[0]
            assert post.std[i] == np.std(samples, axis=0)[0]


def test_routed_signals_batch_rows_equal_single_row_calls(tmp_path: Path) -> None:
    import joblib
    router = joblib.load(_create_test_router(tmp_path))
    rng = np.random.default_rng(9)
    df = pd.DataFrame(rng.normal(size=(50, 11)), columns=ROUTER_FEATURE_NAMES)
    df["log_notional"] = rng.uniform(2.0, 10.0, size=50)
    batch = router.predict_routed_signals(df)  # column-major to_numpy() inside, like serving
    for i in range(len(df)):
        single = router.predict_routed_signals(df.iloc[i:i + 1])
        for b, s in zip(batch, single):
            assert b[i] == s[0]
