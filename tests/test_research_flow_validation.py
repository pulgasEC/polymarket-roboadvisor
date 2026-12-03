from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

import research.validate_flow_models as flow
from research.validate_flow_models import (
    FEATURES,
    TARGET,
    FlowModelSpec,
    _all_decisions_for_version,
    _fit_predict,
    _read_audit,
    _simulate_flow_portfolio,
    _stress_rows,
    _training_rows,
    run_flow_validation,
)


def _row(condition: str, decision: str, label: str | None, *, target: float | None = 0.02, status: str = "labeled", price: float = 0.5) -> dict[str, object]:
    values: dict[str, object] = {
        "market_slug": condition,
        "event_family": condition,
        "decision_ts": decision,
        "label_ts": label,
        "feature_available_ts": (pd.Timestamp(decision) - pd.Timedelta(minutes=1)).isoformat(),
        "label_status": status,
        "source_version": "v1",
        "price": price,
        "p_close_prev": 0.48,
        "change_1d": 0.03,
        "range_1d": 0.07,
        "signed_flow_ratio": 0.2,
        "log_notional": 5.0,
        "log_trade_count": 2.0,
        "log_maker_count": 1.5,
        "log_taker_count": 1.4,
        "change_prev_close": -0.01,
        "has_prev_close": 1.0,
        TARGET: np.nan if target is None else target,
    }
    return values


def test_flow_models_use_only_frozen_features_not_future_target() -> None:
    train = pd.DataFrame([
        _row(f"train-{i}", f"2025-01-{i + 1:02}T00:00:00Z", f"2025-01-{i + 2:02}T00:00:00Z", target=(-0.04 + i * 0.01))
        for i in range(6)
    ])
    predict = pd.DataFrame([_row("future", "2025-02-01T00:00:00Z", "2025-02-02T00:00:00Z")])
    changed = predict.copy()
    changed.loc[:, TARGET] = -0.9

    before = _fit_predict(FlowModelSpec("ridge"), train, predict)
    after = _fit_predict(FlowModelSpec("ridge"), train, changed)

    assert FEATURES == [
        "price", "p_close_prev", "change_1d", "range_1d", "signed_flow_ratio",
        "log_notional", "log_trade_count", "log_maker_count", "log_taker_count",
        "change_prev_close", "has_prev_close",
    ]
    assert np.allclose(before, after)
    assert np.isfinite(_fit_predict(FlowModelSpec("huber"), train, predict)).all()


def test_training_rows_purge_embargo_groups_and_unlabeled_rows() -> None:
    boundary = pd.Timestamp("2025-10-01T00:00:00Z")
    frame = pd.DataFrame([
        _row("eligible", "2025-09-01T00:00:00Z", "2025-09-20T00:00:00Z"),
        _row("embargo", "2025-09-01T00:00:00Z", "2025-09-24T00:00:00Z"),
        _row("heldout", "2025-09-01T00:00:00Z", "2025-09-20T00:00:00Z"),
        _row("missing", "2025-09-01T00:00:00Z", None, target=None, status="missing_nextday_trade"),
    ])

    kept = _training_rows(frame, boundary, {"heldout"})

    assert kept["market_slug"].tolist() == ["eligible"]


def test_missing_outcomes_are_written_off_for_the_signaled_yes_or_no_side() -> None:
    rows = pd.DataFrame([
        _row("yes-loss", "2026-03-01T12:00:00Z", None, target=None, status="missing_nextday_trade", price=0.7),
        _row("no-loss", "2026-03-01T13:00:00Z", None, target=None, status="missing_nextday_trade", price=0.7),
    ])

    stressed = _stress_rows(rows, np.array([0.1, -0.1]))

    assert stressed[TARGET].tolist() == pytest.approx([-0.7, 0.3])
    assert stressed.loc[0, "label_ts"] == pd.Timestamp("2026-03-02T23:59:59Z")
    assert stressed.loc[1, "label_ts"] > stressed.loc[1, "decision_ts"]


def test_v2_rows_require_pinned_and_verified_source_audit() -> None:
    audit = {
        "coverage_complete": True,
        "source_revision": "v1-snapshot",
        "manifest_sha256": "0" * 64,
        "input_files": [{"path": "daily.parquet", "sha256": "a" * 64}],
        "v2_revision": "v2-snapshot",
        "v2_audit": {
            "schema_verified": True,
            "price_scale_verified": True,
            "notional_fee_units_verified": True,
            "condition_day_uniqueness_verified": True,
        },
    }

    checked, digest = _read_audit(audit, {"v1", "v2"})

    assert checked["v2_revision"] == "v2-snapshot"
    assert len(digest) == 64
    audit["v2_audit"]["price_scale_verified"] = False
    with pytest.raises(ValueError, match="verified schema"):
        _read_audit(audit, {"v2"})


