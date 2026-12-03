"""Incremental per-wallet position history for the copy lane's consistency gate.

One SQLite file (``history_db_path``), shared by the live and shadow services. Only the
process holding the selection lease (tracker.refresh_whales) writes it, so no extra lock.

positions: one row per (wallet, condition, first entry, status) with the fields the
    settlement rule needs (same rule as tracker.position_stats: closed with P&L != 0, or
    open priced <= settled_low / >= settled_high = resolved loser/winner nobody redeemed).
wallets: per-wallet watermark (newest closed ``last_event_at`` stored) and coverage
    floors. Closed history is complete from ``closed_floor`` up; open rows from
    ``open_floor`` up. A fetch that hits the page cap (high-frequency wallets) sets the floor
    to the oldest row it got, and only 30-day windows that start at/after the floor count.

Refresh per wallet: CLOSED newest-first down to watermark - overlap (usually one page),
OPEN newest-first down to the history cutoff (open rows change price without a new event,
so they are re-read; a capped read only replaces the range it covered). A closed row
deletes the matching open row. Rows older than the history window are pruned.

Trading-style metrics for the market-maker exclusions (style_stats, maker_share):
two-sided ratio and buys per week come from the same position rows (event_id/negative_risk
are stored with each row; style_floor marks where rows carrying them start), the maker share
from on-chain OrderFilled logs aggregated per scanned block range (fill_roles, chain_scan).
"""
import sqlite3
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional

DAY = 86400
POLYGON_BLOCK_SECONDS = 2.0
WINDOW = 30 * DAY
FIELDS = ("token_id", "realized_pnl", "total_pnl", "current_price", "avg_price", "total_size",
          "last_event_at", "first_entry_at", "end_date")

SCHEMA = """
CREATE TABLE IF NOT EXISTS positions (
  wallet TEXT NOT NULL, condition_id TEXT NOT NULL, first_entry_at REAL NOT NULL, status TEXT NOT NULL,
  token_id TEXT, realized_pnl REAL, total_pnl REAL, current_price REAL, avg_price REAL,
  total_size REAL, last_event_at REAL, end_date TEXT, event_id TEXT, negative_risk INTEGER,
  PRIMARY KEY (wallet, condition_id, first_entry_at, status));
CREATE INDEX IF NOT EXISTS positions_wallet_event ON positions (wallet, status, last_event_at);
CREATE TABLE IF NOT EXISTS wallets (
  wallet TEXT PRIMARY KEY, closed_watermark REAL, closed_floor REAL, open_floor REAL,
  fetched_at REAL, truncated INTEGER DEFAULT 0, style_floor REAL);
CREATE TABLE IF NOT EXISTS fill_roles (
  wallet TEXT NOT NULL, block INTEGER NOT NULL, maker_usdc REAL, taker_usdc REAL, maker_fills INTEGER,
  taker_fills INTEGER, PRIMARY KEY (wallet, block));
CREATE TABLE IF NOT EXISTS chain_scan (wallet TEXT PRIMARY KEY, first_block INTEGER, last_block INTEGER);
"""
# Columns added after the first release: (table, column, type) applied with ALTER TABLE once.
MIGRATIONS = (("positions", "event_id", "TEXT"), ("positions", "negative_risk", "INTEGER"),
              ("wallets", "style_floor", "REAL"))


