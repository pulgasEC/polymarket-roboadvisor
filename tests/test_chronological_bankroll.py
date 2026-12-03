from __future__ import annotations

import pandas as pd

from research.chronological_bankroll import (
    format_chronological_ledger_text,
    simulate_chronological_bankroll,
)


def test_chronological_bankroll_concurrent_bets_and_cash_deduction() -> None:
    # 3 bets: Bet 1 and Bet 2 overlap in time; Bet 1 finishes before Bet 2
    # Starting balance = 1000
    # Bet 1 opens at 10:00 (stake $50) -> cash = 950
    # Bet 2 opens at 11:00 (stake $50) -> cash = 900 (while Bet 1 open)
    # Bet 1 closes at 12:00 with profit -> cash increases
    data = pd.DataFrame([
        {
            "market_slug": "market-1",
            "decision_ts": "2026-03-01T10:00:00Z",
            "label_ts": "2026-03-01T12:00:00Z",
            "price": 0.40,
            "prediction": 0.10,
            "future_price_change_24h": 0.20,  # YES exit 0.60
        },
        {
            "market_slug": "market-2",
            "decision_ts": "2026-03-01T11:00:00Z",
            "label_ts": "2026-03-01T13:00:00Z",
            "price": 0.50,
            "prediction": -0.10,
            "future_price_change_24h": -0.20,  # YES exit 0.30 -> NO exit 0.70
        },
    ])

    res = simulate_chronological_bankroll(
        data,
        initial_bankroll=1000.0,
        stake_per_trade=50.0,
        cost_per_side=0.02,
        min_entry_price=0.15,
        max_entry_price=0.85,
    )

    assert res["initial_bankroll"] == 1000.0
    assert res["trade_count"] == 2
    assert res["win_rate"] == 1.0  # Both trades won
    assert res["ending_cash"] > 1000.0
    assert res["total_net_pnl"] > 0.0

    ledger_str = format_chronological_ledger_text(res["ledger_sample"], initial_bankroll=1000.0)
    assert "Starting balance = $1,000.00" in ledger_str
    assert "Bet 1 = $50.00" in ledger_str
    assert "Available cash = $950.00" in ledger_str
    assert "Bet 2 = $50.00" in ledger_str
    assert "Available cash = $900.00" in ledger_str
    assert "Return on Bet 1" in ledger_str


def test_chronological_bankroll_skips_when_cash_exhausted() -> None:
    # 2 bets with $50 stake each, but initial bankroll is only $60
    # Bet 1 uses $50 -> remaining cash $10
    # Bet 2 requires $50 -> cash < 50 so skipped
    data = pd.DataFrame([
        {
            "market_slug": "market-1",
            "decision_ts": "2026-03-01T10:00:00Z",
            "label_ts": "2026-03-01T14:00:00Z",
            "price": 0.40,
            "prediction": 0.10,
            "future_price_change_24h": 0.10,
        },
        {
            "market_slug": "market-2",
            "decision_ts": "2026-03-01T11:00:00Z",
            "label_ts": "2026-03-01T15:00:00Z",
            "price": 0.40,
            "prediction": 0.10,
            "future_price_change_24h": 0.10,
        },
    ])

    res = simulate_chronological_bankroll(
        data,
        initial_bankroll=60.0,
        stake_per_trade=50.0,
    )

    assert res["trade_count"] == 1  # Bet 2 skipped due to insufficient concurrent cash