def test_partial_source_audit_fails_closed_before_model_selection() -> None:
    with pytest.raises(ValueError, match="complete calendar coverage"):
        _read_audit({"coverage_complete": False}, {"v1"})


def test_cutover_examples_do_not_mix_exchange_versions() -> None:
    frame = pd.DataFrame([
        _row("v1-good", "2026-04-26T12:00:00Z", "2026-04-27T12:00:00Z"),
        {**_row("v1-transition", "2026-04-27T12:00:00Z", "2026-04-28T12:00:00Z"), "source_version": "v1"},
        {**_row("v2-feature-on-cutover", "2026-04-29T12:00:00Z", "2026-04-30T12:00:00Z"), "source_version": "v2"},
        {**_row("v2-good", "2026-04-30T12:00:00Z", "2026-05-01T12:00:00Z"), "source_version": "v2"},
    ])
    times = frame.copy()
    times["decision_ts"] = pd.to_datetime(times["decision_ts"], utc=True)
    times["label_ts"] = pd.to_datetime(times["label_ts"], utc=True)

    kept = _all_decisions_for_version(times)

    assert set(kept["market_slug"]) == {"v1-good", "v2-good"}


def test_total_open_commitment_stays_below_half_equity_across_intraday_entries() -> None:
    rows = []
    start = pd.Timestamp("2026-03-01T08:00:00Z")
    for index in range(20):
        decision = start + pd.Timedelta(minutes=5 * index)
        label = decision + pd.Timedelta(hours=24)
        rows.append(_row(f"market-{index}", decision.isoformat(), label.isoformat(), target=0.1))
    frame = pd.DataFrame(rows)

    result = _simulate_flow_portfolio(frame, np.full(len(frame), 0.2), 0.03, 0.01)

    trades = result["trades"]
    assert result["ending_cash"] >= 0
    assert len(trades) <= 10
    points = sorted({t["entry_ts"] for t in trades} | {t["exit_ts"] for t in trades})
    max_open_debit = max(
        sum(t["debit"] for t in trades if t["entry_ts"] <= at < t["exit_ts"])
        for at in points
    )
    assert max_open_debit <= 500.0 + 1e-8


def test_selection_is_frozen_to_disk_before_oot_prediction(tmp_path, monkeypatch) -> None:
    rows = []
    for i, decision in enumerate(pd.date_range("2025-01-01", periods=6, freq="20D", tz="UTC")):
        rows.append(_row(f"dev-{i}", decision.isoformat(), (decision + pd.Timedelta(hours=24)).isoformat(), target=0.1))
    for i, decision in enumerate(pd.to_datetime([
        "2025-10-03T12:00:00Z", "2025-11-03T12:00:00Z", "2025-12-03T12:00:00Z",
        "2026-01-03T12:00:00Z", "2026-02-20T12:00:00Z", "2026-03-03T12:00:00Z",
    ])):
        rows.append(_row(f"test-{i}", decision.isoformat(), (decision + pd.Timedelta(hours=24)).isoformat(), target=0.1))
    output = tmp_path / "flow-results"

    def predictable(spec, train, predict):
        if (pd.to_datetime(predict["decision_ts"], utc=True) >= pd.Timestamp("2026-03-01T00:00:00Z")).any():
            assert (output / "frozen-selection.json").exists()
        return np.full(len(predict), 0.2)

    monkeypatch.setattr(flow, "_fit_predict", predictable)
    result = run_flow_validation(
        pd.DataFrame(rows), output,
        source_audit={
            "coverage_complete": True,
            "source_revision": "fixture-revision",
            "manifest_sha256": "b" * 64,
            "input_files": [{"path": "fixture.parquet", "sha256": "a" * 64}],
        },
    )

    assert len(result["trials"]) == 15
    assert result["frozen_selection"]["cash_selected"] is False
    assert result["oot_selected_configuration"]["0.02"]["oot_by_source_version"]["v1"]["labeled_rows"] == 1
    assert (output / "flow-model-validation.json").exists()


