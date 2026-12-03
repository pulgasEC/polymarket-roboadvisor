"""Composite profitability index R (selection mode ``selection_mode: r_index``; also the walk-forward
backtest in research/wallet_indices, which calls the same function so both measure the same thing).

For one moment ``t`` and each wallet with at least ``min_bets`` SETTLED positions entered in the trailing window
(cost >= $1, P&L known), four per-bet KPIs are turned into percentile ranks 0..1 across all those wallets
(1 = best) and averaged. Settled is the rule of copytrade.history (and tracker.position_stats): a CLOSED position
closed before ``t``, or an OPEN position priced <= settled_low / >= settled_high, i.e. a resolved loser/winner
nobody sold or redeemed, counted at its payout (its total_pnl at price 0/1) once it settled before ``t``
(settle time = last event or the market end date + 1 day, as history.monthly_stats). Counting CLOSED rows only
hid every loser held to zero (they never close) and ranked wallets by their winners alone.
Unresolved OPEN positions (priced in between) are not counted: their outcome is unknown at ``t`` and their mark
in the history store is today's price, which a past ``t`` must not see.
  * P&L          total P&L of the window                          (higher is better)
  * ROI          total P&L / total cost                           (higher is better)
  * mean return  mean of (P&L / cost) per position, clipped to [-1, 10]   (higher is better)
  * top-3 share  share of the gross gains made by the 3 best bets  (lower is better: not one lucky bet)
Only positions that were closed before ``t`` are used, so the index is always computed from what was knowable then.
"""
import os
import sqlite3
import time
from typing import Dict, Optional
from urllib.parse import quote

import numpy as np
import pandas as pd

DAY = 86400.0
R_DEFAULTS = {"r_top_n": 15, "r_window_days": 90, "r_min_bets": 30}
POSITION_COLUMNS = ("wallet", "condition_id", "event_id", "first_entry_at", "last_event_at", "status",
                    "total_pnl", "avg_price", "total_size", "current_price", "end_date")
SETTLED_DEFAULTS = {"settled_low": 0.005, "settled_high": 0.995}


def known_at(positions: pd.DataFrame, t: float, settled_low: float = 0.005, settled_high: float = 0.995,
             now_ts: Optional[float] = None) -> pd.Series:
    """True for positions whose outcome was known at ``t``: CLOSED before t, or OPEN priced <= settled_low /
    >= settled_high (resolved, never sold or redeemed) that settled by t. ``now_ts`` is when the stored prices
    were read (default: now); such a row settled at min(now_ts, max(last_event_at, end_date + 1 day)), as
    history.monthly_stats, so a live run (t = now) counts every resolved row."""
    from copytrade.history import _end_ts
    now_ts = time.time() if now_ts is None else float(now_ts)
    d = positions
    price = pd.to_numeric(d["current_price"], errors="coerce") if "current_price" in d else pd.Series(np.nan, d.index)
    closed = (d.status == "CLOSED") & (d.last_event_at < t)
    resolved = (d.status != "CLOSED") & ((price <= settled_low) | (price >= settled_high))
    end = np.array([_end_ts(e) for e in d["end_date"]], dtype=float) if "end_date" in d else np.zeros(len(d))
    settle = np.minimum(now_ts, np.maximum(d.last_event_at.to_numpy(dtype=float), end))
    return closed | (resolved & (settle <= t))


def settled_positions(positions: pd.DataFrame, t: float, window_days: float = 90, settled_low: float = 0.005,
                      settled_high: float = 0.995, now_ts: Optional[float] = None) -> pd.DataFrame:
    """Positions entered in [t - window, t) whose outcome was known at ``t`` (known_at), with ``cost`` >= $1."""
    d = positions[(positions.first_entry_at >= t - window_days * DAY) & (positions.first_entry_at < t)]
    d = d[known_at(d, t, settled_low, settled_high, now_ts)].copy()
    d["cost"] = d.avg_price * d.total_size
    return d[(d.cost >= 1) & d.total_pnl.notna()]


def r_scores(positions: pd.DataFrame, t: float, window_days: float = 90, min_bets: int = 30,
             settled_low: float = 0.005, settled_high: float = 0.995, now_ts: Optional[float] = None) -> pd.DataFrame:
    """R per wallet as of ``t`` from a positions table (columns of POSITION_COLUMNS). Indexed by wallet; empty if none."""
    d = settled_positions(positions, t, window_days, settled_low, settled_high, now_ts)
    d["ret"] = (d.total_pnl / d.cost).clip(-1, 10)
    rows = []
    for wallet, g in d.groupby("wallet"):
        if len(g) < min_bets:
            continue
        gains = g.total_pnl[g.total_pnl > 0].sort_values(ascending=False)
        rows.append(dict(wallet=wallet, pnl=float(g.total_pnl.sum()), roi=float(g.total_pnl.sum() / g.cost.sum()),
                         mean_ret=float(g.ret.mean()),
                         top3=float(gains.head(3).sum() / gains.sum()) if gains.sum() > 0 else 1.0, n_bets=len(g)))
    if not rows:
        return pd.DataFrame(columns=["pnl", "roi", "mean_ret", "top3", "n_bets", "R"])
    K = pd.DataFrame(rows).set_index("wallet")
    ranks = [K[c].rank(pct=True, ascending=(c != "top3")) for c in ("pnl", "top3", "mean_ret", "roi")]
    K["R"] = pd.concat(ranks, axis=1).mean(axis=1)
    return K


def load_positions_window(history_db_path: str, t: float, window_days: float = 90) -> pd.DataFrame:
    """CLOSED and OPEN positions of every wallet in the history store entered in [t-window, t); r_scores keeps the
    settled ones (read-only; uses the (wallet, status, last_event_at) index: the last event is after the entry)."""
    path = os.path.expanduser(str(history_db_path))
    conn = sqlite3.connect(f"file:{quote(path)}?mode=ro", uri=True, timeout=60)
    try:
        wallets = [r[0] for r in conn.execute("select wallet from wallets")]
        frames = []
        for w in wallets:
            frames.append(pd.read_sql(
                f"select {', '.join(POSITION_COLUMNS)} from positions where wallet = ? "
                "and status in ('CLOSED', 'OPEN') and last_event_at >= ? and first_entry_at >= ? and first_entry_at < ?",
                conn, params=(w, t - window_days * DAY, t - window_days * DAY, t)))
    finally:
        conn.close()
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=POSITION_COLUMNS)


def compute(history_db_path: str, now_ts: float, cfg: Optional[dict] = None) -> Dict[str, dict]:
    """{wallet (lowercase): {R, pnl, roi, mean_ret, top3, n_bets}} for every wallet of the history store with
    enough settled bets in the window ending now_ts."""
    c = {**R_DEFAULTS, **SETTLED_DEFAULTS, **(cfg or {})}
    K = r_scores(load_positions_window(history_db_path, now_ts, float(c["r_window_days"])), now_ts,
                 float(c["r_window_days"]), int(c["r_min_bets"]), float(c["settled_low"]), float(c["settled_high"]),
                 now_ts=now_ts)
    return {str(w).lower(): {k: (None if pd.isna(v) else float(v)) for k, v in row.items()} for w, row in K.iterrows()}
