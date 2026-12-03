"""Run the frozen, price-only retrospective model validation plan.

This is research code only. It never submits orders and cannot establish that
sampled prices were executable.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import platform
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import sklearn
import xgboost
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from xgboost import XGBRegressor

FEATURES = ["price", "change_1h", "change_6h", "change_24h", "variability_24h", "observations_24h"]
TARGET = "future_price_change_24h"
DEV_END = pd.Timestamp("2025-10-01T00:00:00Z")
OOT_START = pd.Timestamp("2026-03-01T00:00:00Z")
EMBARGO = pd.Timedelta(days=7)
THRESHOLDS = (0.03, 0.06, 0.10)
COSTS = (0.01, 0.02, 0.04)
BOOTSTRAPS = 10_000
LIMITATIONS = [
    "This is a retrospective price-only screen, not an execution-validated strategy or proof of a 30-50% monthly return.",
    "Sampled prices do not establish executable quotes, depth, queue position, minimum size, fees, or transport latency.",
    "The legacy source lacks point-in-time metadata and receive timestamps; final end timestamps are retrospective censoring.",
    "Slug-derived event families are only a grouping proxy; bootstrap confidence intervals may not capture dependence.",
    "The historical OOT interval overlaps previous work and is not a never-seen holdout; prospective validation remains necessary.",
]


@dataclass(frozen=True)
class ModelSpec:
    name: str
    depth: int | None = None


MODEL_SPECS = (
    ModelSpec("momentum"),
    ModelSpec("reversion"),
    ModelSpec("ridge"),
    ModelSpec("xgboost_depth_2", 2),
    ModelSpec("xgboost_depth_3", 3),
)


def _times(frame: pd.DataFrame) -> pd.DataFrame:
    result = frame.copy()
    result["decision_ts"] = pd.to_datetime(result["decision_ts"], utc=True)
    result["label_ts"] = pd.to_datetime(result["label_ts"], utc=True)
    return result


def training_rows(frame: pd.DataFrame, boundary: pd.Timestamp, heldout_families: set[str]) -> pd.DataFrame:
    """Apply the seven-day label embargo and family holdout before fitting."""
    rows = _times(frame)
    boundary = pd.Timestamp(boundary).tz_convert("UTC") if pd.Timestamp(boundary).tzinfo else pd.Timestamp(boundary, tz="UTC")
    return rows.loc[(rows["label_ts"] < boundary - EMBARGO) & ~rows["event_family"].astype(str).isin(heldout_families)].copy()


def _fit_predict(spec: ModelSpec, train: pd.DataFrame, predict: pd.DataFrame) -> np.ndarray:
    if predict.empty:
        return np.array([], dtype=float)
    if spec.name == "momentum":
        return predict["change_24h"].to_numpy(dtype=float)
    if spec.name == "reversion":
        return -predict["change_24h"].to_numpy(dtype=float)
    if train.empty:
        return np.full(len(predict), np.nan)
    if spec.name == "ridge":
        model = make_pipeline(StandardScaler(), Ridge(alpha=10.0))
    else:
        model = XGBRegressor(
            n_estimators=150,
            max_depth=int(spec.depth or 2),
            learning_rate=0.03,
            min_child_weight=50,
            reg_lambda=10,
            objective="reg:squarederror",
            n_jobs=1,
            random_state=0,
            verbosity=0,
        )
    model.fit(train[FEATURES].astype(float), train[TARGET].astype(float))
    return np.asarray(model.predict(predict[FEATURES].astype(float)), dtype=float)


def _equity_and_events(rows: pd.DataFrame) -> tuple[list[tuple[pd.Timestamp, str, float]], dict[str, list[tuple[pd.Timestamp, float]]]]:
    prices: dict[str, list[tuple[pd.Timestamp, float]]] = {}
    labels = []
    for r in rows.itertuples(index=False):
        slug = str(r.market_slug)
        decision = pd.Timestamp(r.decision_ts)
        label = pd.Timestamp(r.label_ts)
        entry = float(r.price)
        exit_yes = entry + float(getattr(r, TARGET))
        prices.setdefault(slug, []).append((decision, entry))
        prices[slug].append((label, exit_yes))
        labels.append((label, slug, exit_yes))
    for observations in prices.values():
        observations.sort(key=lambda p: p[0])
    return labels, prices


def _month_ends(start: pd.Timestamp, stop: pd.Timestamp) -> list[pd.Timestamp]:
    start_month = start.tz_convert("UTC").tz_localize(None).to_period("M")
    stop_month = stop.tz_convert("UTC").tz_localize(None).to_period("M")
    periods = pd.period_range(start_month, stop_month, freq="M")
    return [p.end_time.tz_localize("UTC") for p in periods if p.end_time.tz_localize("UTC") <= stop]


def simulate_portfolio(
    rows: pd.DataFrame, predictions: np.ndarray, threshold: float, cost: float, *,
    excluded: set[str] | None = None, max_total_committed_fraction: float | None = None,
) -> dict[str, Any]:
    """Simulate long YES/NO daily batches with bounded cash and family risk."""
    if max_total_committed_fraction is not None and not 0 < max_total_committed_fraction <= 1:
        raise ValueError("Total commitment fraction must be in (0, 1]")
    all_rows = _times(rows).reset_index(drop=True).copy()
    all_rows["prediction"] = np.asarray(predictions, dtype=float)
    signals = all_rows.loc[all_rows["prediction"].abs() >= threshold].copy()
    signals.sort_values(["decision_ts", "market_slug"], inplace=True)
    _, price_history = _equity_and_events(all_rows)
    cash = 1000.0
    positions: dict[str, dict[str, Any]] = {}
    trades: list[dict[str, Any]] = []
    monthly: list[dict[str, Any]] = []
    coverage_end = all_rows["label_ts"].max() if not all_rows.empty else pd.NaT
    month_ends = _month_ends(all_rows["decision_ts"].min(), coverage_end) if not all_rows.empty else []
    previous_equity = 1000.0
    equity_path: list[tuple[pd.Timestamp, float]] = []

    def equity(at: pd.Timestamp) -> float:
        total = cash
        for pos in positions.values():
            eligible = [(ts, px) for ts, px in price_history.get(pos["slug"], []) if pos["entry_ts"] <= ts <= at]
            mark = eligible[-1][1] if eligible else pos["entry_yes"]
            side_mark = mark if pos["side"] == "YES" else 1.0 - mark
            total += pos["shares"] * max(0.0, side_mark - cost)
        return total

    def close(at: pd.Timestamp) -> None:
        nonlocal cash
        for slug, pos in list(positions.items()):
            if pos["label_ts"] != at:
                continue
            positions.pop(slug)
            yes_price = pos["exit_yes"]
            side_exit = yes_price if pos["side"] == "YES" else 1.0 - yes_price
            proceeds = pos["shares"] * max(0.0, side_exit - cost)
            cash += proceeds
            pnl = proceeds - pos["debit"]
            trades.append({**pos, "exit_ts": at, "exit_price": side_exit, "pnl": pnl, "net_return": pnl / pos["debit"] if pos["debit"] else 0.0})

    decisions_by_time = {at: group for at, group in signals.groupby("decision_ts", sort=True)}
    all_times = set(decisions_by_time) | set(signals["label_ts"]) | set(month_ends)
    month_end_set = set(month_ends)
    for at in sorted(all_times):
        close(at)
        batch = decisions_by_time.get(at)
        if batch is not None and not batch.empty:
            eq = max(0.0, equity(at))
            batch_budget = min(cash, eq * 0.50)
            used_batch = 0.0
            batch = batch.assign(_confidence=batch["prediction"].abs()).sort_values(["_confidence", "market_slug"], ascending=[False, True])
            for r in batch.itertuples(index=False):
                slug = str(r.market_slug)
                family = str(r.event_family)
                trade_key = f"{slug}@{at.isoformat()}"
                if slug in positions or (excluded and trade_key in excluded):
                    continue
                side = "YES" if r.prediction > 0 else "NO"
                side_entry = float(r.price) if side == "YES" else 1.0 - float(r.price)
                if not 0 < side_entry < 1:
                    continue
                market_cap = eq * 0.05
                family_open = sum(p["debit"] for p in positions.values() if p["family"] == family)
                family_cap = max(0.0, eq * 0.10 - family_open)
                total_cap = math.inf if max_total_committed_fraction is None else max(
                    0.0, eq * max_total_committed_fraction - sum(p["debit"] for p in positions.values())
                )
                budget = min(market_cap, family_cap, batch_budget - used_batch, cash, total_cap)
                unit_debit = side_entry + cost
                if budget <= 0 or unit_debit <= 0 or unit_debit >= 1:
                    continue
                shares = budget / unit_debit
                debit = shares * unit_debit
                if debit > cash:
                    shares = cash / unit_debit
                    debit = shares * unit_debit
                pos = {"slug": slug, "trade_key": trade_key, "family": family, "side": side, "entry_ts": at, "label_ts": pd.Timestamp(r.label_ts), "entry_yes": float(r.price), "exit_yes": float(r.price) + float(getattr(r, TARGET)), "entry_price": side_entry, "shares": shares, "debit": debit, "cost_per_side": cost, "prediction": float(r.prediction), "threshold": threshold}
                cash -= debit
                positions[slug] = pos
                used_batch += debit
        current_equity = equity(at)
        equity_path.append((at, current_equity))
        if at in month_end_set:
            monthly.append({"month": at.strftime("%Y-%m"), "equity": current_equity, "return": current_equity / previous_equity - 1.0 if previous_equity else 0.0, "trade_count": sum(1 for t in trades if t["exit_ts"].strftime("%Y-%m") == at.strftime("%Y-%m"))})
            previous_equity = current_equity
    returns = [m["return"] for m in monthly]
    peak = 1000.0
    max_drawdown = 0.0
    for _, value in equity_path:
        peak = max(peak, value)
        if peak:
            max_drawdown = max(max_drawdown, (peak - value) / peak)
    geometric = math.prod(max(0.0, 1.0 + r) for r in returns) ** (1 / len(returns)) - 1 if returns and all(r > -1 for r in returns) else -1.0 if returns else 0.0
    return {
        "initial_cash": 1000.0,
        "ending_cash": cash,
        "ending_equity": equity(coverage_end) if all_times else 1000.0,
        "monthly": monthly,
        "median_monthly_return": float(np.median(returns)) if returns else 0.0,
        "geometric_monthly_return": geometric,
        "worst_month": min(returns) if returns else 0.0,
        "positive_month_fraction": sum(r > 0 for r in returns) / len(returns) if returns else 0.0,
        "max_drawdown": max_drawdown,
        "trade_count": len(trades),
        "realized_monthly_pnl": _realized_monthly(trades),
        "monthly_marking": "Month-end holdings marked to latest row price observed by the boundary, less one exit-side cost; without a later observation the entry price is carried. Exit proceeds are released only at label_ts.",
        "equity_path": [{"timestamp": at.isoformat(), "equity": value} for at, value in equity_path],
        "partial_period": None if coverage_end in month_ends else {"month": coverage_end.strftime("%Y-%m"), "as_of": coverage_end.isoformat(), "equity": equity(coverage_end), "return_since_last_full_month_end": equity(coverage_end) / previous_equity - 1.0 if previous_equity else 0.0, "label": "partial; excluded from full-month statistics"},
        "trades": trades,
    }


def _realized_monthly(trades: list[dict[str, Any]]) -> dict[str, float]:
    out: dict[str, float] = {}
    for trade in trades:
        month = trade["exit_ts"].strftime("%Y-%m")
        out[month] = out.get(month, 0.0) + float(trade["pnl"])
    return out


def _bootstrap(monthly: list[dict[str, Any]], families: dict[str, list[float]], trials: int, seed: int = 20261005) -> dict[str, Any]:
    rng = np.random.default_rng(seed)
    values = np.asarray([m["return"] for m in monthly], dtype=float)
    if len(values):
        samples = []
        blocks = math.ceil(len(values) / 2)
        for _ in range(BOOTSTRAPS):
            starts = rng.integers(0, len(values), size=blocks)
            indices = np.concatenate([np.array([(i + offset) % len(values) for offset in (0, 1)]) for i in starts])[:len(values)]
            sample = values[indices]
            samples.append(float(np.median(sample)))
        alpha = 0.05 / max(1, trials)
        monthly_ci = [float(np.quantile(samples, alpha / 2)), float(np.quantile(samples, 1 - alpha / 2))] if len(values) >= 4 else None
    else:
        monthly_ci = None
    family_names = list(families)
    if family_names:
        family_means = np.asarray([np.mean(families[name]) for name in family_names], dtype=float)
        boot = [float(np.mean(rng.choice(family_means, size=len(family_means), replace=True))) for _ in range(BOOTSTRAPS)]
        alpha = 0.05 / max(1, trials)
        family_ci = [float(np.quantile(boot, alpha / 2)), float(np.quantile(boot, 1 - alpha / 2))] if len(family_names) >= 5 else None
    else:
        family_ci = None
    return {"replicates": BOOTSTRAPS, "monthly_sample_size": len(values), "monthly_block_months": 2, "monthly_median_return_bonferroni_ci": monthly_ci, "monthly_interval_note": None if monthly_ci is not None else "Suppressed: fewer than four complete OOT months.", "family_cluster_mean_trade_return_bonferroni_ci": family_ci, "family_interval_note": None if family_ci is not None else "Suppressed: fewer than five independent family clusters.", "family_count": len(family_names), "finite_trial_count": trials}


def _family_bootstrap_input(trades: list[dict[str, Any]]) -> dict[str, list[float]]:
    grouped: dict[str, list[float]] = {}
    for t in trades:
        grouped.setdefault(str(t["family"]), []).append(float(t["net_return"]))
    return grouped


def _top_winner_ids(trades: list[dict[str, Any]]) -> set[str]:
    winners = sorted((t for t in trades if t["pnl"] > 0), key=lambda t: t["pnl"], reverse=True)
    remove_count = math.ceil(len(winners) * 0.01)
    return {t["trade_key"] for t in winners[:remove_count]}


def _metric_block(sim: dict[str, Any], *, monthly_trial_count: int) -> dict[str, Any]:
    trades = sim.pop("trades")
    sim["trade_count"] = len(trades)
    sim["family_bootstrap"] = _bootstrap([], _family_bootstrap_input(trades), monthly_trial_count)
    sim["monthly_bootstrap"] = _bootstrap(sim["monthly"], {}, monthly_trial_count)
    return sim


def _jsonable(value: Any) -> Any:
    if isinstance(value, (pd.Timestamp, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, np.generic):
        return value.item()
    return value


def run_validation(frame: pd.DataFrame, output_dir: Path | None = None) -> dict[str, Any]:
    required = set(["market_slug", "event_family", "decision_ts", "label_ts", TARGET, *FEATURES])
    missing = required - set(frame.columns)
    if missing:
        raise ValueError(f"Missing required example columns: {sorted(missing)}")
    data = _times(frame).sort_values(["decision_ts", "market_slug"]).reset_index(drop=True)
    numeric = data[FEATURES + [TARGET]].to_numpy(dtype=float)
    if not np.isfinite(numeric).all():
        raise ValueError("Feature and target values must be finite")
    if ((data["price"] <= 0) | (data["price"] >= 1)).any():
        raise ValueError("Entry prices must be strictly between zero and one")
    targets = data["price"].to_numpy(dtype=float) + data[TARGET].to_numpy(dtype=float)
    if ((targets < 0) | (targets > 1)).any():
        raise ValueError("Labeled YES prices must be within [0, 1]")
    horizon = data["decision_ts"] + pd.Timedelta(hours=24)
    if ((data["label_ts"] < horizon) | (data["label_ts"] > horizon + pd.Timedelta(hours=2))).any():
        raise ValueError("Labels must be observed from +24h through +26h")

    dev = data.loc[data["decision_ts"] < DEV_END]
    val = data.loc[(data["decision_ts"] >= DEV_END) & (data["decision_ts"] < OOT_START) & (data["label_ts"] < OOT_START - EMBARGO)]
    oot = data.loc[data["decision_ts"] >= OOT_START]
    val_families = set(val["event_family"].astype(str))
    oot_families = set(oot["event_family"].astype(str))
    val_train = training_rows(dev, DEV_END, val_families | oot_families)
    trial_count = len(MODEL_SPECS) * len(THRESHOLDS)

    plan_path = Path("docs/research/validation-plan.md")
    plan_sha256 = hashlib.sha256(plan_path.read_bytes()).hexdigest() if plan_path.exists() else None
    dataset_sha256 = hashlib.sha256(pd.util.hash_pandas_object(data[sorted(required)], index=False).values.tobytes()).hexdigest()
    model_params = {
        "momentum": {"prediction": "change_24h"},
        "reversion": {"prediction": "-change_24h"},
        "ridge": {"standardize_features": True, "alpha": 10.0},
        "xgboost_depth_2": {"n_estimators": 150, "max_depth": 2, "learning_rate": 0.03, "min_child_weight": 50, "reg_lambda": 10, "objective": "reg:squarederror", "random_state": 0},
        "xgboost_depth_3": {"n_estimators": 150, "max_depth": 3, "learning_rate": 0.03, "min_child_weight": 50, "reg_lambda": 10, "objective": "reg:squarederror", "random_state": 0},
    }

    trial_rows: list[dict[str, Any]] = []
    for spec in MODEL_SPECS:
        vp = _fit_predict(spec, val_train, val)
        for threshold in THRESHOLDS:
            val_sim = simulate_portfolio(val, vp, threshold, 0.02)
            trial_rows.append({"model": spec.name, "depth": spec.depth, "parameters": model_params[spec.name], "threshold": threshold, "selection_cost_per_side": 0.02, "validation": _metric_block(val_sim, monthly_trial_count=trial_count)})

    best_strategy = max(trial_rows, key=lambda t: (t["validation"]["ending_equity"], t["validation"]["trade_count"]))
    cash_wins = best_strategy["validation"]["ending_equity"] <= 1000.0
    chosen = {"model": "cash", "depth": None, "threshold": None} if cash_wins else best_strategy
    frozen = {"model": chosen["model"], "depth": chosen["depth"], "parameters": None if cash_wins else model_params[chosen["model"]], "threshold": chosen["threshold"], "features": FEATURES, "target": TARGET, "development_end": DEV_END.isoformat(), "validation_end": OOT_START.isoformat(), "oot_start": OOT_START.isoformat(), "validation_label_cutoff": (OOT_START - EMBARGO).isoformat(), "selection_cost_per_side": 0.02, "trial_count": trial_count, "dataset_sha256": dataset_sha256, "plan_sha256": plan_sha256}
    frozen_hash = hashlib.sha256(json.dumps(frozen, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "frozen-selection.json").write_text(json.dumps({"selection": frozen, "sha256": frozen_hash}, indent=2) + "\n", encoding="utf-8")

    test_train_base = data.loc[data["decision_ts"] < OOT_START]
    test_train = training_rows(test_train_base, OOT_START, oot_families)
    selected_predictions = np.full(len(oot), np.nan)
    comparator_predictions: dict[str, np.ndarray] = {}
    if not cash_wins:
        selected_predictions = _fit_predict(ModelSpec(chosen["model"], chosen["depth"]), test_train, oot)
    for name in ("momentum", "reversion"):
        comparator_predictions[name] = _fit_predict(ModelSpec(name), test_train, oot)
    selected_results: dict[str, Any] = {}
    for cost in COSTS:
        primary = simulate_portfolio(oot, selected_predictions, float(chosen["threshold"] or 1.1), cost)
        winner_ids = _top_winner_ids(primary["trades"])
        diagnostic = simulate_portfolio(oot, selected_predictions, float(chosen["threshold"] or 1.1), cost, excluded=winner_ids)
        selected_results[f"{cost:.2f}"] = {
            "primary": _metric_block(primary, monthly_trial_count=trial_count),
            "remove_largest_1pct_winners_replay": _metric_block(diagnostic, monthly_trial_count=trial_count),
            "removed_winner_count": len(winner_ids),
            "removed_winner_ids": sorted(winner_ids),
        }
    heuristic_comparators: dict[str, Any] = {}
    for name, predictions in comparator_predictions.items():
        heuristic_comparators[name] = {f"{cost:.2f}": _metric_block(simulate_portfolio(oot, predictions, 0.06, cost), monthly_trial_count=trial_count) for cost in COSTS}

    result = {
        "plan": "docs/research/validation-plan.md",
        "features": FEATURES,
        "target": TARGET,
        "dates": {"development_before": DEV_END.isoformat(), "validation_from": DEV_END.isoformat(), "validation_until_exclusive": OOT_START.isoformat(), "validation_label_cutoff": (OOT_START - EMBARGO).isoformat(), "oot_from": OOT_START.isoformat()},
        "row_counts": {"all": len(data), "development": len(dev), "validation": len(val), "oot": len(oot), "validation_training_after_embargo_and_family_purge": len(val_train), "oot_training_after_embargo_and_family_purge": len(test_train)},
        "family_counts": {"validation": len(val_families), "oot": len(oot_families), "validation_families_removed_from_training": len(val_families & set(dev["event_family"].astype(str))), "oot_families_removed_from_training": len(oot_families & set(test_train_base["event_family"].astype(str)))},
        "configuration_trials": [asdict(spec) for spec in MODEL_SPECS],
        "model_parameters": model_params,
        "software_versions": {"python": platform.python_version(), "pandas": pd.__version__, "numpy": np.__version__, "scikit_learn": sklearn.__version__, "xgboost": xgboost.__version__},
        "plan_sha256": plan_sha256,
        "dataset_sha256": dataset_sha256,
        "thresholds": list(THRESHOLDS),
        "cost_scenarios_per_share_per_side": list(COSTS),
        "selection_rule": "Highest validation ending equity at $0.02/share/side; ties prefer more trades. If every tested strategy ends at or below $1,000, cash wins. No OOT selection or refit.",
        "trials": trial_rows,
        "frozen_selection": frozen,
        "frozen_selection_sha256": frozen_hash,
        "oot_selected_configuration": selected_results,
        "oot_fixed_heuristic_comparators_threshold_0_06": heuristic_comparators,
        "no_trade_cash_comparator": {"starting_cash": 1000.0, "ending_cash": 1000.0, "monthly_return": 0.0},
        "limitations": LIMITATIONS + ["The separately downloaded Pancake synthetic tape is not used as a feature or execution record in this price-only experiment; it cannot validate wallet-copying behavior."],
    }
    result = _jsonable(result)
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "model-validation.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        (output_dir / "model-validation.md").write_text(render_markdown(result), encoding="utf-8")
    return result


def render_markdown(result: dict[str, Any]) -> str:
    lines = ["# Price-only model validation", "", "This is a retrospective screen, not evidence of executable fills or a validated return target.", "", f"Frozen selection SHA-256: `{result['frozen_selection_sha256']}`", "", "## Trial ledger", "", "| Model | Depth | Threshold | Validation ending equity | Trades | Median monthly return |", "|---|---:|---:|---:|---:|---:|"]
    for trial in result["trials"]:
        val = trial["validation"]
        lines.append(f"| {trial['model']} | {trial['depth'] if trial['depth'] is not None else '—'} | {trial['threshold']:.2f} | ${val['ending_equity']:.2f} | {val['trade_count']} | {val['median_monthly_return']:.2%} |")
    lines.extend(["", "## Frozen out-of-time configuration", "", f"`{json.dumps(result['frozen_selection'], sort_keys=True)}`", "", "| Cost / side | OOT ending equity | Geometric monthly return | Worst month | Positive months | Max drawdown | Trades | Outlier replay ending equity |", "|---:|---:|---:|---:|---:|---:|---:|---:|"])
    for cost, item in result["oot_selected_configuration"].items():
        p = item["primary"]
        q = item["remove_largest_1pct_winners_replay"]
        lines.append(f"| ${float(cost):.2f} | ${p['ending_equity']:.2f} | {p['geometric_monthly_return']:.2%} | {p['worst_month']:.2%} | {p['positive_month_fraction']:.1%} | {p['max_drawdown']:.2%} | {p['trade_count']} | ${q['ending_equity']:.2f} |")
    lines.extend(["", "## Scope and limitations", ""])
    lines.extend(f"- {item}" for item in result["limitations"])
    lines.extend(["", "Monthly portfolio marking uses only rows' observed decision/label prices available by each month-end; open holdings without a later observation retain their entry price. Realized P&L is also reported separately by exit month.", ""])
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--examples", type=Path, default=Path("work/research-data/legacy-examples.parquet"))
    parser.add_argument("--output-dir", type=Path, default=Path("work/research-results/legacy-price-v1"))
    args = parser.parse_args()
    run_validation(pd.read_parquet(args.examples), args.output_dir)


if __name__ == "__main__":
    main()
