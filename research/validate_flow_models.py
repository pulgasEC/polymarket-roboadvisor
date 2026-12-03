"""Validate daily on-chain flow models against a frozen chronological plan.

Research-only. Uses first-trade price proxies and never places orders.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import warnings
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import sklearn
import xgboost
from sklearn.exceptions import ConvergenceWarning
from sklearn.linear_model import HuberRegressor, Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from xgboost import XGBRegressor

from research.validate_models import (
    COSTS,
    DEV_END,
    EMBARGO,
    OOT_START,
    THRESHOLDS,
    _jsonable,
    _metric_block,
    _top_winner_ids,
    simulate_portfolio,
    training_rows,
)

FEATURES = [
    "price", "p_close_prev", "change_1d", "range_1d", "signed_flow_ratio",
    "log_notional", "log_trade_count", "log_maker_count", "log_taker_count",
    "change_prev_close", "has_prev_close",
]
TARGET = "future_price_change_24h"
STATUS = "label_status"
FLOW_MODEL_NAMES = ("flow_heuristic", "ridge", "huber", "xgboost_depth_2", "xgboost_depth_3")
SELECTION_TRIALS = len(FLOW_MODEL_NAMES) * len(THRESHOLDS)
PLAN_PATH = Path("docs/research/flow-validation-plan.md")
TRANSITION_DAY = pd.Timestamp("2026-04-28T00:00:00Z")


@dataclass(frozen=True)
class FlowModelSpec:
    name: str
    depth: int | None = None


CORE_MODEL_SPECS = (
    FlowModelSpec("flow_heuristic"),
    FlowModelSpec("ridge"),
    FlowModelSpec("huber"),
    FlowModelSpec("xgboost_depth_2", 2),
    FlowModelSpec("xgboost_depth_3", 3),
)

BAYESIAN_MODEL_SPECS = (
    FlowModelSpec("bnn"),
    FlowModelSpec("bart"),
    FlowModelSpec("bayesian_ensemble"),
)

ROUTER_MODEL_SPECS = (
    FlowModelSpec("hierarchical_router"),
)

MODEL_SPECS = CORE_MODEL_SPECS


def _simulate_flow_portfolio(
    rows: pd.DataFrame,
    predictions: np.ndarray,
    threshold: float,
    cost: float,
    *,
    excluded: set[str] | None = None,
) -> dict[str, Any]:
    """Use the shared ledger with half-equity total commitment, across times."""
    return simulate_portfolio(
        rows,
        predictions,
        threshold,
        cost,
        excluded=excluded,
        max_total_committed_fraction=0.50,
    )

FLOW_MODEL_PARAMS: dict[str, dict[str, Any]] = {
    "flow_heuristic": {"prediction": "0.10 * signed_flow_ratio"},
    "ridge": {"standardize_features": True, "alpha": 10.0},
    "huber": {"standardize_features": True, "epsilon": 1.35, "alpha": 1.0, "max_iter": 500},
    "xgboost_depth_2": {"n_estimators": 150, "max_depth": 2, "learning_rate": 0.03, "min_child_weight": 50, "reg_lambda": 10, "objective": "reg:squarederror", "random_state": 0, "n_jobs": 1},
    "xgboost_depth_3": {"n_estimators": 150, "max_depth": 3, "learning_rate": 0.03, "min_child_weight": 50, "reg_lambda": 10, "objective": "reg:squarederror", "random_state": 0, "n_jobs": 1},
    "bnn": {"hidden_dims": [32, 16], "dropout_rate": 0.1, "mc_samples": 30, "epochs": 25},
    "bart": {"n_trees": 30, "max_depth": 2, "learning_rate": 0.05, "n_mcmc_samples": 20},
    "bayesian_ensemble": {"components": ["bart", "bnn", "bayesian_ridge"], "weighting": "inverse_variance"},
    "hierarchical_router": {
        "threshold": 0.06,
        "confidence_gate": 0.55,
        "blend_components": ["bart", "xgboost_depth_2", "ridge"],
        "regime_feature": "log_notional",
        "meta_labeler": "gradient_boosting",
    },
}

LIMITATIONS = [
    "Daily on-chain aggregates and first-trade prices are retrospective proxies, not historical quotes or executable fills.",
    "The 00:05 UTC feature-availability assumption is not confirmed by source publication/ingestion timestamps.",
    "Missing next-day trade outcomes create future-activity survivorship selection; the zero-value write-off replay is a severe sensitivity bound, not a correction or observed liquidation.",
    "Condition ID is a strict group-purge key but cannot join related event/Neg Risk conditions.",
    "V1/V2 migration changes contracts, amounts, collateral and fee semantics. Combined-source results are allowed only with a verified, complete, pinned source audit and the migration day excluded.",
    "The simulated cost schedule does not reconstruct actual fees, spread, depth, queue position, minimum order size, or latency.",
    "This retrospective screen cannot establish copy-trading profitability, live execution performance, or a 30–50% monthly return target.",
]


def _utc(frame: pd.DataFrame) -> pd.DataFrame:
    result = frame.copy()
    result["decision_ts"] = pd.to_datetime(result["decision_ts"], utc=True)
    result["label_ts"] = pd.to_datetime(result["label_ts"], utc=True)
    if "feature_available_ts" in result:
        result["feature_available_ts"] = pd.to_datetime(result["feature_available_ts"], utc=True)
    if "source_version" not in result:
        extracted = result["market_slug"].astype(str).str.extract(r"@([a-z0-9]+)$")[0]
        result["source_version"] = extracted.fillna("v1")
    return result


def _read_audit(audit: dict[str, Any] | Path | None, versions: set[str]) -> tuple[dict[str, Any], str]:
    if audit is None:
        raise ValueError("A complete builder/source audit is required before model selection")
    if isinstance(audit, Path):
        raw = audit.read_bytes()
        value = json.loads(raw)
        digest = hashlib.sha256(raw).hexdigest()
    else:
        value = dict(audit)
        digest = hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if value.get("coverage_complete") is not True:
        raise ValueError("Source audit must attest complete calendar coverage; partial archives cannot select a model")
    files = value.get("input_files")
    if not value.get("source_revision") or not value.get("manifest_sha256"):
        raise ValueError("Source audit must pin a source revision and manifest checksum")
    if not isinstance(files, list) or not files or any(not f.get("path") or len(str(f.get("sha256", ""))) != 64 for f in files):
        raise ValueError("Source audit must contain a checksummed input file inventory")
    if "v2" in versions:
        version_audit = value.get("v2_audit", {})
        required = ("schema_verified", "price_scale_verified", "notional_fee_units_verified", "condition_day_uniqueness_verified")
        if not value.get("v2_revision") or any(version_audit.get(key) is not True for key in required):
            raise ValueError("V2 rows require a pinned revision and verified schema, price scale, units, and condition/day uniqueness")
    return value, digest


def _fit_predict(spec: FlowModelSpec, train: pd.DataFrame, predict: pd.DataFrame) -> np.ndarray:
    if predict.empty:
        return np.array([], dtype=float)
    if spec.name == "flow_heuristic":
        return 0.10 * predict["signed_flow_ratio"].to_numpy(dtype=float)
    if train.empty:
        return np.full(len(predict), np.nan)
    x_train = train[FEATURES].astype(float)
    x_predict = predict[FEATURES].astype(float)
    if spec.name == "ridge":
        model = make_pipeline(StandardScaler(), Ridge(alpha=10.0))
    elif spec.name == "huber":
        model = make_pipeline(StandardScaler(), HuberRegressor(epsilon=1.35, alpha=1.0, max_iter=500))
    elif spec.name == "bnn":
        from research.bayesian_models import BayesianNeuralNetwork
        model = BayesianNeuralNetwork(hidden_dims=(32, 16), epochs=25, mc_samples=30, random_state=0)
    elif spec.name == "bart":
        from research.bayesian_models import BARTRegressor
        model = BARTRegressor(n_trees=30, max_depth=2, n_mcmc_samples=20, random_state=0)
    elif spec.name == "bayesian_ensemble":
        from research.bayesian_models import BayesianEnsemble
        model = BayesianEnsemble(random_state=0)
    elif spec.name == "hierarchical_router":
        from research.router import HierarchicalMoERouter55
        model = HierarchicalMoERouter55(threshold=0.06, confidence_gate=0.55, random_state=0)
    else:
        model = XGBRegressor(
            n_estimators=150, max_depth=int(spec.depth or 2), learning_rate=0.03,
            min_child_weight=50, reg_lambda=10, objective="reg:squarederror",
            n_jobs=1, random_state=0, verbosity=0,
        )
    if spec.name == "huber":
        with warnings.catch_warnings(record=True) as captured:
            warnings.simplefilter("always", ConvergenceWarning)
            model.fit(x_train, train[TARGET].astype(float))
        if any(issubclass(item.category, ConvergenceWarning) for item in captured):
            raise RuntimeError("Huber regression did not converge on the frozen training cohort")
    elif spec.name in {"bnn", "bart", "bayesian_ensemble", "hierarchical_router"}:
        model.fit(x_train.to_numpy(), train[TARGET].to_numpy(dtype=float))
    else:
        model.fit(x_train, train[TARGET].astype(float))
    return np.asarray(model.predict(x_predict.to_numpy() if spec.name in {"bnn", "bart", "bayesian_ensemble", "hierarchical_router"} else x_predict), dtype=float)


def _training_rows(data: pd.DataFrame, boundary: pd.Timestamp, heldout: set[str]) -> pd.DataFrame:
    labeled = data.loc[data[STATUS].eq("labeled")].copy()
    return training_rows(labeled, boundary, heldout)


def _all_decisions_for_version(data: pd.DataFrame) -> pd.DataFrame:
    """Exclude entries/labels on the V1/V2 cutover boundary and mixed dates."""
    eligible = data.copy()
    date = eligible["decision_ts"].dt.normalize()
    label_date = eligible["label_ts"].dt.normalize()
    version = eligible["source_version"].astype(str).str.lower()
    # Entry on Apr 29 uses Apr 28's full-day features; begin V2 signals Apr 30.
    cutover = date.eq(TRANSITION_DAY) | label_date.eq(TRANSITION_DAY)
    v1_after = version.eq("v1") & (date >= TRANSITION_DAY - pd.Timedelta(days=1))
    v2_before = version.eq("v2") & (date < TRANSITION_DAY + pd.Timedelta(days=2))
    return eligible.loc[~(cutover | v1_after | v2_before)].copy()


def _stress_rows(rows: pd.DataFrame, predictions: np.ndarray) -> pd.DataFrame:
    """Replace missing outcomes by zero value for the selected YES/NO side."""
    result = _utc(rows).reset_index(drop=True).copy()
    result["label_ts"] = pd.to_datetime(result["label_ts"], utc=True).astype("datetime64[ns, UTC]")
    pred = np.asarray(predictions, dtype=float)
    if len(pred) != len(result):
        raise ValueError("Prediction count must match decision rows")
    missing = result[STATUS].ne("labeled")
    for index in np.flatnonzero(missing.to_numpy()):
        price = float(result.iloc[index]["price"])
        # YES loss: YES exit 0. NO loss: YES exit 1.
        result.at[index, TARGET] = -price if pred[index] >= 0 else 1.0 - price
        day_after = result.at[index, "decision_ts"].normalize() + pd.Timedelta(days=2)
        result.at[index, "label_ts"] = day_after - pd.Timedelta(seconds=1)
    result["label_ts"] = pd.to_datetime(result["label_ts"], utc=True)
    return result


def _predictions_by_index(data: pd.DataFrame, rows: pd.DataFrame, values: np.ndarray) -> np.ndarray:
    lookup = pd.Series(values, index=data.index)
    return lookup.reindex(rows.index).to_numpy(dtype=float)


def _annual_source_counts(data: pd.DataFrame) -> dict[str, int]:
    return {str(k): int(v) for k, v in data["source_version"].value_counts().sort_index().items()}


def _brief_metrics(sim: dict[str, Any]) -> dict[str, Any]:
    return {
        key: sim[key]
        for key in (
            "ending_cash", "ending_equity", "median_monthly_return", "geometric_monthly_return",
            "worst_month", "positive_month_fraction", "max_drawdown", "trade_count",
            "monthly", "realized_monthly_pnl", "partial_period",
        )
    }


def run_flow_validation(
    frame: pd.DataFrame,
    output_dir: Path | None = None,
    *,
    source_audit: dict[str, Any] | Path | None = None,
    include_bayesian: bool = False,
    include_router: bool = False,
) -> dict[str, Any]:
    required = {"market_slug", "event_family", "decision_ts", "feature_available_ts", "label_ts", STATUS, TARGET, *FEATURES}
    missing = required - set(frame.columns)
    if missing:
        raise ValueError(f"Missing flow-example columns: {sorted(missing)}")
    data = _utc(frame).sort_values(["decision_ts", "market_slug"], na_position="last").reset_index(drop=True)
    if data["decision_ts"].isna().any():
        raise ValueError("Every eligible decision row needs a timestamp")
    if data["feature_available_ts"].isna().any() or (data["feature_available_ts"] > data["decision_ts"]).any():
        raise ValueError("Feature rows cannot be used before their declared availability timestamp")
    versions = set(data["source_version"].astype(str).str.lower())
    if not versions <= {"v1", "v2"}:
        raise ValueError(f"Unknown source versions: {sorted(versions - {'v1', 'v2'})}")
    audit, audit_sha = _read_audit(source_audit, versions)

    numeric_features = data[FEATURES].to_numpy(dtype=float)
    if not np.isfinite(numeric_features).all():
        raise ValueError("Every eligible row must have finite frozen features")
    if ((data["price"] <= 0) | (data["price"] >= 1)).any():
        raise ValueError("Entry reference prices must be strictly between zero and one")
    labeled = data[STATUS].eq("labeled")
    if data.loc[~labeled, "label_ts"].notna().any():
        raise ValueError("Unlabeled decision rows must not have an observed label timestamp")
    labels = data.loc[labeled, ["label_ts", TARGET]]
    if labels.isna().any().any() or not np.isfinite(labels[TARGET].to_numpy(dtype=float)).all():
        raise ValueError("Labeled rows require finite targets and timestamps")
    yes_exits = data.loc[labeled, "price"].to_numpy(dtype=float) + data.loc[labeled, TARGET].to_numpy(dtype=float)
    if ((yes_exits < 0) | (yes_exits > 1)).any():
        raise ValueError("Labeled YES reference prices must remain within [0,1]")
    if (data.loc[labeled, "label_ts"] <= data.loc[labeled, "decision_ts"]).any():
        raise ValueError("Observed labels must follow entry timestamps")
    if (data.loc[labeled, "label_ts"].dt.normalize() != data.loc[labeled, "decision_ts"].dt.normalize() + pd.Timedelta(days=1)).any():
        raise ValueError("Observed label prices must come from the immediately following UTC date")

    data = _all_decisions_for_version(data)
    labeled = data[STATUS].eq("labeled")
    dev = data.loc[(data["decision_ts"] < DEV_END) & labeled].copy()
    # Keep every validation decision strictly before the embargo boundary so
    # neither observed exits nor synthetic missing-exit write-offs reach OOT.
    val_all = data.loc[(data["decision_ts"] >= DEV_END) & (data["decision_ts"] < OOT_START - EMBARGO)].copy()
    val = val_all.loc[val_all[STATUS].eq("labeled") & (val_all["label_ts"] < OOT_START - EMBARGO)].copy()
    oot_all = data.loc[data["decision_ts"] >= OOT_START].copy()
    oot = oot_all.loc[oot_all[STATUS].eq("labeled")].copy()
    val_groups = set(val_all["event_family"].astype(str))
    oot_groups = set(oot_all["event_family"].astype(str))
    val_train = _training_rows(dev, DEV_END, val_groups | oot_groups)
    extra_specs: list[FlowModelSpec] = []
    if include_bayesian:
        extra_specs.extend(BAYESIAN_MODEL_SPECS)
    if include_router:
        extra_specs.extend(ROUTER_MODEL_SPECS)
    model_specs = (*CORE_MODEL_SPECS, *extra_specs) if extra_specs else CORE_MODEL_SPECS
    trial_count = len(model_specs) * len(THRESHOLDS)

    plan_sha = hashlib.sha256(PLAN_PATH.read_bytes()).hexdigest() if PLAN_PATH.exists() else None
    hashed_cols = sorted(required | {"source_version"})
    dataset_sha = hashlib.sha256(pd.util.hash_pandas_object(data[hashed_cols], index=False).values.tobytes()).hexdigest()
    trial_rows: list[dict[str, Any]] = []
    predictions_for_val: dict[str, np.ndarray] = {}
    for spec in model_specs:
        converged = True
        convergence_error = None
        try:
            pred_all = _fit_predict(spec, val_train, val_all)
        except RuntimeError as exc:
            if "Huber regression did not converge" in str(exc):
                converged = False
                convergence_error = str(exc)
                pred_all = np.zeros(len(val_all), dtype=float)
            else:
                raise
        if converged and not np.isfinite(pred_all).all():
            raise ValueError(f"{spec.name} generated non-finite validation predictions")
        if converged:
            predictions_for_val[spec.name] = pred_all
            pred_map = _predictions_by_index(val_all, val, pred_all)
        for threshold in THRESHOLDS:
            if converged:
                primary = _simulate_flow_portfolio(val, pred_map, threshold, 0.02)
                stress = _simulate_flow_portfolio(_stress_rows(val_all, pred_all), pred_all, threshold, 0.02)
                primary_block = _metric_block(primary, monthly_trial_count=trial_count)
                stress_block = _metric_block(stress, monthly_trial_count=trial_count)
            else:
                primary_block = {"ending_equity": 0.0, "trade_count": 0, "geometric_monthly_return": 0.0}
                stress_block = {"ending_equity": 0.0, "trade_count": 0, "geometric_monthly_return": 0.0}
            trial_rows.append({
                "model": spec.name, "depth": spec.depth, "parameters": FLOW_MODEL_PARAMS[spec.name],
                "threshold": threshold, "selection_cost_per_side": 0.02,
                "converged": converged, "convergence_error": convergence_error,
                "validation_complete_case": primary_block,
                "validation_missing_outcome_writeoff_stress": stress_block,
                "missing_nextday_rows": int(val_all[STATUS].ne("labeled").sum()),
            })

    viable_trials = [row for row in trial_rows if row.get("converged", True) and row["validation_missing_outcome_writeoff_stress"]["ending_equity"] > 1000.0]
    if viable_trials:
        best = max(viable_trials, key=lambda row: (row["validation_complete_case"]["ending_equity"], row["validation_complete_case"]["trade_count"]))
        stress_pass = True
        cash_wins = best["validation_complete_case"]["ending_equity"] <= 1000.0
    else:
        best = max(trial_rows, key=lambda row: (row["validation_complete_case"]["ending_equity"], row["validation_complete_case"]["trade_count"]))
        stress_pass = False
        cash_wins = True
    chosen = {"model": "cash", "depth": None, "threshold": None} if cash_wins else best
    frozen = {
        "model": chosen["model"], "depth": chosen["depth"],
        "parameters": None if cash_wins else FLOW_MODEL_PARAMS[chosen["model"]],
        "threshold": chosen["threshold"], "features": FEATURES, "target": TARGET,
        "development_end": DEV_END.isoformat(), "validation_end": OOT_START.isoformat(),
        "validation_label_cutoff": (OOT_START - EMBARGO).isoformat(), "oot_start": OOT_START.isoformat(),
        "selection_cost_per_side": 0.02, "selection_trial_count": trial_count,
        "cash_selected": cash_wins, "validation_stress_pass": bool(stress_pass),
        "source_versions": sorted(versions), "source_audit_sha256": audit_sha,
        "dataset_sha256": dataset_sha, "plan_sha256": plan_sha,
    }
    frozen_sha = hashlib.sha256(json.dumps(frozen, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "frozen-selection.json").write_text(json.dumps({"selection": frozen, "sha256": frozen_sha}, indent=2) + "\n", encoding="utf-8")

    oot_train_base = data.loc[(data["decision_ts"] < OOT_START) & data[STATUS].eq("labeled")]
    oot_train = _training_rows(oot_train_base, OOT_START, oot_groups)
    if cash_wins:
        selected_oot_all = np.zeros(len(oot_all), dtype=float)
    else:
        selected_oot_all = _fit_predict(FlowModelSpec(chosen["model"], chosen["depth"]), oot_train, oot_all)
    selected_oot = _predictions_by_index(oot_all, oot, selected_oot_all)
    selected_results: dict[str, Any] = {}
    for cost in COSTS:
        primary = _simulate_flow_portfolio(oot, selected_oot, float(chosen["threshold"] or 1.1), cost)
        winner_ids = _top_winner_ids(primary["trades"])
        diagnostic = _simulate_flow_portfolio(oot, selected_oot, float(chosen["threshold"] or 1.1), cost, excluded=winner_ids)
        stress = _simulate_flow_portfolio(_stress_rows(oot_all, selected_oot_all), selected_oot_all, float(chosen["threshold"] or 1.1), cost)
        by_version: dict[str, Any] = {}
        for version in sorted(versions):
            version_mask = oot_all["source_version"].astype(str).str.lower().eq(version)
            version_all = oot_all.loc[version_mask]
            version_predictions = selected_oot_all[version_mask.to_numpy()]
            version_labeled_mask = version_all[STATUS].eq("labeled")
            version_labeled = version_all.loc[version_labeled_mask]
            version_labeled_predictions = version_predictions[version_labeled_mask.to_numpy()]
            version_complete = _simulate_flow_portfolio(
                version_labeled, version_labeled_predictions, float(chosen["threshold"] or 1.1), cost,
            )
            version_stress = _simulate_flow_portfolio(
                _stress_rows(version_all, version_predictions), version_predictions,
                float(chosen["threshold"] or 1.1), cost,
            )
            by_version[version] = {
                "decision_rows": len(version_all),
                "labeled_rows": len(version_labeled),
                "missing_nextday_rows": int((~version_labeled_mask).sum()),
                "complete_case": _brief_metrics(version_complete),
                "missing_outcome_writeoff_stress": _brief_metrics(version_stress),
            }
        selected_results[f"{cost:.2f}"] = {
            "complete_case": _metric_block(primary, monthly_trial_count=trial_count),
            "remove_largest_1pct_winners_replay": _metric_block(diagnostic, monthly_trial_count=trial_count),
            "missing_outcome_writeoff_stress": _metric_block(stress, monthly_trial_count=trial_count),
            "oot_by_source_version": by_version,
            "removed_winner_count": len(winner_ids), "removed_winner_ids": sorted(winner_ids),
        }

    comparators: dict[str, Any] = {}
    for name, func in (("momentum", lambda x: x["change_1d"].to_numpy(dtype=float)), ("reversion", lambda x: -x["change_1d"].to_numpy(dtype=float))):
        pred_all = func(oot_all)
        pred_labeled = _predictions_by_index(oot_all, oot, pred_all)
        comparators[name] = {
            f"{cost:.2f}": {
                "complete_case": _metric_block(_simulate_flow_portfolio(oot, pred_labeled, 0.06, cost), monthly_trial_count=trial_count),
                "missing_outcome_writeoff_stress": _metric_block(_simulate_flow_portfolio(_stress_rows(oot_all, pred_all), pred_all, 0.06, cost), monthly_trial_count=trial_count),
            }
            for cost in COSTS
        }

    result = {
        "plan": str(PLAN_PATH), "plan_sha256": plan_sha, "source_audit_sha256": audit_sha,
        "source_revision": audit.get("source_revision"), "features": FEATURES, "target": TARGET,
        "dates": {
            "development_before": DEV_END.isoformat(), "validation_from": DEV_END.isoformat(),
            "validation_until_exclusive": OOT_START.isoformat(), "validation_label_cutoff": (OOT_START - EMBARGO).isoformat(),
            "oot_from": OOT_START.isoformat(), "oot_through_observed": data["decision_ts"].max().isoformat(),
        },
        "row_counts": {
            "all_after_version_cutover_filter": len(data), "labeled": int(data[STATUS].eq("labeled").sum()),
            "missing_nextday": int(data[STATUS].ne("labeled").sum()), "development_labeled": len(dev),
            "validation_decisions": len(val_all), "validation_labeled_before_label_cutoff": len(val),
            "oot_decisions": len(oot_all), "oot_labeled": len(oot),
            "validation_training_after_embargo_and_group_purge": len(val_train),
            "oot_training_after_embargo_and_group_purge": len(oot_train),
        },
        "source_version_row_counts": _annual_source_counts(data),
        "family_counts": {"validation": len(val_groups), "oot": len(oot_groups)},
        "model_parameters": FLOW_MODEL_PARAMS, "configuration_trials": [asdict(spec) for spec in MODEL_SPECS],
        "software_versions": {"python": platform.python_version(), "pandas": pd.__version__, "numpy": np.__version__, "scikit_learn": sklearn.__version__, "xgboost": xgboost.__version__},
        "dataset_sha256": dataset_sha, "thresholds": list(THRESHOLDS), "finite_selection_trial_count": trial_count,
        "cost_scenarios_per_share_per_side": list(COSTS),
        "selection_rule": "Best complete-case validation ending equity at $0.02/share/side (ties prefer more trades), but freeze cash unless the best trial also exceeds $1,000 in the missing-outcome write-off stress. No OOT selection.",
        "trials": trial_rows, "frozen_selection": frozen, "frozen_selection_sha256": frozen_sha,
        "oot_selected_configuration": selected_results, "oot_fixed_price_heuristics_threshold_0_06": comparators,
        "no_trade_cash_comparator": {"starting_cash": 1000.0, "ending_cash": 1000.0, "monthly_return": 0.0},
        "limitations": LIMITATIONS + list(audit.get("limitations", [])),
    }
    result = _jsonable(result)
    if output_dir is not None:
        (output_dir / "flow-model-validation.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        (output_dir / "flow-model-validation.md").write_text(render_markdown(result), encoding="utf-8")
    return result


def render_markdown(result: dict[str, Any]) -> str:
    lines = [
        "# Flow model validation", "", "Retrospective on-chain trade and first-price-proxy screen; not evidence of executable fills or validated returns.",
        "", f"Frozen selection SHA-256: `{result['frozen_selection_sha256']}`", "",
        "## Validation trial ledger", "", "| Model | Depth | Threshold | Complete-case equity | Missing-outcome stress equity | Trades |", "|---|---:|---:|---:|---:|---:|",
    ]
    for trial in result["trials"]:
        if trial.get("converged") is False:
            lines.append(
                f"| {trial['model']} | {trial['depth'] if trial['depth'] is not None else '—'} | {trial['threshold']:.2f} | "
                f"Unconverged | Unconverged | 0 |"
            )
        else:
            lines.append(
                f"| {trial['model']} | {trial['depth'] if trial['depth'] is not None else '—'} | {trial['threshold']:.2f} | "
                f"${trial['validation_complete_case']['ending_equity']:.2f} | ${trial['validation_missing_outcome_writeoff_stress']['ending_equity']:.2f} | "
                f"{trial['validation_complete_case']['trade_count']} |"
            )
    lines.extend(["", "## Frozen OOT selection", "", f"`{json.dumps(result['frozen_selection'], sort_keys=True)}`", "", "| Cost / side | OOT complete-case equity | OOT write-off stress equity | Outlier replay equity | Trades |", "|---:|---:|---:|---:|---:|"])
    for cost, item in result["oot_selected_configuration"].items():
        lines.append(f"| ${float(cost):.2f} | ${item['complete_case']['ending_equity']:.2f} | ${item['missing_outcome_writeoff_stress']['ending_equity']:.2f} | ${item['remove_largest_1pct_winners_replay']['ending_equity']:.2f} | {item['complete_case']['trade_count']} |")
    lines.extend(["", "## OOT results by source version", ""])
    for cost, item in result["oot_selected_configuration"].items():
        lines.append(f"Cost ${float(cost):.2f} per side:")
        for version, metrics in item["oot_by_source_version"].items():
            cc = metrics["complete_case"]
            st = metrics["missing_outcome_writeoff_stress"]
            geo_ret = f"{cc['geometric_monthly_return'] * 100:.2f}%" if cc.get("geometric_monthly_return") is not None else "N/A"
            dd = f"{cc['max_drawdown'] * 100:.2f}%" if cc.get("max_drawdown") is not None else "N/A"
            lines.append(
                f"- {version}: {metrics['labeled_rows']}/{metrics['decision_rows']} labeled decisions, "
                f"{cc.get('trade_count', 0)} trades; "
                f"complete-case equity ${cc['ending_equity']:.2f} (geometric monthly return {geo_ret}, max drawdown {dd}); "
                f"missing-outcome stress equity ${st['ending_equity']:.2f}."
            )
    lines.extend(["", "## Source and outcome coverage", "", f"Source versions: `{json.dumps(result['source_version_row_counts'], sort_keys=True)}`", f"Rows with missing next-day outcomes: {result['row_counts']['missing_nextday']}", "", "## Limitations", ""])
    lines.extend(f"- {item}" for item in result["limitations"])
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--examples", type=Path, default=Path("work/research-data/flow-examples.parquet"))
    parser.add_argument("--audit", type=Path, default=Path("work/research-data/flow-examples-audit.json"))
    parser.add_argument("--output-dir", type=Path, default=Path("work/research-results/flow-v1"))
    parser.add_argument("--include-bayesian", action="store_true", help="Include BNN, BART, and Bayesian Ensemble in candidate selection")
    parser.add_argument("--include-router", action="store_true", help="Include Hierarchical Regime Router in candidate selection")
    args = parser.parse_args()
    run_flow_validation(
        pd.read_parquet(args.examples), args.output_dir,
        source_audit=args.audit, include_bayesian=args.include_bayesian,
        include_router=args.include_router,
    )


if __name__ == "__main__":
    main()
