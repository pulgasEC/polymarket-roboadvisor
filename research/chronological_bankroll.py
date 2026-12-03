"""Chronological bankroll and position ledger simulator for Polymarket algorithm validation.

Tracks concurrent bets, open cash commitments, and realized trade P&L in strict
chronological order:
  Starting balance = c
  Bet 1 = y  (available cash = c - y)
  Bet 2 = z  (available cash = c - y - z while Bet 1 is open)
  Return on Bet 1 (realized data) = x  (proceeds = y + x)
  Running balance = c - z + x
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class BankrollEvent:
    timestamp: str
    event_type: str  # 'ENTRY', 'EXIT'
    bet_id: int
    slug: str
    side: str
    entry_price: float
    stake: float
    exit_price: float | None
    pnl: float | None
    net_return: float | None
    available_cash: float
    open_commitments: float
    total_equity: float


def simulate_chronological_bankroll(
    signals: pd.DataFrame,
    *,
    initial_bankroll: float = 1000.0,
    stake_per_trade: float = 50.0,
    cost_per_side: float = 0.02,
    min_entry_price: float = 0.15,
    max_entry_price: float = 0.85,
    target_column: str = "future_price_change_24h",
) -> dict[str, Any]:
    """Execute chronological trade simulation with explicit concurrent balance tracking."""
    if signals.empty:
        return {
            "initial_bankroll": initial_bankroll,
            "ending_cash": initial_bankroll,
            "ending_equity": initial_bankroll,
            "total_net_pnl": 0.0,
            "trade_count": 0,
            "win_rate": 0.0,
            "monthly": [],
            "events": [],
            "ledger_sample": [],
        }

    df = signals.copy()
    df["decision_ts"] = pd.to_datetime(df["decision_ts"], utc=True)
    df["label_ts"] = pd.to_datetime(df["label_ts"], utc=True)

    events: list[tuple[pd.Timestamp, int, str, Any]] = []
    for idx, r in enumerate(df.itertuples(index=False)):
        pred = getattr(r, "prediction", None)
        if pred is None or not np.isfinite(pred):
            continue
        events.append((pd.Timestamp(r.decision_ts), idx, "ENTRY", r))
        events.append((pd.Timestamp(r.label_ts), idx, "EXIT", r))

    # Sort chronologically. At the exact same timestamp, process EXIT before ENTRY to free cash
    events.sort(key=lambda x: (x[0], 0 if x[2] == "EXIT" else 1))

    cash = float(initial_bankroll)
    open_positions: dict[str, dict[str, Any]] = {}
    ledger_events: list[dict[str, Any]] = []
    completed_trades: list[dict[str, Any]] = []
    bet_counter = 0

    equity_curve: list[tuple[pd.Timestamp, float]] = [(pd.Timestamp(df["decision_ts"].min()), cash)]

    for ts, _row_idx, ev_type, r in events:
        slug = str(r.market_slug)
        if ev_type == "EXIT":
            if slug in open_positions:
                pos = open_positions.pop(slug)
                target_val = float(getattr(r, target_column, 0.0))
                exit_yes = pos["entry_yes"] + target_val
                side_exit = exit_yes if pos["side"] == "YES" else 1.0 - exit_yes
                proceeds = pos["shares"] * max(0.0, side_exit - cost_per_side)
                cash += proceeds
                pnl = proceeds - pos["debit"]
                net_ret = pnl / pos["debit"] if pos["debit"] > 0 else 0.0

                current_commitments = sum(p["debit"] for p in open_positions.values())
                current_equity = cash + current_commitments
                equity_curve.append((ts, current_equity))

                event_dict = {
                    "timestamp": ts.isoformat(),
                    "event_type": "EXIT",
                    "bet_id": pos["bet_id"],
                    "slug": slug,
                    "side": pos["side"],
                    "entry_price": pos["entry_price"],
                    "stake": pos["debit"],
                    "exit_price": side_exit,
                    "proceeds": proceeds,
                    "pnl": pnl,
                    "net_return": net_ret,
                    "available_cash": cash,
                    "open_commitments": current_commitments,
                    "total_equity": current_equity,
                }
                ledger_events.append(event_dict)
                completed_trades.append({**pos, **event_dict})

        elif ev_type == "ENTRY":
            if slug in open_positions:
                continue
            pred = float(getattr(r, "prediction", 0.0))
            side = "YES" if pred > 0 else "NO"
            side_entry = float(r.price) if side == "YES" else 1.0 - float(r.price)
            unit_debit = side_entry + cost_per_side

            # Enforce liquid price constraints
            if not (min_entry_price <= side_entry <= max_entry_price) or unit_debit >= 1.0 or unit_debit <= 0:
                continue

            # Must have available cash to enter
            if cash < stake_per_trade:
                continue

            shares = stake_per_trade / unit_debit
            debit = stake_per_trade
            cash -= debit
            bet_counter += 1

            pos_data = {
                "bet_id": bet_counter,
                "slug": slug,
                "entry_ts": ts,
                "label_ts": pd.Timestamp(r.label_ts),
                "side": side,
                "entry_price": side_entry,
                "entry_yes": float(r.price),
                "shares": shares,
                "debit": debit,
                "prediction": pred,
            }
            open_positions[slug] = pos_data

            current_commitments = sum(p["debit"] for p in open_positions.values())
            current_equity = cash + current_commitments
            equity_curve.append((ts, current_equity))

            ledger_events.append({
                "timestamp": ts.isoformat(),
                "event_type": "ENTRY",
                "bet_id": bet_counter,
                "slug": slug,
                "side": side,
                "entry_price": side_entry,
                "stake": debit,
                "exit_price": None,
                "proceeds": None,
                "pnl": None,
                "net_return": None,
                "available_cash": cash,
                "open_commitments": current_commitments,
                "total_equity": current_equity,
            })

    # Monthly breakdown
    monthly_stats: list[dict[str, Any]] = []
    if completed_trades:
        df_trades = pd.DataFrame(completed_trades)
        df_trades["month"] = pd.to_datetime(df_trades["timestamp"]).dt.strftime("%Y-%m")
        for mo, group in df_trades.groupby("month"):
            pnl_sum = float(group["pnl"].sum())
            trade_cnt = len(group)
            wins = int((group["pnl"] > 0).sum())
            losses = int((group["pnl"] < 0).sum())
            win_rate = wins / trade_cnt if trade_cnt > 0 else 0.0
            avg_win = float(group.loc[group["pnl"] > 0, "pnl"].mean()) if wins > 0 else 0.0
            avg_loss = float(group.loc[group["pnl"] < 0, "pnl"].mean()) if losses > 0 else 0.0
            profit_factor = (abs(group.loc[group["pnl"] > 0, "pnl"].sum()) / abs(group.loc[group["pnl"] < 0, "pnl"].sum())) if losses > 0 else float("inf")
            monthly_stats.append({
                "month": mo,
                "trades": trade_cnt,
                "wins": wins,
                "losses": losses,
                "win_rate": win_rate,
                "net_pnl": pnl_sum,
                "return_on_initial_bankroll": pnl_sum / initial_bankroll,
                "profit_factor": profit_factor,
                "avg_win": avg_win,
                "avg_loss": avg_loss,
            })

    total_pnl = cash - initial_bankroll
    win_cnt = sum(t["pnl"] > 0 for t in completed_trades)
    tot_trades = len(completed_trades)

    # Max drawdown
    peak = initial_bankroll
    max_dd = 0.0
    for _, eq in equity_curve:
        if eq > peak:
            peak = eq
        if peak > 0:
            dd = (peak - eq) / peak
            if dd > max_dd:
                max_dd = dd

    return {
        "initial_bankroll": initial_bankroll,
        "ending_cash": cash,
        "ending_equity": cash + sum(p["debit"] for p in open_positions.values()),
        "total_net_pnl": total_pnl,
        "trade_count": tot_trades,
        "win_rate": win_cnt / tot_trades if tot_trades > 0 else 0.0,
        "max_drawdown": max_dd,
        "monthly": monthly_stats,
        "ledger_sample": ledger_events[:20],  # First 20 chronological actions
    }


def format_chronological_ledger_text(
    events: list[dict[str, Any]],
    initial_bankroll: float = 1000.0,
    max_items: int = 15,
) -> str:
    """Format step-by-step transaction string as requested by the user."""
    lines = [f"Starting balance = ${initial_bankroll:,.2f}", ""]
    for ev in events[:max_items]:
        ts = ev["timestamp"][:16].replace("T", " ")
        if ev["event_type"] == "ENTRY":
            lines.append(
                f"[{ts}] Bet {ev['bet_id']} = ${ev['stake']:.2f} on {ev['side']} (entry px: {ev['entry_price']:.3f})\n"
                f"  -> Available cash = ${ev['available_cash']:,.2f} | Open bets = ${ev['open_commitments']:,.2f} | Total marked equity = ${ev['total_equity']:,.2f}"
            )
        else:
            pnl_sign = "+" if ev["pnl"] >= 0 else "-"
            lines.append(
                f"[{ts}] Return on Bet {ev['bet_id']} ({ev['side']}, exit px: {ev['exit_price']:.3f}) = {pnl_sign}${abs(ev['pnl']):.2f} (proceeds: ${ev['proceeds']:.2f}, net: {ev['net_return']:+.1%})\n"
                f"  -> Running balance = ${ev['available_cash']:,.2f} | Open bets = ${ev['open_commitments']:,.2f} | Total marked equity = ${ev['total_equity']:,.2f}"
            )
    return "\n".join(lines)