def _num(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def connect(path) -> sqlite3.Connection:
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(SCHEMA)
    for table, column, kind in MIGRATIONS:
        if column not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    conn.commit()
    return conn


def wallet_state(conn, wallet: str) -> Optional[dict]:
    row = conn.execute("SELECT closed_watermark, closed_floor, open_floor, fetched_at, truncated, style_floor "
                       "FROM wallets WHERE wallet=?", (wallet.lower(),)).fetchone()
    if not row:
        return None
    return dict(zip(("closed_watermark", "closed_floor", "open_floor", "fetched_at", "truncated", "style_floor"), row))


def store_fetch(conn, wallet: str, closed: Iterable[dict], open_rows: Iterable[dict], closed_truncated: bool,
                open_truncated: bool, fetched_at: float, cutoff: float, closed_since: Optional[float] = None) -> None:
    """Merge one fetch. closed_since = lower bound the closed read asked for (None = full history)."""
    wallet = wallet.lower()
    closed, open_rows = list(closed), list(open_rows)
    prev = wallet_state(conn, wallet) or {}
    oldest = lambda items, default: min([_num(x.get("last_event_at")) for x in items] or [default])
    if closed_truncated:
        # The read did not reach its lower bound: only the range it covered is contiguous.
        closed_floor = oldest(closed, fetched_at)
    elif closed_since is None or prev.get("closed_floor") is None:
        closed_floor = cutoff
    else:
        closed_floor = prev["closed_floor"]
    open_low = oldest(open_rows, fetched_at) if open_truncated else cutoff
    open_floor = min(open_low, prev["open_floor"]) if open_truncated and prev.get("open_floor") is not None else open_low
    rows = lambda items, status: [
        (wallet, str(x.get("condition_id") or x.get("token_id") or ""), _num(x.get("first_entry_at")), status,
         None if x.get("token_id") is None else str(x.get("token_id")), _num(x.get("realized_pnl")),
         _num(x.get("total_pnl")), _num(x.get("current_price")), _num(x.get("avg_price")), _num(x.get("total_size")),
         _num(x.get("last_event_at")), str(x.get("end_date") or ""),
         None if x.get("event_id") is None else str(x.get("event_id")),
         None if x.get("negative_risk") is None else int(bool(x.get("negative_risk"))))
        for x in items
    ]
    # Rows carrying event info reach back to where this closed read started (or to its oldest
    # row when capped); open rows are re-read in full every time.
    read_low = oldest(closed, fetched_at) if closed_truncated else (closed_since if closed_since is not None else cutoff)
    style_floor = min(read_low, prev["style_floor"]) if prev.get("style_floor") is not None else read_low
    with conn:
        conn.execute("DELETE FROM positions WHERE wallet=? AND status='OPEN' AND last_event_at>=?", (wallet, open_low))
        sql = "INSERT OR REPLACE INTO positions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        conn.executemany(sql, rows(open_rows, "OPEN"))
        closed_values = rows(closed, "CLOSED")
        conn.executemany(sql, closed_values)
        conn.executemany("DELETE FROM positions WHERE wallet=? AND condition_id=? AND first_entry_at=? AND status='OPEN'",
                         [v[:3] for v in closed_values])
        conn.execute("DELETE FROM positions WHERE wallet=? AND last_event_at<? AND end_date<?",
                     (wallet, cutoff - WINDOW, datetime.fromtimestamp(cutoff - WINDOW, timezone.utc).strftime("%Y-%m-%d")))
        watermark = max([_num(x.get("last_event_at")) for x in closed] + [_num(prev.get("closed_watermark"))])
        conn.execute("INSERT OR REPLACE INTO wallets VALUES (?,?,?,?,?,?,?)",
                     (wallet, watermark or None, closed_floor, open_floor, fetched_at,
                      int(max(closed_floor, open_floor) > cutoff), style_floor))


def refresh_wallet(address: str, prev: Optional[dict], cfg: dict, now_ts: float, positions_since, http_json) -> dict:
    """Read what changed since the wallet's watermark (no database access: safe in a worker thread)."""
    cutoff = now_ts - int(cfg["history_months"]) * WINDOW
    since = None
    # Incremental when the stored closed history already reaches back to the window (or is capped
    # anyway); a longer configured window than stored triggers one full read.
    if prev and prev.get("closed_watermark") and (prev.get("truncated") or _num(prev.get("closed_floor")) <= cutoff + DAY):
        since = max(cutoff, prev["closed_watermark"] - float(cfg["history_overlap_hours"]) * 3600)
        # Rows stored before event info was kept: re-read the style window once to backfill it.
        style_low = now_ts - float(cfg["style_window_days"]) * DAY
        if prev.get("style_floor") is None or prev["style_floor"] > style_low + DAY:
            since = max(cutoff, min(since, style_low))
    closed, ct = positions_since(address, "CLOSED", since or cutoff, int(cfg["history_max_pages"]), http_json)
    opened, ot = positions_since(address, "OPEN", cutoff, int(cfg["history_open_max_pages"]), http_json)
    return dict(closed=closed, open=opened, ct=ct, ot=ot, since=since, cutoff=cutoff)


def update_wallets(path, addresses: List[str], cfg: dict, now_ts: float, positions_since, http_json) -> Dict[str, Optional[dict]]:
    """Bring every wallet's history up to date (parallel reads, serial writes); returns monthly stats."""
    conn = connect(path)
    try:
        prevs = {a: wallet_state(conn, a) for a in addresses}

        def fetch(address):
            try:
                return address, refresh_wallet(address, prevs[address], cfg, now_ts, positions_since, http_json)
            except Exception as e:
                return address, e
        with ThreadPoolExecutor(max_workers=int(cfg["workers"])) as ex:
            results = list(ex.map(fetch, addresses))
        out = {}
        for address, got in results:
            if not isinstance(got, Exception):
                store_fetch(conn, address, got["closed"], got["open"], got["ct"], got["ot"], now_ts,
                            got["cutoff"], got["since"])
            # A failed read keeps the stored history (stats from what we have, if anything).
            out[address.lower()] = ({**monthly_stats(conn, address, cfg, now_ts), **style_stats(conn, address, cfg, now_ts)}
                                    if wallet_state(conn, address) else None)
        return out
    finally:
        conn.close()


def _end_ts(value) -> float:
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() + DAY
    except ValueError:
        return 0.0


def monthly_stats(conn, address: str, cfg: dict, now_ts: Optional[float] = None) -> dict:
    """Per-30-day-window settled returns (P&L / cost of the bets settled in the window)."""
    now_ts = now_ts or time.time()
    wallet = address.lower()
    state = wallet_state(conn, wallet) or {}
    lo, hi = float(cfg["settled_low"]), float(cfg["settled_high"])
    settled = []
    for status, pnl_r, pnl_t, price, avg, size, last, end in conn.execute(
            "SELECT status, realized_pnl, total_pnl, current_price, avg_price, total_size, last_event_at, end_date "
            "FROM positions WHERE wallet=?", (wallet,)):
        if status == "CLOSED":
            if pnl_r:
                settled.append((last, pnl_r, avg * size))
        elif price <= lo or price >= hi:
            settled.append((min(now_ts, max(last, _end_ts(end))), pnl_t, avg * size))
    floor = max(_num(state.get("closed_floor")), _num(state.get("open_floor")))
    months = []
    for i in range(int(cfg["history_months"])):
        start, stop = now_ts - (i + 1) * WINDOW, now_ts - i * WINDOW
        if start < floor - 1:  # not fully covered (page cap); a float tolerance for the cutoff itself
            continue
        bets = [(p, c) for t, p, c in settled if start <= t < stop]
        pnl, cost = sum(p for p, _ in bets), sum(c for _, c in bets)
        months.append(dict(index=i, bets=len(bets), pnl=pnl, cost=cost, ret=pnl / cost if cost else 0.0,
                           active=len(bets) >= int(cfg["active_month_min_bets"])
                           and cost >= float(cfg["active_month_min_cost"])))
    rets = [m["ret"] for m in months if m["active"]]
    return {
        "months_covered": len(months),
        "active_months": len(rets),
        "active_last_month": bool(months and months[0]["index"] == 0 and months[0]["active"]),
        "mean_monthly": statistics.mean(rets) if rets else 0.0,
        "median_monthly": statistics.median(rets) if rets else 0.0,
        "positive_month_share": sum(r > 0 for r in rets) / len(rets) if rets else 0.0,
        "worst_month": min(rets) if rets else 0.0,
        "history_pnl": sum(m["pnl"] for m in months),
        "history_bets": sum(m["bets"] for m in months),
        "truncated": bool(state.get("truncated")),
        "months": [(m["index"], m["ret"] if m["active"] else None) for m in months],
    }


def style_stats(conn, address: str, cfg: dict, now_ts: Optional[float] = None) -> dict:
    """Two-sided ratio and buys per week over the last style_window_days of position entries.

    A group is a market (condition) or, for negative-risk markets, the whole event (its
    outcomes are mutually exclusive). Two-sided = the wallet entered two or more different
    tokens of the group in the window (YES and NO, or several outcomes of the event): the
    pattern of market makers and hedgers, whose single legs are not a directional bet.
    Buys per week counts position entries (first buys of a token) in the window covered.
    """
    now_ts = now_ts or time.time()
    wallet = address.lower()
    state = wallet_state(conn, wallet) or {}
    start = now_ts - float(cfg["style_window_days"]) * DAY
    # Only the range with event info and full coverage counts (page-capped wallets: what we have).
    capped = max(_num(state.get("closed_floor")), _num(state.get("open_floor"))) if state.get("truncated") else 0.0
    low = max(start, _num(state.get("style_floor")), capped)
    groups: Dict[str, set] = {}
    entries = 0
    for cond, token, event_id, neg in conn.execute(
            "SELECT condition_id, token_id, event_id, negative_risk FROM positions WHERE wallet=? AND first_entry_at>=? "
            "AND first_entry_at<?", (wallet, low, now_ts)):
        entries += 1
        key = f"e:{event_id}" if neg and event_id else f"c:{cond}"
        groups.setdefault(key, set()).add(token or cond)
    span_days = max((now_ts - low) / DAY, 1.0)
    return {
        "style_markets": len(groups),
        "two_sided_ratio": (sum(len(t) > 1 for t in groups.values()) / len(groups)) if groups else 0.0,
        "buys_per_week": entries * 7.0 / span_days,
        "style_days": round(span_days, 1),
    }


def store_fill_roles(conn, rows: Iterable[tuple], scanned: Dict[str, tuple], keep_from_block: int) -> None:
    """Merge one chain scan: rows (wallet, block, maker_usdc, taker_usdc, maker_fills, taker_fills),
    scanned {wallet: (first_block, last_block)}; rows older than keep_from_block are pruned."""
    with conn:
        conn.executemany("INSERT OR REPLACE INTO fill_roles VALUES (?,?,?,?,?,?)", list(rows))
        for wallet, (first, last) in scanned.items():
            prev = conn.execute("SELECT first_block FROM chain_scan WHERE wallet=?", (wallet,)).fetchone()
            first = max(min(first, prev[0]) if prev and prev[0] is not None else first, keep_from_block)
            conn.execute("INSERT OR REPLACE INTO chain_scan VALUES (?,?,?)", (wallet, first, last))
        conn.execute("DELETE FROM fill_roles WHERE block<?", (keep_from_block,))


def maker_share(conn, address: str, cfg: dict) -> dict:
    """USDC-weighted share of the wallet's fills where its order was resting (maker) in the scan window.

    None when fewer than maker_min_fills fills were seen (unknown never excludes)."""
    wallet = address.lower()
    m_usd, t_usd, m_n, t_n = conn.execute(
        "SELECT coalesce(sum(maker_usdc),0), coalesce(sum(taker_usdc),0), coalesce(sum(maker_fills),0), "
        "coalesce(sum(taker_fills),0) FROM fill_roles WHERE wallet=?", (wallet,)).fetchone()
    fills = int(m_n + t_n)
    known = fills >= int(cfg["maker_min_fills"]) and m_usd + t_usd > 0
    return {"maker_share": (m_usd / (m_usd + t_usd)) if known else None,
            "maker_fill_share": (m_n / fills) if known else None, "chain_fills": fills}


def update_fill_roles(path, addresses: List[str], cfg: dict, latest_block: int, scan_fn) -> Dict[str, dict]:
    """Bring every wallet's maker/taker tally up to latest_block; returns maker_share per wallet.

    Incremental: each wallet is scanned from its last scanned block (new wallets: the last
    maker_scan_days of blocks); wallets sharing a start block are scanned together.
    scan_fn(addresses, start_block, end_block) -> rows as stored in fill_roles.
    """
    conn = connect(path)
    try:
        keep_from = latest_block - int(float(cfg["maker_scan_days"]) * DAY / POLYGON_BLOCK_SECONDS)
        starts: Dict[int, List[str]] = {}
        for address in addresses:
            row = conn.execute("SELECT last_block FROM chain_scan WHERE wallet=?", (address.lower(),)).fetchone()
            start = max(keep_from, (row[0] + 1) if row and row[0] is not None else keep_from)
            if start <= latest_block:
                starts.setdefault(start, []).append(address.lower())
        for start, group in sorted(starts.items()):
            try:
                rows = scan_fn(group, start, latest_block)
            except Exception:
                continue  # keep what is stored; retried from the same block next refresh
            store_fill_roles(conn, rows, {w: (start, latest_block) for w in group}, keep_from)
        return {a.lower(): maker_share(conn, a, cfg) for a in addresses}
    finally:
        conn.close()
