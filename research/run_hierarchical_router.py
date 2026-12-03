"""Run and validate Hierarchical Router (MoE + Gate 0.55) on Polymarket flow tape.

Trains base experts (BART, Ridge, XGBoost) and secondary classification meta-labeler
on pre-OOT data, then executes the strict chronological concurrent bankroll simulation
across the 7-month OOT validation cohort (March 1, 2026 – October 4, 2026).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from research.chronological_bankroll import (
    format_chronological_ledger_text,
    simulate_chronological_bankroll,
)
from research.router import HierarchicalMoERouter55
from research.validate_flow_models import (
    FEATURES,
    OOT_START,
    STATUS,
    TARGET,
    _all_decisions_for_version,
    _training_rows,
    _utc,
)


def run_router_pipeline(
    parquet_path: Path = Path("work/research-data/flow-examples.parquet"),
    output_path: Path = Path("work/research-results/flow-v1/hierarchical-router-summary.json"),
    threshold: float = 0.06,
    confidence_gate: float = 0.55,
    initial_bankroll: float = 1000.0,
    stake_per_trade: float = 50.0,
    cost_per_side: float = 0.02,
) -> dict[str, Any]:
    print(f"Loading flow examples from {parquet_path}...")
    raw = pd.read_parquet(parquet_path)
    if "source_version" not in raw:
        raw["source_version"] = raw["market_slug"].astype(str).str.extract(r"@([a-z0-9]+)$")[0].fillna("v1")
    df = _all_decisions_for_version(_utc(raw))

    oot_all = df.loc[df["decision_ts"] >= OOT_START].copy()
    oot = oot_all.loc[oot_all[STATUS].eq("labeled")].copy()
    oot_groups = set(oot_all["event_family"].astype(str))
    oot_train_base = df.loc[(df["decision_ts"] < OOT_START) & df[STATUS].eq("labeled")]
    oot_train = _training_rows(oot_train_base, OOT_START, oot_groups)

    print(f"Training data: {len(oot_train)} rows across {len(oot_groups)} event groups.")
    print(f"OOT test data: {len(oot)} labeled decision rows ({len(oot_all)} total).")

    print("\nFitting Hierarchical Router (MoE + Gate 0.55)...")
    router = HierarchicalMoERouter55(
        threshold=threshold,
        confidence_gate=confidence_gate,
        cost_per_side=cost_per_side,
        random_state=0,
    )
    router.fit(oot_train[FEATURES], oot_train[TARGET].to_numpy(dtype=float))

    print("Generating OOT routed predictions and classification confidence...")
    routed_preds, probs, approved = router.predict_routed_signals(oot[FEATURES])

    oot_eval = oot.copy()
    oot_eval["prediction"] = np.where(approved, routed_preds, 0.0)
    oot_eval["confidence_prob"] = probs
    oot_eval["approved"] = approved

    approved_count = int(np.sum(approved))
    print(f"Approved trade setups: {approved_count} / {len(oot)} ({approved_count / len(oot):.2%})")

    print("\nExecuting chronological concurrent bankroll simulation ($1,000 capital, $50 flat stake)...")
    sim = simulate_chronological_bankroll(
        oot_eval.loc[oot_eval["approved"]],
        initial_bankroll=initial_bankroll,
        stake_per_trade=stake_per_trade,
        cost_per_side=cost_per_side,
        min_entry_price=0.15,
        max_entry_price=0.85,
    )

    ledger_sample_text = format_chronological_ledger_text(
        sim["ledger_sample"],
        initial_bankroll=initial_bankroll,
        max_items=15,
    )

    summary: dict[str, Any] = {
        "strategy": "Hierarchical Router (MoE + Gate 0.55)",
        "threshold": threshold,
        "confidence_gate": confidence_gate,
        "cost_per_side": cost_per_side,
        "initial_bankroll": initial_bankroll,
        "stake_per_trade": stake_per_trade,
        "total_trades": sim["trade_count"],
        "win_rate": sim["win_rate"],
        "ending_cash": sim["ending_cash"],
        "ending_equity": sim["ending_equity"],
        "total_net_pnl": sim["total_net_pnl"],
        "max_drawdown": sim["max_drawdown"],
        "monthly": sim["monthly"],
        "ledger_sample_text": ledger_sample_text,
    }

    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(summary, indent=2, default=str) + "\n", encoding="utf-8")
        print(f"\nSaved summary to {output_path}")

    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--examples", type=Path, default=Path("work/research-data/flow-examples.parquet"))
    parser.add_argument("--output", type=Path, default=Path("work/research-results/flow-v1/hierarchical-router-summary.json"))
    parser.add_argument("--threshold", type=float, default=0.06)
    parser.add_argument("--confidence-gate", type=float, default=0.55)
    parser.add_argument("--bankroll", type=float, default=1000.0)
    parser.add_argument("--stake", type=float, default=50.0)
    args = parser.parse_args()

    summary = run_router_pipeline(
        parquet_path=args.examples,
        output_path=args.output,
        threshold=args.threshold,
        confidence_gate=args.confidence_gate,
        initial_bankroll=args.bankroll,
        stake_per_trade=args.stake,
    )

    print("\n" + "=" * 70)
    print("HIERARCHICAL ROUTER (MoE + Gate 0.55) SIMULATION RESULTS")
    print("=" * 70)
    print(f"Total Completed Trades: {summary['total_trades']}")
    print(f"Win Rate:               {summary['win_rate'] * 100:.2f}%")
    print(f"Starting Bankroll:      ${summary['initial_bankroll']:,.2f}")
    print(f"Ending Cash Balance:    ${summary['ending_cash']:,.2f}")
    print(f"Net Realized P&L:       +${summary['total_net_pnl']:,.2f}")
    print(f"Max Portfolio Drawdown: {summary['max_drawdown'] * 100:.2f}%")

    print("\nMONTHLY BREAKDOWN:")
    print(f"{'Month':<10} {'Trades':<8} {'Wins':<6} {'Win Rate':<10} {'Net P&L':<14} {'Return':<10} {'Profit Factor'}")
    print("-" * 70)
    for m in summary["monthly"]:
        print(
            f"{m['month']:<10} {m['trades']:<8} {m['wins']:<6} {m['win_rate'] * 100:6.1f}%   "
            f"+${m['net_pnl']:<11,.2f} {m['return_on_initial_bankroll'] * 100:6.0f}%     "
            f"{m['profit_factor']:.2f}"
        )

    print("\nSAMPLE RUNNING BALANCE LEDGER:")
    print(summary["ledger_sample_text"])


if __name__ == "__main__":
    main()