def test_huber_convergence_failure_is_reported_in_trial_ledger(tmp_path, monkeypatch) -> None:
    rows = []
    for i, decision in enumerate(pd.date_range("2025-01-01", periods=6, freq="20D", tz="UTC")):
        rows.append(_row(f"dev-{i}", decision.isoformat(), (decision + pd.Timedelta(hours=24)).isoformat(), target=0.1))
    for i, decision in enumerate(pd.to_datetime([
        "2025-10-03T12:00:00Z", "2025-11-03T12:00:00Z", "2025-12-03T12:00:00Z",
        "2026-01-03T12:00:00Z", "2026-02-20T12:00:00Z", "2026-03-03T12:00:00Z",
    ])):
        rows.append(_row(f"test-{i}", decision.isoformat(), (decision + pd.Timedelta(hours=24)).isoformat(), target=0.1))
    output = tmp_path / "flow-results-huber-fail"

    def fail_huber(spec, train, predict):
        if spec.name == "huber":
            raise RuntimeError("Huber regression did not converge on the frozen training cohort")
        return np.full(len(predict), 0.2)

    monkeypatch.setattr(flow, "_fit_predict", fail_huber)
    result = run_flow_validation(
        pd.DataFrame(rows), output,
        source_audit={
            "coverage_complete": True,
            "source_revision": "fixture-revision",
            "manifest_sha256": "b" * 64,
            "input_files": [{"path": "fixture.parquet", "sha256": "a" * 64}],
        },
    )

    huber_trials = [t for t in result["trials"] if t["model"] == "huber"]
    assert len(huber_trials) == 3
    assert all(t["converged"] is False for t in huber_trials)
    assert all("did not converge" in t["convergence_error"] for t in huber_trials)
    md = (output / "flow-model-validation.md").read_text(encoding="utf-8")
    assert "Unconverged" in md


def test_bayesian_model_trials_included_when_requested(tmp_path, monkeypatch) -> None:
    rows = []
    for i, decision in enumerate(pd.date_range("2025-01-01", periods=6, freq="20D", tz="UTC")):
        rows.append(_row(f"dev-{i}", decision.isoformat(), (decision + pd.Timedelta(hours=24)).isoformat(), target=0.1))
    for i, decision in enumerate(pd.to_datetime([
        "2025-10-03T12:00:00Z", "2025-11-03T12:00:00Z", "2025-12-03T12:00:00Z",
        "2026-01-03T12:00:00Z", "2026-02-20T12:00:00Z", "2026-03-03T12:00:00Z",
    ])):
        rows.append(_row(f"test-{i}", decision.isoformat(), (decision + pd.Timedelta(hours=24)).isoformat(), target=0.1))
    output = tmp_path / "flow-results-bayesian"

    monkeypatch.setattr(flow, "_fit_predict", lambda spec, train, predict: np.full(len(predict), 0.2))
    result = run_flow_validation(
        pd.DataFrame(rows), output,
        source_audit={
            "coverage_complete": True,
            "source_revision": "fixture-revision",
            "manifest_sha256": "b" * 64,
            "input_files": [{"path": "fixture.parquet", "sha256": "a" * 64}],
        },
        include_bayesian=True,
    )

    models_in_trials = {t["model"] for t in result["trials"]}
    assert {"bnn", "bart", "bayesian_ensemble"}.issubset(models_in_trials)
    assert len(result["trials"]) == 24  # 8 models * 3 thresholds


def test_hierarchical_router_model_trials_included_when_requested(tmp_path, monkeypatch) -> None:
    rows = []
    for i, decision in enumerate(pd.date_range("2025-01-01", periods=6, freq="20D", tz="UTC")):
        rows.append(_row(f"dev-{i}", decision.isoformat(), (decision + pd.Timedelta(hours=24)).isoformat(), target=0.1))
    for i, decision in enumerate(pd.to_datetime([
        "2025-10-03T12:00:00Z", "2025-11-03T12:00:00Z", "2025-12-03T12:00:00Z",
        "2026-01-03T12:00:00Z", "2026-02-20T12:00:00Z", "2026-03-03T12:00:00Z",
    ])):
        rows.append(_row(f"test-{i}", decision.isoformat(), (decision + pd.Timedelta(hours=24)).isoformat(), target=0.1))
    output = tmp_path / "flow-results-router"

    monkeypatch.setattr(flow, "_fit_predict", lambda spec, train, predict: np.full(len(predict), 0.2))
    result = run_flow_validation(
        pd.DataFrame(rows), output,
        source_audit={
            "coverage_complete": True,
            "source_revision": "fixture-revision",
            "manifest_sha256": "b" * 64,
            "input_files": [{"path": "fixture.parquet", "sha256": "a" * 64}],
        },
        include_router=True,
    )

    models_in_trials = {t["model"] for t in result["trials"]}
    assert "hierarchical_router" in models_in_trials
    assert len(result["trials"]) == 18  # 6 models (5 core + 1 router) * 3 thresholds


