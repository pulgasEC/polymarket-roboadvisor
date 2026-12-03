"""Delayed-copy simulation helpers for the research backtest (analysis only; not used by the bot):
entry grouping, our copy price, copy P&L and the Data API trade pull."""
from typing import Dict, Iterable, List, Optional

TRADES_URL = "https://data-api.polymarket.com/v2/trades"


def entries_from_trades(trades: Iterable[dict], gap_seconds: float = 24 * 3600) -> List[dict]:
    """Group a wallet's BUY trades into entries: same token, no gap > gap_seconds. Entry time/price = first fill.
    trades: dicts with side, token, condition, price, size, ts."""
    last: Dict[str, dict] = {}
    out: List[dict] = []
    for t in sorted((t for t in trades if str(t["side"]).upper() == "BUY"), key=lambda t: t["ts"]):
        cur = last.get(t["token"])
        if cur is not None and t["ts"] - cur["last_ts"] <= gap_seconds:
            cur["last_ts"] = t["ts"]
            cur["usd"] += t["price"] * t["size"]
            continue
        cur = dict(token=t["token"], condition=t["condition"], ts=int(t["ts"]), p0=float(t["price"]),
                   last_ts=t["ts"], usd=t["price"] * t["size"])
        last[t["token"]] = cur
        out.append(cur)
    return out


def copy_price(observed: Optional[float], tick: float = 0.01, max_price: float = 0.99) -> Optional[float]:
    """Our fill price for a copy: observed market price + tick; None if unknown or at/above max_price."""
    if observed is None:
        return None
    q = float(observed) + tick
    return None if q >= max_price else q


def copy_pnl(resolution: float, q: float, shares: float = 5.0) -> float:
    """P&L of a fixed-share copy bought at q and held to resolution (1 = won, 0 = lost)."""
    return shares * (resolution - q)


def fetch_trades(address: str, since_ts: float, max_pages: int, get_json) -> tuple:
    """Newest-first Data API trades back to since_ts (cursor pagination); returns (trades, truncated)."""
    out, cursor = [], None
    for _ in range(max(1, int(max_pages))):
        p = get_json(f"{TRADES_URL}?user={address}&limit=500" + (f"&cursor={cursor}" if cursor else ""))
        for it in p.get("data", []) or []:
            ts = int(it["timestamp"])
            if ts < since_ts:
                return out, False
            out.append(dict(tx=it.get("transaction_hash"), side=it["side"], token=it["token_id"], condition=it["condition_id"],
                            size=float(it["size"]), price=float(it["price"]), ts=ts, title=it.get("title"), slug=it.get("slug"),
                            event_slug=it.get("event_slug"), outcome=it.get("outcome")))
        pag = p.get("pagination") or {}
        cursor = pag.get("next_cursor")
        if not pag.get("has_more") or not cursor:
            return out, False
    return out, True
