"""Signal tracker for copy trading: Polymarket RTDS trade stream (fastest), on-chain block poller and
Data API polling (fallbacks; all three share signal ids, so whichever sees a trade first wins)."""
import asyncio
import fcntl
import hashlib
import json
import logging
import os
import ssl
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import urllib.error
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from decimal import Decimal
from typing import Dict, List, Optional, Set

try:
    import certifi
except ImportError:
    certifi = None

from copytrade.models import Signal, WhaleTarget

logger = logging.getLogger(__name__)

# Polymarket exchange contracts (standard, neg-risk, v3). Every match emits one OrderFilled per
# order filled: OrderFilled(orderHash, maker, taker; side, tokenId, makerAmountFilled,
# takerAmountFilled, fee, ...). A BUY order pays makerAmount USDC for takerAmount shares, a SELL
# the reverse (both 6 decimals). The whale's own order shows up with maker == whale (when it is
# the taker, its counterparty is the exchange); the resting orders it hit carry taker == whale.
EXCHANGE_CONTRACTS = (
    "0xe111180000d2663c0091e4f400237545b87b996b",
    "0xe2222d279d744050d28e00520010520000310f59",
    "0xe3333700ca9d93003f00f0f71f8515005f6c00aa",
)
ORDER_FILLED_TOPIC = "0xd543adfd945773f1a62f74f0ee55a5e3b9b1a28262980ba90b1a89f2ea84d8ee"
# Public Polygon JSON-RPC over HTTPS. Their WebSocket log subscriptions accept but never deliver.
DEFAULT_RPC_ENDPOINTS = ["https://polygon-bor-rpc.publicnode.com", "https://polygon.drpc.org"]
DETECTOR_DEFAULTS = {
    "block_poll_seconds": 2.0,      # one eth_getLogs pass per new Polygon block (~2s)
    "max_block_range": 50,          # blocks per eth_getLogs call while catching up
    "max_catch_up_blocks": 300,     # after a longer gap skip ahead (Data API fallback covers it)
    "healthy_after_seconds": 30,    # healthy only while blocks keep advancing
    "rpc_timeout_seconds": 8,
}
# Polymarket real-time data socket: the public "activity/trades" topic streams every trade
# (proxyWallet, asset, side, price, size, transactionHash, timestamp = block time) about 1s after
# its block, ~1s before the block poller sees it. No key needed; filtered here by tracked wallet.
RTDS_URL = "wss://ws-live-data.polymarket.com"
STREAM_DEFAULTS = {
    "stream_aggregate_seconds": 0.1,   # one signal per (tx, wallet, token, side): most fills of one order arrive together
    "stream_silence_seconds": 20,      # firehose (~20+ trades/s): this long without a message = dead socket, reconnect
    "stream_ping_seconds": 5,
}

DEFAULT_WHALES = [
    WhaleTarget(
        address="0x3a8aa345d5db7ec5138298c8c4f4540259be7699",
        name="TheReturnOfDarthMaul",
        enabled=True,
    ),
    WhaleTarget(
        address="0x2a69660046d7acc4ab204d7cc5ba78b0776cd2f7",
        name="UpTheBlues",
        enabled=True,
    ),
]


_SSL_CONTEXT: Optional[ssl.SSLContext] = None


def _get_ssl_context() -> ssl.SSLContext:
    """One verified context per process (building one reloads the CA bundle, ~15 ms)."""
    global _SSL_CONTEXT
    if _SSL_CONTEXT is None:
        _SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where()) if certifi else ssl.create_default_context()
    return _SSL_CONTEXT



LEADERBOARD_URL = "https://data-api.polymarket.com/v2/leaderboard"
POSITIONS_URL = "https://data-api.polymarket.com/v2/positions"


_HTTP = None
_HTTP_LOCK = threading.Lock()
_HTTP_HEADERS = {"User-Agent": "polymarket-roboadvisor/1.0", "Accept": "application/json"}


def _http_client():
    """Shared keep-alive client (thread-safe pool): a warm Data API read takes ~80 ms instead of
    ~240 ms with a new TLS connection per request."""
    global _HTTP
    with _HTTP_LOCK:
        if _HTTP is None:
            import httpx
            _HTTP = httpx.Client(verify=_get_ssl_context(), headers=_HTTP_HEADERS, follow_redirects=True,
                                 limits=httpx.Limits(max_connections=32, max_keepalive_connections=16,
                                                     keepalive_expiry=120))
        return _HTTP


def keep_warm_data_api() -> bool:
    """One tiny positions read on the shared pool (keeps its Data API connection open)."""
    try:
        _http_json(f"{POSITIONS_URL}?user=0x{'0' * 39}1&limit=1", timeout=5)
        return True
    except Exception:
        return False


def _http_json(url: str, timeout: float = 15):
    """GET JSON; an HTTP error status raises urllib.error.HTTPError (code, headers) as before."""
    resp = _http_client().get(url, timeout=timeout)
    if resp.status_code >= 400:
        raise urllib.error.HTTPError(url, resp.status_code, resp.reason_phrase, resp.headers, None)
    return resp.json()


# Defaults for dynamic whale selection; overridable via copy_trading.whale_selection.
SELECTION_DEFAULTS = {
    "top_n_pnl": 10,
    "top_n_consistent": 10,
    "window_days": 30,
    "min_settled_bets": 100,
    "min_roi": 0.03,
    "min_win_rate": 0.0,
    "min_pnl": 0,
    "min_entries_7d": 20,
    "min_active_days": 15,
    "max_top3_share": 0.60,
    "high_price": 0.90,
    "max_high_price_usd_share": 0.30,
    "settled_low": 0.005,
    "settled_high": 0.995,
    "leaderboard_periods": ["month", "week", "all"],
    "leaderboard_sorts": ["PNL", "VOLUME"],
    "candidate_pool": 200,
    "position_max_pages": 20,
    "workers": 6,
    "min_qualified_warn": 3,
    "refresh_hours": 6,
    # Consistency gate over history_months back-to-back 30-day windows (copytrade.history).
    "history_months": 15,
    "min_active_months": 6,
    "active_month_min_bets": 5,
    "active_month_min_cost": 50.0,
    "require_active_last_month": True,
    "min_history_pnl": 0.0,
    "min_median_monthly_return": 0.0,
    "min_positive_month_share": 0.60,
    "history_max_pages": 120,
    "history_open_max_pages": 40,
    "history_overlap_hours": 24,
    "history_db_path": "~/Library/Application Support/polymarket-roboadvisor/wallet_history.sqlite",
    # Market-maker / hedger exclusions (copytrade.history.style_stats, maker_share). A copy of one
    # leg of a two-sided book, of a wallet trading hundreds of times a week, or of resting maker
    # fills (filled when informed flow hits them) is not the directional bet the wallet's P&L reflects.
    "style_window_days": 30,
    "max_two_sided_ratio": 0.30,
    "max_buys_per_week": 300,
    "max_maker_share": 1.0,         # report-only by default: see config (calibration 2026-11-11)
    "maker_scan_days": 3,
    "maker_min_fills": 20,
    "maker_scan_chunk_blocks": 9000,
    "rpc_endpoints": DEFAULT_RPC_ENDPOINTS,
    # Shared between the live and shadow services: one computes under a file lease, both read.
    "cache_path": "~/Library/Application Support/polymarket-roboadvisor/whale_selection.json",
    "cache_max_age_hours": 48,
    "lease_retry_seconds": 300,
}


def rpc_call(endpoints: List[str], method: str, params: list, timeout: float = 8, start: int = 0):
    """One JSON-RPC call, trying each endpoint once from index ``start``; raises the last error."""
    error: Optional[Exception] = None
    for i in range(len(endpoints)):
        endpoint = endpoints[(start + i) % len(endpoints)]
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        try:  # the shared keep-alive pool: the block poller calls every ~2 s
            resp = _http_client().post(endpoint, content=body, timeout=timeout,
                                       headers={"Content-Type": "application/json"})
            resp.raise_for_status()
            payload = resp.json()
            if isinstance(payload, dict) and payload.get("error"):
                raise RuntimeError(f"rpc error {payload['error']}")
            return payload["result"]
        except Exception as e:
            error = e
            if len(endpoints) == 1:
                break
    raise error or RuntimeError("no rpc endpoint")


def fill_role_rows(logs: List[dict], wallets: set) -> List[tuple]:
    """Maker/taker tally per (wallet, block) from OrderFilled logs whose maker is a given wallet.

    Every fill of a wallet's order carries maker == wallet. When that order was the taker the
    exchange contract is its counterparty (taker == log address); otherwise it was resting.
    USDC per fill: the maker amount on a BUY, the taker amount on a SELL (6 decimals).
    """
    agg: Dict[tuple, list] = {}
    seen = set()
    for log in logs or []:
        topics = log.get("topics") or []
        data = str(log.get("data") or "")
        if len(topics) < 4 or str(topics[0]).lower() != ORDER_FILLED_TOPIC or log.get("removed"):
            continue
        if len(data.removeprefix("0x")) < 64 * 4:
            continue
        ident = (str(log.get("transactionHash") or "").lower(), log.get("logIndex"))
        if ident in seen:
            continue
        seen.add(ident)
        maker, taker = _topic_address(topics[2]), _topic_address(topics[3])
        if maker not in wallets:
            continue
        side_buy = _word(data, 0) == 0
        usdc = (_word(data, 2) if side_buy else _word(data, 3)) / 1_000_000
        role = 1 if taker == str(log.get("address") or "").lower() else 0  # 1 = taker
        row = agg.setdefault((maker, int(str(log.get("blockNumber") or "0x0"), 16)), [0.0, 0.0, 0, 0])
        row[role] += usdc
        row[2 + role] += 1
    return [(w, b, *v) for (w, b), v in agg.items()]


def scan_fill_roles(addresses: List[str], start: int, end: int, rpc, chunk: int = 9000) -> List[tuple]:
    """fill_role_rows over [start, end] in eth_getLogs chunks (maker topic = the wallets)."""
    wallets = {a.lower() for a in addresses}
    topics = [ORDER_FILLED_TOPIC, None, [address_topic(a) for a in wallets]]
    rows: List[tuple] = []
    block = start
    while block <= end:
        stop = min(end, block + int(chunk) - 1)
        logs = rpc("eth_getLogs", [{"fromBlock": hex(block), "toBlock": hex(stop),
                                    "address": list(EXCHANGE_CONTRACTS), "topics": topics}]) or []
        rows += fill_role_rows(logs, wallets)
        block = stop + 1
    return rows


def _get_json(url: str, http_json=_http_json, tries: int = 4):
    """GET with backoff on 429/5xx (honours Retry-After); other errors raise immediately."""
    for attempt in range(tries):
        try:
            return http_json(url)
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500 or attempt == tries - 1:
                raise
            try:
                wait = float(e.headers.get("Retry-After") or 0)
            except (TypeError, ValueError, AttributeError):
                wait = 0
            time.sleep(max(wait, 1.5 * (attempt + 1)))


def _positions_since(address: str, status: str, cutoff: float, max_pages: int, http_json) -> tuple:
    """Newest-first positions (by last event) back to cutoff; returns (items, truncated)."""
    url = f"{POSITIONS_URL}?user={address}&status={status}&sort_by=TIMESTAMP&limit=500"
    items, cursor = [], None
    for _ in range(max(1, int(max_pages))):
        payload = _get_json(url + (f"&cursor={cursor}" if cursor else ""), http_json)
        page = (payload.get("data") if isinstance(payload, dict) else payload) or []
        items += [x for x in page if _num(x.get("last_event_at")) >= cutoff]
        cursor = (payload.get("pagination") or {}).get("next_cursor") if isinstance(payload, dict) else None
        if not page or not cursor or _num(page[-1].get("last_event_at")) < cutoff:
            return items, False
    return items, True


def _num(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def position_stats(
    address: str,
    config: Optional[dict] = None,
    http_json=_http_json,
    now: Optional[datetime] = None,
    max_pages: Optional[int] = None,
) -> Optional[dict]:
    """Copyability stats from a wallet's closed + open positions over the selection window.

    Settled bets are closed positions with non-zero realized P&L plus open positions already
    priced at ~0 (losers nobody redeemed) or ~1. Counting those open losers is what keeps
    the win rate honest; closed-only samples mostly contain redeemed winners.
    """
    cfg = {**SELECTION_DEFAULTS, **(config or {})}
    now_ts = (now or datetime.now(timezone.utc)).timestamp()
    cutoff, week = now_ts - float(cfg["window_days"]) * 86400, now_ts - 7 * 86400
    pages = int(max_pages or cfg["position_max_pages"])
    try:
        closed, t1 = _positions_since(address, "CLOSED", cutoff, pages, http_json)
        opened, t2 = _positions_since(address, "OPEN", cutoff, pages, http_json)
    except Exception as e:
        logger.debug(f"Position fetch failed for {address[:6]}…: {e}")
        return None
    return stats_from_positions(closed, opened, cfg, now_ts, t1 or t2)


def stats_from_positions(closed: List[dict], opened: List[dict], cfg: dict, now_ts: float, truncated: bool = False) -> dict:
    """position_stats on already-read positions (Data API rows, or wallet_history rows as of a past now_ts)."""
    cfg = {**SELECTION_DEFAULTS, **(cfg or {})}
    cutoff, week = now_ts - float(cfg["window_days"]) * 86400, now_ts - 7 * 86400
    lo, hi = float(cfg["settled_low"]), float(cfg["settled_high"])
    settled, pnls, entered, days = [], [], [], set()
    for x in closed:
        pnl = _num(x.get("realized_pnl"))
        pnls.append(pnl)
        if pnl:
            settled.append((pnl, x))
    for x in opened:
        pnl = _num(x.get("total_pnl"))
        pnls.append(pnl)
        price = _num(x.get("current_price"))
        if price <= lo or price >= hi:
            settled.append((pnl, x))
    oldest = now_ts
    for x in closed + opened:
        for key in ("first_entry_at", "last_event_at"):
            ts = _num(x.get(key))
            if ts >= cutoff:
                days.add(int(ts // 86400))
                oldest = min(oldest, ts)
        if _num(x.get("first_entry_at")) >= cutoff and _num(x.get("avg_price")) > 0:
            entered.append(x)
    cost = lambda x: _num(x.get("avg_price")) * _num(x.get("total_size"))
    settled_cost = sum(cost(x) for _, x in settled)
    settled_pnl = sum(p for p, _ in settled)
    entry_usd = sum(cost(x) for x in entered)
    high_usd = sum(cost(x) for x in entered if _num(x.get("avg_price")) >= float(cfg["high_price"]))
    net = sum(pnls)
    top3 = sum(sorted(pnls, reverse=True)[:3])
    active_days = len(days)
    if truncated and now_ts - oldest > 86400:
        # Page cap hit: scale the observed density to the full window.
        active_days = min(int(cfg["window_days"]), round(active_days * (now_ts - cutoff) / (now_ts - oldest)))
    return {
        "settled": len(settled),
        "wins": sum(p > 0 for p, _ in settled),
        "win_rate": (sum(p > 0 for p, _ in settled) / len(settled)) if settled else 0.0,
        "settled_pnl": settled_pnl,
        "roi": settled_pnl / settled_cost if settled_cost else 0.0,
        "net_pnl": net,
        "top3_share": top3 / net if net > 0 else float("inf"),
        "entries_7d": sum(_num(x.get("first_entry_at")) >= week for x in closed + opened),
        "active_days": active_days,
        "high_price_usd_share": high_usd / entry_usd if entry_usd else 0.0,
        "last_active": max([_num(x.get("last_event_at")) for x in closed + opened], default=0.0),
        "truncated": truncated,
    }


def whale_holds_token(address: str, token_id: str, condition_id: Optional[str], http_json=_http_json) -> Optional[bool]:
    """True/False whether the wallet still has an open position in token_id; None if unknown."""
    if not condition_id:
        return None
    try:
        payload = _get_json(f"{POSITIONS_URL}?user={address}&condition_id={condition_id}&limit=50", http_json)
    except Exception as e:
        logger.debug(f"Holding check failed for {address[:6]}…: {e}")
        return None
    items = (payload.get("data") if isinstance(payload, dict) else payload) or []
    return any(
        str(x.get("token_id")) == str(token_id) and str(x.get("status", "OPEN")).upper() == "OPEN"
        and _num(x.get("current_size")) > 0
        for x in items
    )


def whale_token_position(address: str, token_id: str, condition_id: Optional[str], http_json=_http_json,
                         timeout: float = 3.0) -> Optional[dict]:
    """The wallet's OPEN position in one token right now: {"size": Decimal (0 when it holds none),
    "last_event_at": epoch seconds or None}; None when it cannot be read (no condition id, API error).

    One try with a short timeout: this sits in front of a time-sensitive copy exit."""
    if not condition_id:
        return None
    try:
        payload = http_json(f"{POSITIONS_URL}?user={address}&condition_id={condition_id}&status=OPEN&limit=100",
                            timeout=timeout)
    except Exception as e:
        logger.debug(f"Whale position read failed for {address[:6]}…: {e}")
        return None
    items = (payload.get("data") if isinstance(payload, dict) else payload) or []
    for item in items:
        if str(item.get("token_id")) == str(token_id) and str(item.get("status", "OPEN")).upper() == "OPEN":
            seen = _num(item.get("last_event_at"))
            return {"size": Decimal(str(_num(item.get("current_size")))), "last_event_at": seen or None}
    return {"size": Decimal("0"), "last_event_at": None}


def wallet_group_positions(address: str, condition_id: Optional[str] = None, event_id: Optional[str] = None,
                           status: str = "OPEN", http_json=_http_json, timeout: float = 3.0) -> Optional[List[dict]]:
    """The wallet's positions in one market (condition) or one event; None if unknown (one try, short
    timeout: this sits in front of a time-sensitive copy BUY)."""
    if not (condition_id or event_id):
        return None
    scope = f"event_id={event_id}" if event_id else f"condition_id={condition_id}"
    try:
        payload = http_json(f"{POSITIONS_URL}?user={address}&{scope}&status={status}&limit=100", timeout=timeout)
    except Exception as e:
        logger.debug(f"Group position check failed for {address[:6]}…: {e}")
        return None
    return list((payload.get("data") if isinstance(payload, dict) else payload) or [])


def leaderboard(sort_by: str, time_period: str = "month", limit: int = 100, http_json=_http_json) -> List[dict]:
    """Official Data API leaderboard rows normalized to address/name/pnl (sort_by: PNL or VOLUME)."""
    payload = _get_json(f"{LEADERBOARD_URL}?time_period={time_period}&sort_by={sort_by}&limit={int(limit)}", http_json)
    rows = payload.get("data") if isinstance(payload, dict) else payload
    out = []
    for row in rows or []:
        wallet = str(row.get("user_id") or row.get("wallet") or row.get("proxyWallet") or "").strip()
        if not wallet:
            continue
        try:
            pnl = Decimal(str(row.get("pnl") or "0"))
        except Exception:
            continue
        name = str(row.get("user_name") or row.get("userName") or "").strip()
        if not name or name.lower().startswith("0x") and len(name) > 20:
            name = f"{wallet[:6]}…{wallet[-4:]}"  # unnamed profiles default to the full address
        out.append({"address": wallet, "name": name, "pnl": pnl})
    return out


# r_index mode keeps only activity/style eligibility; profitability is the composite index R's job.
INDEX_KEEP_RULES = ("entries_7d", "active_days", "settled_bets", "high_price", "active_months", "active_last_month",
                    "two_sided", "buys_per_week", "maker_share")


def qualification_failures(stats: Optional[dict], config: Optional[dict] = None) -> List[str]:
    """Names of the selection rules a wallet fails (empty list = copyable)."""
    if not stats:
        return ["no_data"]
    cfg = {**SELECTION_DEFAULTS, **(config or {})}
    rules = [
        ("entries_7d", stats["entries_7d"] >= int(cfg["min_entries_7d"])),
        ("active_days", stats["active_days"] >= int(cfg["min_active_days"])),
        ("settled_bets", stats["settled"] >= int(cfg["min_settled_bets"])),
        ("roi", stats["roi"] >= float(cfg["min_roi"])),
        ("win_rate", stats["win_rate"] >= float(cfg["min_win_rate"])),
        ("net_pnl", stats["net_pnl"] > float(cfg["min_pnl"])),
        ("top3_share", stats["top3_share"] <= float(cfg["max_top3_share"])),
        ("high_price", stats["high_price_usd_share"] <= float(cfg["max_high_price_usd_share"])),
    ]
    if "history" in stats:  # consistency gate, attached once the 30-day rules pass
        h = stats["history"]
        if not h:
            return [name for name, ok in rules if not ok] + ["no_history"]
        rules += [
            ("active_months", h["active_months"] >= int(cfg["min_active_months"])),
            ("active_last_month", h["active_last_month"] or not cfg["require_active_last_month"]),
            ("history_pnl", h["history_pnl"] > float(cfg["min_history_pnl"])),
            ("median_month", h["median_monthly"] > float(cfg["min_median_monthly_return"])),
            ("positive_months", h["positive_month_share"] >= float(cfg["min_positive_month_share"])),
            ("two_sided", h.get("two_sided_ratio", 0.0) <= float(cfg["max_two_sided_ratio"])),
            ("buys_per_week", h.get("buys_per_week", 0.0) <= float(cfg["max_buys_per_week"])),
            # unknown maker share (too few on-chain fills seen) never excludes
            ("maker_share", h.get("maker_share") is None or h["maker_share"] <= float(cfg["max_maker_share"])),
        ]
    return [name for name, ok in rules if not ok]


def select_copy_targets(
    seed_whales: Optional[List[WhaleTarget]] = None,
    config: Optional[dict] = None,
    http_json=_http_json,
    stats_fn=None,
    now: Optional[datetime] = None,
    report: Optional[dict] = None,
    history_fn=None,
    maker_fn=None,
    index_fn=None,
) -> List[WhaleTarget]:
    """Pick the wallets to copy: by default the composite profitability index R, or the rules fallback.

    selection_mode "r_index" (copy_trading.whale_selection, inherited by shadow): only the
    index_keep_rules (activity/style eligibility) apply, and the eligible wallets are ranked by the composite
    profitability index R (copytrade.r_index: percentile ranks of 90-day P&L, ROI, mean return per bet and
    low top-3 concentration); the top r_top_n are picked. selection_mode "rules" is the fallback: union of
    the top-N by 30-day P&L and the top-N by consistent monthly return.

    Candidates: leaderboard boards for every configured period x sort, deduped. A one-page
    pass rejects wallets without enough new positions this week before the full window is
    fetched. Wallets passing the 30-day rules then get their history_months history updated
    incrementally (copytrade.history) and must pass the consistency gate too. The second list
    ranks by median monthly return (mean as tie-break): robust to one lucky month, and unlike
    mean/std it does not favour tiny-edge market makers that a +1 tick copy cannot follow.
    Seeds are returned only when no leaderboard can be fetched; few qualifiers is a valid
    (logged) outcome: slots stay empty rather than relaxing filters. ``report`` receives counts.
    """
    cfg = {**SELECTION_DEFAULTS, **(config or {})}
    index_mode = str(cfg.get("selection_mode", "rules")) == "r_index"
    keep = set(cfg.get("index_keep_rules") or INDEX_KEEP_RULES)

    def failures(s):
        out = qualification_failures(s, cfg)
        return [r for r in out if r in keep or r in ("no_data", "no_history")] if index_mode else out
    seeds = [w for w in (seed_whales or []) if getattr(w, "enabled", True)]
    candidates: Dict[str, dict] = {}
    boards = 0
    for period in cfg["leaderboard_periods"]:
        for sort_by in cfg["leaderboard_sorts"]:
            try:
                rows = leaderboard(sort_by, period, int(cfg["candidate_pool"]), http_json)
            except Exception as e:
                logger.warning(f"Leaderboard {period}/{sort_by} unavailable: {e}")
                continue
            boards += 1
            for row in rows:
                candidates.setdefault(row["address"].lower(), row)
    if not boards:
        logger.warning("All leaderboards unavailable, keeping seed whales")
        return seeds
    if stats_fn is None:
        def stats_fn(addr, max_pages=None):
            return position_stats(addr, cfg, http_json, now, max_pages)

    def run(fn, keys):
        with ThreadPoolExecutor(max_workers=int(cfg["workers"])) as ex:
            return dict(zip(keys, ex.map(lambda k: fn(candidates[k]["address"]), keys)))

    quick = run(lambda a: stats_fn(a, max_pages=1), list(candidates))
    # A complete (untruncated) page is exact; truncated wallets are busy enough to fetch fully.
    active = [k for k, s in quick.items() if s and (s["truncated"] or s["entries_7d"] >= int(cfg["min_entries_7d"]))]
    stats = {k: (quick[k] if not quick[k]["truncated"] else None) for k in active}
    stats.update(run(stats_fn, [k for k, s in stats.items() if s is None]))
    passed_30d = [k for k, s in stats.items() if not failures(s)]
    if int(cfg["history_months"]) > 0 and passed_30d:
        if history_fn is None:
            from copytrade import history

            def history_fn(addresses):
                ts = (now or datetime.now(timezone.utc)).timestamp()
                return history.update_wallets(os.path.expanduser(str(cfg["history_db_path"])), addresses, cfg, ts,
                                              _positions_since, http_json)
        hist = history_fn([candidates[k]["address"] for k in passed_30d])
        if maker_fn is None:
            from copytrade import history

            def maker_fn(addresses):
                endpoints = list(cfg["rpc_endpoints"])
                rpc = lambda method, params: rpc_call(endpoints, method, params, timeout=30)
                latest = int(rpc("eth_blockNumber", []), 16)
                return history.update_fill_roles(
                    os.path.expanduser(str(cfg["history_db_path"])), addresses, cfg, latest,
                    lambda ws, a, b: scan_fill_roles(ws, a, b, rpc, int(cfg["maker_scan_chunk_blocks"])))
        try:
            makers = maker_fn([candidates[k]["address"] for k in passed_30d])
        except Exception as e:  # chain unavailable: maker share unknown, the other rules still apply
            logger.warning(f"Maker-share scan failed: {e}")
            makers = {}
        for k in passed_30d:
            h = hist.get(k)
            stats[k] = {**stats[k], "history": {**h, **(makers.get(k) or {})} if h else h}
    qualified = [k for k in passed_30d if not failures(stats[k])]
    month = lambda k: stats[k].get("history") or {}
    by_index: List[str] = []
    if index_mode:
        if index_fn is None:
            from copytrade import r_index

            def index_fn(addresses):  # R is ranked across every wallet of the history store, as in the backtest
                ts = (now or datetime.now(timezone.utc)).timestamp()
                return r_index.compute(cfg["history_db_path"], ts, cfg)
        idx = {a.lower(): v for a, v in (index_fn([candidates[k]["address"] for k in qualified]) if qualified else {}).items()}
        value = lambda k: (idx.get(k) or {}).get("R")
        ranked = [k for k in qualified if value(k) is not None]
        by_index = sorted(ranked, key=value, reverse=True)[: int(cfg.get("r_top_n", 15))]
        by_pnl, by_cons = [], []
        if report is not None:
            report["selection_mode"] = "r_index"
            report["index"] = [dict(wallet=f"{k[:6]}…{k[-4:]}", picked=k in by_index,
                                    **{f: (None if (idx.get(k) or {}).get(f) is None else round(idx[k][f], 4))
                                       for f in ("R", "pnl", "roi", "mean_ret", "top3", "n_bets")})
                               for k in sorted(qualified, key=lambda k: -(value(k) if value(k) is not None else -1e18))]
    else:
        by_pnl = sorted(qualified, key=lambda k: stats[k]["net_pnl"], reverse=True)[: int(cfg["top_n_pnl"])]
        by_cons = sorted(qualified, key=lambda k: (month(k).get("median_monthly", 0.0), month(k).get("mean_monthly", 0.0)),
                         reverse=True)[: int(cfg["top_n_consistent"])]
    if report is not None:
        style_rules = ("two_sided", "buys_per_week", "maker_share")
        style_out = {}
        for k in passed_30d:
            failed = [r for r in failures(stats[k]) if r in style_rules]
            if failed:
                h = month(k)
                style_out[k] = dict(name=candidates[k]["name"], wallet=f"{k[:6]}…{k[-4:]}", failed=failed,
                                    two_sided=round(h.get("two_sided_ratio", 0.0), 3),
                                    buys_week=round(h.get("buys_per_week", 0.0), 1),
                                    maker_share=None if h.get("maker_share") is None else round(h["maker_share"], 3))
        report.update(candidates=len(candidates), active=len(active), passed_30d=len(passed_30d),
                      qualified=len(qualified),
                      style_excluded={r: sum(r in v["failed"] for v in style_out.values()) for r in style_rules},
                      style_excluded_wallets=list(style_out.values()))
    if len(qualified) < int(cfg["min_qualified_warn"]):
        logger.warning(f"Only {len(qualified)} of {len(candidates)} leaderboard wallets pass the copy filters")
    selected: List[WhaleTarget] = []
    for key in dict.fromkeys(by_pnl + by_cons + by_index):
        row, s, h = candidates[key], stats[key], month(key)
        source = "+".join(tag for tag, lst in (("pnl", by_pnl), ("consistent", by_cons), ("r_index", by_index)) if key in lst)
        selected.append(WhaleTarget(
            address=row["address"], name=row["name"], enabled=True, source=source,
            win_rate=s["win_rate"], pnl=Decimal(str(round(s["net_pnl"], 2))), resolved=s["settled"],
            roi=s["roi"], entries_7d=s["entries_7d"], top3_share=s["top3_share"],
            high_price_share=s["high_price_usd_share"],
            median_monthly=h.get("median_monthly"), mean_monthly=h.get("mean_monthly"),
            positive_months=h.get("positive_month_share"), active_months=int(h.get("active_months") or 0),
            two_sided_ratio=h.get("two_sided_ratio"), buys_per_week=h.get("buys_per_week"),
            maker_share=h.get("maker_share"),
        ))
    return selected


def describe_targets(whales: List[WhaleTarget]) -> str:
    """One-line log summary: list sizes plus per-wallet selection stats."""
    n_pnl = sum("pnl" in (w.source or "").split("+") for w in whales)
    n_cons = sum("consistent" in (w.source or "").split("+") for w in whales)
    parts = []
    for w in whales:
        if w.roi is None:
            parts.append(f"{w.name}[seed]")
        else:
            months = (f" med={w.median_monthly:.1%} mean={w.mean_monthly:.1%} pos={w.positive_months:.0%} "
                      f"act={w.active_months}m") if w.median_monthly is not None else ""
            if w.two_sided_ratio is not None:
                maker = "?" if w.maker_share is None else f"{w.maker_share:.0%}"
                months += f" 2side={w.two_sided_ratio:.0%} buys/wk={w.buys_per_week:.0f} maker={maker}"
            parts.append(
                f"{w.name}[{w.source} roi={w.roi:.1%} wr={w.win_rate:.0%} n={w.resolved} 7d={w.entries_7d} "
                f"top3={w.top3_share:.0%} hi$={w.high_price_share:.0%} pnl30=${w.pnl:,.0f}{months}]"
            )
    n_idx = sum("r_index" in (w.source or "").split("+") for w in whales)
    lists = f"R index {n_idx}" if n_idx else f"top P&L {n_pnl}, top consistent {n_cons}"
    return f"{len(whales)} wallets ({lists}): " + ", ".join(parts)


def carry_tracked_since(picked: List[WhaleTarget], previous: List[WhaleTarget], now: float) -> List[WhaleTarget]:
    """Keep each wallet's entry time while it stays tracked; new entries (and re-entries) start now."""
    since = {w.normalized_address(): w.tracked_since for w in previous or [] if w.tracked_since}
    return [replace(w, tracked_since=since.get(w.normalized_address()) or now) for w in picked]


def _cache_paths(cfg: dict) -> tuple:
    path = Path(os.path.expanduser(str(cfg["cache_path"])))
    return path, path.with_name(path.name + ".lock")


# Settings that only affect where/when the selection runs, not which wallets it picks.
_FINGERPRINT_IGNORED = {"cache_path", "history_db_path", "workers", "refresh_hours", "cache_max_age_hours",
                        "bootstrap_cache_path",
                        "lease_retry_seconds", "min_qualified_warn"}


def selection_fingerprint(cfg: dict) -> str:
    """Short hash of the selection rules; a cache written under different rules is treated as stale."""
    rules = {k: v for k, v in sorted({**SELECTION_DEFAULTS, **(cfg or {})}.items()) if k not in _FINGERPRINT_IGNORED}
    return hashlib.sha256(json.dumps(rules, sort_keys=True, default=str).encode()).hexdigest()[:16]


def save_selection_cache(path: Path, whales: List[WhaleTarget], report: dict, selected_at: float,
                         config_fp: Optional[str] = None) -> None:
    """Atomically persist a whale selection (tmp file + rename, readers never see partial JSON)."""
    rows = []
    for w in whales:
        row = asdict(w)
        row["pnl"] = None if w.pnl is None else str(w.pnl)
        rows.append(row)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"selected_at": selected_at, "config_fp": config_fp, "report": report, "whales": rows}, indent=1))
    os.replace(tmp, path)


def load_selection_cache(path: Path) -> Optional[dict]:
    """Read a persisted selection; None when missing or unreadable."""
    try:
        payload = json.loads(Path(path).read_text())
        whales = [
            WhaleTarget(**{**row, "pnl": None if row.get("pnl") is None else Decimal(str(row["pnl"])),
                           # caches written before entry times existed: the wallet entered at that selection
                           "tracked_since": row.get("tracked_since") or float(payload["selected_at"])})
            for row in payload["whales"]
        ]
        return {"selected_at": float(payload["selected_at"]), "report": payload.get("report") or {}, "whales": whales,
                "config_fp": payload.get("config_fp")}
    except Exception as e:
        if Path(path).exists():
            logger.warning(f"Ignoring unreadable whale cache {path}: {e}")
        return None


def _word(data: str, index: int) -> int:
    body = data[2:] if data.startswith("0x") else data
    return int(body[64 * index:64 * (index + 1)], 16)


def _topic_address(topic: str) -> str:
    return "0x" + topic[-40:].lower()


def address_topic(address: str) -> str:
    return "0x" + "0" * 24 + address.strip().lower()[2:]


def token_maker_fills(logs: List[dict], token_id: str) -> List[tuple]:
    """(side, price, shares) of every resting order filled on ``token_id`` in OrderFilled logs.

    Only maker-order logs count (a taker order's own aggregate log, taker == exchange, would
    double count the same shares). side is the resting order's side: BUY = a seller hit a bid,
    SELL = a buyer lifted an ask. price = USDC / shares (6 decimals both).
    """
    out: List[tuple] = []
    seen = set()
    token = str(token_id)
    for log in logs or []:
        topics = log.get("topics") or []
        data = str(log.get("data") or "")
        if len(topics) < 4 or str(topics[0]).lower() != ORDER_FILLED_TOPIC or log.get("removed"):
            continue
        if len(data.removeprefix("0x")) < 64 * 4 or str(_word(data, 1)) != token:
            continue
        ident = (str(log.get("transactionHash") or "").lower(), log.get("logIndex"))
        if ident in seen:
            continue
        seen.add(ident)
        if _topic_address(topics[3]) == str(log.get("address") or "").lower():
            continue
        side = "BUY" if _word(data, 0) == 0 else "SELL"
        maker_amount, taker_amount = _word(data, 2), _word(data, 3)
        usdc, shares = (maker_amount, taker_amount) if side == "BUY" else (taker_amount, maker_amount)
        if shares <= 0 or usdc <= 0:
            continue
        out.append((side, Decimal(usdc) / Decimal(shares), Decimal(shares) / Decimal(1_000_000)))
    return out


def decode_order_fills(logs: List[dict], whale_map: Dict[str, WhaleTarget]) -> List[Signal]:
    """Aggregate tracked-wallet fills per (tx, wallet, token, side) from exchange OrderFilled logs.

    price = the whale's average fill price (USDC / shares); last_price = the worst level its order
    walked (from the resting orders it hit, complement legs converted with 1 - p), or the average
    when the whale was the resting maker. timestamp = block time.
    """
    own: Dict[tuple, dict] = {}
    levels: Dict[tuple, list] = {}
    seen_logs = set()
    for log in logs or []:
        topics = log.get("topics") or []
        data = log.get("data") or ""
        if len(topics) < 4 or str(topics[0]).lower() != ORDER_FILLED_TOPIC or log.get("removed"):
            continue
        if len(data.removeprefix("0x")) < 64 * 4:
            continue
        tx = str(log.get("transactionHash") or "").lower()
        ident = (tx, log.get("logIndex"))
        if ident in seen_logs:
            continue
        seen_logs.add(ident)
        side = "BUY" if _word(data, 0) == 0 else "SELL"
        token = str(_word(data, 1))
        maker_amount, taker_amount = _word(data, 2), _word(data, 3)
        usdc, shares = (maker_amount, taker_amount) if side == "BUY" else (taker_amount, maker_amount)
        if shares <= 0 or usdc <= 0:
            continue
        maker, taker = _topic_address(topics[2]), _topic_address(topics[3])
        if maker in whale_map:
            agg = own.setdefault((tx, maker, token, side), {"usdc": 0, "shares": 0, "ts": None})
            agg["usdc"] += usdc
            agg["shares"] += shares
            if log.get("blockTimestamp"):
                agg["ts"] = int(str(log["blockTimestamp"]), 16)
        if taker in whale_map:
            levels.setdefault((tx, taker), []).append((token, Decimal(usdc) / Decimal(shares)))
    signals = []
    for (tx, address, token, side), agg in own.items():
        average = Decimal(agg["usdc"]) / Decimal(agg["shares"])
        walked = [p if tok == token else Decimal(1) - p for tok, p in levels.get((tx, address), [])]
        last = (max(walked) if side == "BUY" else min(walked)) if walked else average
        whale = whale_map[address]
        signals.append(Signal(
            whale_address=whale.address,
            whale_name=whale.name,
            side=side,
            token_id=token,
            price=average.quantize(Decimal("0.0001")),
            shares=(Decimal(agg["shares"]) / Decimal(1_000_000)).quantize(Decimal("0.000001")),
            tx_hash=tx,
            timestamp=datetime.fromtimestamp(agg["ts"], tz=timezone.utc) if agg["ts"] else datetime.now(timezone.utc),
            source="chain",
            last_price=last.quantize(Decimal("0.0001")),
        ))
    return signals



def _stream_coalesce_key(signal: Signal):
    """Group RTDS fills that are one wallet trade even when match ids differ."""
    ts = signal.timestamp
    if ts is not None and getattr(ts, "tzinfo", None) is None:
        ts = ts.replace(tzinfo=timezone.utc)
    epoch = int(ts.timestamp()) if ts is not None else 0
    return (str(signal.whale_address).strip().lower(), str(signal.token_id), str(signal.side).upper(), epoch)


class CopyTradeTracker:
    """Monitors target whale accounts via an on-chain block poller with a Data API fallback."""

    def __init__(
        self,
        whales: Optional[List[WhaleTarget]] = None,
        seen_signal_ids: Optional[Set[str]] = None,
    ):
        self.whales: List[WhaleTarget] = whales if whales is not None else list(DEFAULT_WHALES)
        self.seen_signal_ids: Set[str] = seen_signal_ids if seen_signal_ids is not None else set()
        self._whale_map: Dict[str, WhaleTarget] = {
            w.normalized_address(): w for w in self.whales if w.enabled
        }
        self._chain_signals: List[Signal] = []
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._detector_thread: Optional[threading.Thread] = None
        self._detector_cfg: dict = dict(DETECTOR_DEFAULTS)
        self._endpoints: List[str] = list(DEFAULT_RPC_ENDPOINTS)
        self._endpoint_index = 0
        self._last_block: Optional[int] = None
        self.last_block_at: float = 0.0
        self.blocks_seen = 0
        self.chain_events = 0
        self.detector_errors = 0
        # Set whenever the block poller or the stream queues a signal: wakes the copy lane at once.
        self.signal_ready = threading.Event()
        # Called (non-blocking) with the first stream fill of each tracked, copyable BUY and its
        # conditionId, while its fills are still aggregating; the copy runner warms the BUY's lookups.
        self.on_buy_seen = None
        self._stream_thread: Optional[threading.Thread] = None
        self._stream_cfg: dict = dict(STREAM_DEFAULTS)
        self._stream_buffer: Dict[tuple, list] = {}
        self.stream_url = RTDS_URL
        self.stream_connected = False
        self.last_stream_msg_at: float = 0.0
        self.stream_messages = 0
        self.stream_events = 0
        self.stream_reconnects = 0
        # Detector race (stream vs block poller) on the same signal id: who saw it first and by how much.
        self._first_seen: Dict[str, tuple] = {}
        self.race_wins: Dict[str, int] = {}
        self.race_leads: List[float] = []
        self._refresh_thread: Optional[threading.Thread] = None
        self._selected_at: float = 0.0
        self._last_attempt: float = 0.0
        self._cache_mtime: Optional[float] = None
        self.pre_entry_skipped = 0     # BUY signals traded before their wallet entered the list
        self.stale_skipped = 0         # BUY signals older than max_signal_age_seconds when detected
        self.max_signal_age_seconds = 60.0

    def set_whales(self, whales: List[WhaleTarget]) -> None:
        """Replace the live whale set used by both the block poller and Data API polling."""
        whales = list(whales)
        self._whale_map = {w.normalized_address(): w for w in whales if w.enabled}
        self.whales = whales

    def _adopt_cache(self, path: Path, max_age: float, config_fp: Optional[str] = None) -> bool:
        """Switch to a newer shared selection (written by this or the sibling service).

        A cache written under other selection rules (config_fp mismatch, or none recorded) is not
        adopted, so a refresh runs. Its wallets are not tracked: a mode or rule change would
        otherwise keep the previous selection until the (possibly long) recompute finishes.
        """
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return False
        if mtime == self._cache_mtime:
            return False
        self._cache_mtime = mtime
        cached = load_selection_cache(path)
        if not cached or cached["selected_at"] <= self._selected_at or time.time() - cached["selected_at"] > max_age:
            return False
        if config_fp and cached.get("config_fp") != config_fp:
            n = len(cached["whales"]) if cached.get("whales") else 0
            print(f"[CopyTrade] Selection rules changed since the shared cache was written; "
                  f"ignoring its {n} wallets and recomputing", flush=True)
            return False
        self.set_whales(cached["whales"])
        self._selected_at = cached["selected_at"]
        rep = cached["report"]
        print(f"[CopyTrade] Loaded {describe_targets(cached['whales'])} | from shared cache, "
              f"{(time.time() - self._selected_at) / 60:.0f} min old, {rep.get('qualified', '?')} qualified of "
              f"{rep.get('candidates', '?')} candidates", flush=True)
        return True

    def refresh_whales(self, seeds: List[WhaleTarget], config: Optional[dict] = None, blocking: bool = False) -> bool:
        """Keep the whale set current: adopt the shared cache, recompute only when it is stale.

        Called every loop. A fresher cache file is loaded immediately (startup is instant when
        one exists). When the selection is older than refresh_hours, a background thread takes
        a non-blocking file lease; the holder recomputes and writes the cache, the sibling
        service simply picks the result up on a later call. Returns True if a refresh started.
        """
        cfg = {**SELECTION_DEFAULTS, **(config or {})}
        path, lock_path = _cache_paths(cfg)
        fp = selection_fingerprint(cfg)
        self._adopt_cache(path, float(cfg["cache_max_age_hours"]) * 3600, fp)
        if not self.whales and cfg.get("bootstrap_cache_path"):
            # e.g. shadow's own index selection not computed yet: track the shared selection meanwhile
            boot = load_selection_cache(Path(os.path.expanduser(str(cfg["bootstrap_cache_path"]))))
            if boot and boot["whales"]:
                self.set_whales(boot["whales"])
                print(f"[CopyTrade] No selection in {path.name} yet; tracking the {len(boot['whales'])} wallets of "
                      f"{Path(str(cfg['bootstrap_cache_path'])).name} until it is computed", flush=True)
        now = time.time()
        if self._refresh_thread and self._refresh_thread.is_alive():
            return False
        if self._selected_at and now - self._selected_at < float(cfg["refresh_hours"]) * 3600:
            return False
        if self._last_attempt and now - self._last_attempt < float(cfg["lease_retry_seconds"]):
            return False
        self._last_attempt = now

        def job():
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            with open(lock_path, "a+") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    print("[CopyTrade] Whale refresh already running in the sibling service; will use its cache",
                          flush=True)
                    return
                try:
                    self._cache_mtime = None  # re-check: the sibling may have just finished
                    if self._adopt_cache(path, float(cfg["refresh_hours"]) * 3600, fp):
                        return
                    started, report = time.time(), {}
                    picked = select_copy_targets(seed_whales=seeds, config=config, report=report)
                    if not report:  # every leaderboard failed: keep what we have, seeds only if empty
                        if not self.whales:
                            self.set_whales(picked)
                        print(f"[CopyTrade] Leaderboard unavailable; tracking {describe_targets(self.whales)}", flush=True)
                        return
                    self._selected_at = time.time()
                    previous = load_selection_cache(path)
                    picked = carry_tracked_since(picked, previous["whales"] if previous else self.whales, self._selected_at)
                    save_selection_cache(path, picked, report, self._selected_at, fp)
                    self._cache_mtime = path.stat().st_mtime
                    self.set_whales(picked)
                    low = " (LOW: few wallets pass the copy filters)" if report["qualified"] < int(cfg["min_qualified_warn"]) else ""
                    print(f"[CopyTrade] Tracking {describe_targets(picked)} | {report['qualified']} qualified "
                          f"({report.get('passed_30d', '?')} pass 30d rules) of {report['candidates']} candidates{low} | refresh took {time.time() - started:.0f}s",
                          flush=True)
                except Exception as e:
                    print(f"[CopyTrade] Whale refresh failed, keeping current wallets: {e}", flush=True)
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)

        if blocking:
            job()
        else:
            self._refresh_thread = threading.Thread(target=job, daemon=True, name="copytrade-whales")
            self._refresh_thread.start()
        return True

    def load_seen_from_db(self, connection) -> None:
        """Load processed signal IDs from SQLite runtime_state to prevent re-executing on restart."""
        try:
            cursor = connection.execute(
                "SELECT key FROM runtime_state WHERE key LIKE 'copytrade:signal:%'"
            )
            for row in cursor.fetchall():
                key = row[0][len("copytrade:signal:"):]
                self.seen_signal_ids.add(key)
        except Exception as e:
            logger.warning(f"Could not load seen copytrade signals: {e}")

    def mark_signal_processed(self, connection, signal: Signal) -> None:
        """Record signal ID in memory and SQLite runtime_state."""
        self.seen_signal_ids.add(signal.signal_id)
        if connection is not None:
            try:
                with connection:  # never leave an implicit write transaction open
                    connection.execute(
                        "INSERT OR REPLACE INTO runtime_state VALUES (?, ?)",
                        (f"copytrade:signal:{signal.signal_id}", signal.timestamp.isoformat()),
                    )
            except Exception as e:
                logger.warning(f"Failed to record signal state: {e}")

    def parse_data_api_trade(self, item: dict, whale: WhaleTarget) -> Optional[Signal]:
        """Convert a Polymarket Data API (v2 or v1) trade JSON object to a Signal."""
        try:
            tx_hash = str(item.get("transaction_hash") or item.get("transactionHash") or "")
            side = str(item.get("side", "")).upper()
            token_id = str(item.get("token_id") or item.get("asset") or "")
            if not token_id or side not in ("BUY", "SELL"):
                return None

            price = Decimal(str(item.get("price", "0.50")))
            size = Decimal(str(item.get("size", "0")))
            raw_ts = item.get("timestamp")
            if isinstance(raw_ts, (int, float)):
                ts = datetime.fromtimestamp(raw_ts, tz=timezone.utc)
            else:
                ts = datetime.now(timezone.utc)

            title = str(item.get("title") or "")
            outcome = str(item.get("outcome") or "")

            return Signal(
                whale_address=whale.address,
                whale_name=whale.name,
                side=side,
                token_id=token_id,
                price=price,
                shares=size,
                tx_hash=tx_hash,
                timestamp=ts,
                market_title=title,
                outcome=outcome,
                source="data_api",
            )
        except Exception as e:
            logger.debug(f"Error parsing trade: {e}")
            return None

    def fetch_whale_trades_data_api(
        self,
        whale: WhaleTarget,
        limit: int = 10,
        timeout: float = 5.0,
    ) -> List[Signal]:
        """Fetch latest trades for a whale from Polymarket Data API v2."""
        url = f"https://data-api.polymarket.com/v2/trades?user={whale.address}&limit={limit}"
        signals = []
        try:
            payload = _http_json(url, timeout=timeout)
            items = payload.get("data") if isinstance(payload, dict) else payload
            if isinstance(items, list):
                for item in items:
                    sig = self.parse_data_api_trade(item, whale)
                    if sig:
                        signals.append(sig)
        except Exception as e:
            logger.debug(f"Data API fetch error for {whale.name}: {e}")
        return signals

    # ---- on-chain detector: HTTP block poller over the RPC endpoint list ------------------------

    @property
    def detector_healthy(self) -> bool:
        """True only while new blocks keep arriving (an open socket alone proves nothing)."""
        limit = float(self._detector_cfg.get("healthy_after_seconds", 30))
        return self.last_block_at > 0 and time.time() - self.last_block_at <= limit

    def detector_status(self) -> str:
        age = f"{time.time() - self.last_block_at:.0f}s ago" if self.last_block_at else "never"
        host = self._endpoints[self._endpoint_index % len(self._endpoints)].split("//")[-1].split("/")[0]
        status = (f"{'healthy' if self.detector_healthy else 'DOWN'} via {host}: block {self._last_block} ({age}), "
                  f"{self.blocks_seen} blocks, {self.chain_events} whale fills, {self.detector_errors} rpc errors")
        if self._stream_thread:
            status += f" | stream {self.stream_status()} | {self.race_status()}"
        return status

    def _rpc(self, method: str, params: list):
        # Current endpoint only: the detector loop itself fails over (and backs off) on errors.
        endpoint = self._endpoints[self._endpoint_index % len(self._endpoints)]
        return rpc_call([endpoint], method, params, timeout=float(self._detector_cfg.get("rpc_timeout_seconds", 8)))

    def poll_blocks_once(self, rpc=None) -> int:
        """One detector pass: OrderFilled logs of tracked wallets in the new blocks. Returns #signals."""
        rpc = rpc or self._rpc
        cfg = self._detector_cfg
        latest = int(rpc("eth_blockNumber", []), 16)
        if self._last_block is None or latest - self._last_block > int(cfg.get("max_catch_up_blocks", 300)):
            self._last_block = latest - 1
        if latest <= self._last_block:
            return 0
        start = self._last_block + 1
        end = min(latest, start + int(cfg.get("max_block_range", 50)) - 1)
        whale_map = dict(self._whale_map)
        found: List[Signal] = []
        if whale_map:
            wallets = [address_topic(a) for a in whale_map]
            base = {"fromBlock": hex(start), "toBlock": hex(end), "address": list(EXCHANGE_CONTRACTS)}
            own = rpc("eth_getLogs", [dict(base, topics=[ORDER_FILLED_TOPIC, None, wallets])]) or []
            if own:  # the levels the whale walked only matter when it traded
                own += rpc("eth_getLogs", [dict(base, topics=[ORDER_FILLED_TOPIC, None, None, wallets])]) or []
            found = decode_order_fills(own, whale_map)
        if found:
            self._queue_signals(found)
            self.chain_events += len(found)
        self._last_block = end
        self.blocks_seen += end - start + 1
        self.last_block_at = time.time()
        return len(found)

    def start_detector(self, config: Optional[dict] = None) -> None:
        """Start the background block poller (copy_trading.detector settings)."""
        if self._detector_thread and self._detector_thread.is_alive():
            return
        cfg = dict(DETECTOR_DEFAULTS)
        cfg.update({k: v for k, v in (config or {}).items() if k in DETECTOR_DEFAULTS})
        self._detector_cfg = cfg
        self._endpoints = list((config or {}).get("rpc_endpoints") or DEFAULT_RPC_ENDPOINTS)
        self._stop_event.clear()
        self._detector_thread = threading.Thread(target=self._run_detector, daemon=True, name="copytrade-blocks")
        self._detector_thread.start()
        logger.info(f"[CopyTrade] Block poller started across {len(self._endpoints)} RPC endpoints")

    def stop_detector(self) -> None:
        self._stop_event.set()
        for thread in (self._detector_thread, self._stream_thread):
            if thread and thread.is_alive():
                thread.join(timeout=4.0)

    def _queue_signals(self, signals: List[Signal]) -> None:
        with self._lock:
            self._chain_signals.extend(signals)
        self.signal_ready.set()

    # ---- real-time detector: Polymarket RTDS trade stream ------------------------------------

    @property
    def stream_healthy(self) -> bool:
        limit = float(self._stream_cfg.get("stream_silence_seconds", 20))
        return self.stream_connected and time.time() - self.last_stream_msg_at <= limit

    def stream_status(self) -> str:
        age = f"{time.time() - self.last_stream_msg_at:.0f}s ago" if self.last_stream_msg_at else "never"
        return (f"{'healthy' if self.stream_healthy else 'DOWN'}: last msg {age}, {self.stream_messages} trades seen, "
                f"{self.stream_events} whale fills, {self.stream_reconnects} reconnects")

    def handle_stream_message(self, message: dict, now: Optional[float] = None) -> bool:
        """Buffer one RTDS activity/trades message when its wallet is tracked. Returns True if buffered."""
        if message.get("topic") != "activity" or message.get("type") not in ("trades", None):
            return False
        item = message.get("payload") or {}
        self.stream_messages += 1
        whale = self._whale_map.get(str(item.get("proxyWallet") or "").strip().lower())
        if whale is None:
            return False
        sig = self.parse_data_api_trade(item, whale)
        if sig is None or not sig.tx_hash or sig.shares <= 0:
            return False
        key = _stream_coalesce_key(sig)
        clock = now if now is not None else time.time()
        with self._lock:
            first = key not in self._stream_buffer
            self._stream_buffer.setdefault(key, [clock]).append(sig)
        hook = self.on_buy_seen
        if first and hook is not None and sig.side == "BUY" and sig.signal_id not in self.seen_signal_ids \
                and self.buy_gate(sig, clock, self.max_signal_age_seconds) is None:
            try:
                hook(sig, str(item.get("conditionId") or "") or None)
            except Exception as e:
                logger.debug(f"[CopyTrade] BUY prefetch failed to start: {e}")
        return True

    def flush_stream(self, now: Optional[float] = None, force: bool = False) -> int:
        """Queue one aggregated signal per buffered (tx, wallet, token, side) older than the window.

        Same fields as decode_order_fills: price = the whale's size-weighted average, last_price = the
        worst level among its fills (BUY: highest, SELL: lowest), timestamp = trade (block) time.
        Fills of the same wallet, token, side and timestamp second are then merged, even when the
        stream gave each match a different trade id, so one wallet trade becomes one signal.
        """
        now = time.time() if now is None else now
        window = float(self._stream_cfg.get("stream_aggregate_seconds", 0.25))
        with self._lock:
            ready = [k for k, v in self._stream_buffer.items() if force or now - v[0] >= window]
            groups = [self._stream_buffer.pop(k)[1:] for k in ready]
        buckets: dict = {}
        for fills in groups:
            for fill in fills:
                buckets.setdefault(_stream_coalesce_key(fill), []).append(fill)
        out = []
        extra_ids = []
        for fills in buckets.values():
            shares = sum(f.shares for f in fills)
            average = sum(f.price * f.shares for f in fills) / shares
            prices = [f.price for f in fills]
            first = fills[0]
            out.append(replace(
                first, source="rtds", shares=shares.quantize(Decimal("0.000001")),
                price=average.quantize(Decimal("0.0001")),
                last_price=(max(prices) if first.side == "BUY" else min(prices)).quantize(Decimal("0.0001")),
                detected_at=datetime.now(timezone.utc),
            ))
            for fill in fills[1:]:
                if fill.signal_id != first.signal_id:
                    extra_ids.append(fill.signal_id)
        if extra_ids:
            with self._lock:
                self.seen_signal_ids.update(extra_ids)
        if out:
            self._queue_signals(out)
            self.stream_events += len(out)
        return len(out)

    def start_stream(self, config: Optional[dict] = None) -> None:
        """Start the RTDS trade stream thread (copy_trading.stream = rtds); reconnects forever."""
        if self._stream_thread and self._stream_thread.is_alive():
            return
        cfg = dict(STREAM_DEFAULTS)
        cfg.update({k: v for k, v in (config or {}).items() if k in STREAM_DEFAULTS})
        self._stream_cfg = cfg
        self.stream_url = str((config or {}).get("stream_url") or RTDS_URL)
        self._stop_event.clear()
        self._stream_thread = threading.Thread(target=lambda: asyncio.run(self._run_stream()), daemon=True,
                                               name="copytrade-stream")
        self._stream_thread.start()
        logger.info("[CopyTrade] RTDS trade stream started")

    async def _stream_session(self) -> None:
        import websockets  # optional dependency, only needed when the stream is on
        cfg = self._stream_cfg
        silence, ping = float(cfg["stream_silence_seconds"]), float(cfg["stream_ping_seconds"])
        window = float(cfg["stream_aggregate_seconds"])
        async with websockets.connect(self.stream_url, ssl=_get_ssl_context(), ping_interval=None,
                                      open_timeout=10, max_size=2 ** 22) as ws:
            await ws.send(json.dumps({"action": "subscribe",
                                      "subscriptions": [{"topic": "activity", "type": "trades"}]}))
            self.stream_connected = True
            self.last_stream_msg_at = last_ping = time.time()
            while not self._stop_event.is_set():
                if time.time() - last_ping >= ping:
                    await ws.send("PING")
                    last_ping = time.time()
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=window / 2)
                except asyncio.TimeoutError:
                    raw = None
                if raw and raw[:1] == "{":
                    self.last_stream_msg_at = time.time()
                    try:
                        self.handle_stream_message(json.loads(raw))
                    except (ValueError, TypeError):
                        pass
                self.flush_stream()
                if time.time() - self.last_stream_msg_at > silence:
                    raise TimeoutError(f"no trades for {silence:.0f}s")

    async def _run_stream(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            started = time.time()
            try:
                await self._stream_session()
            except Exception as e:  # dropped socket / silence / handshake: reconnect with backoff
                print(f"[CopyTrade] RTDS stream reconnecting after {type(e).__name__}: {str(e)[:120]}", flush=True)
            self.stream_connected = False
            self.flush_stream(force=True)
            if self._stop_event.is_set():
                break
            self.stream_reconnects += 1
            backoff = 1.0 if time.time() - started > 60 else min(backoff * 2, 30.0)
            await asyncio.sleep(backoff)

    def _run_detector(self) -> None:
        poll = float(self._detector_cfg.get("block_poll_seconds", 2.0))
        backoff = poll
        while not self._stop_event.is_set():
            started = time.time()
            try:
                self.poll_blocks_once()
                backoff = poll
            except Exception as e:  # rate limit / timeout / bad node: fail over and back off
                self.detector_errors += 1
                self._endpoint_index += 1
                backoff = min(backoff * 2, 15.0)
                logger.info(f"[CopyTrade] RPC failover after error: {str(e)[:120]}")
                self._stop_event.wait(backoff)
                continue
            self._stop_event.wait(max(0.2, poll - (time.time() - started)))

    # ---- signal queue ----------------------------------------------------------------------

    def _data_api_signals(self, limit_per_whale: int) -> List[Signal]:
        whales = [w for w in self.whales if w.enabled]
        if not whales:
            return []
        with ThreadPoolExecutor(max_workers=min(8, len(whales))) as ex:
            batches = list(ex.map(lambda w: self.fetch_whale_trades_data_api(w, limit=limit_per_whale), whales))
        return [sig for batch in batches for sig in batch]

    def poll_new_signals(self, connection=None, limit_per_whale: int = 5, include_data_api: bool = True,
                         max_signal_age: Optional[float] = None) -> List[Signal]:
        """Drain stream/block-poller signals, then the Data API fallback, deduplicated.

        Both paths share signal ids (tx:token:side), so whichever arrives first wins. Every
        BUY passes the entry gate (see buy_gate).
        """
        if connection is not None:
            self.load_seen_from_db(connection)
        with self._lock:
            batch, self._chain_signals = self._chain_signals, []
        if include_data_api:
            batch += self._data_api_signals(limit_per_whale)
        max_age = self.max_signal_age_seconds if max_signal_age is None else float(max_signal_age)
        now = time.time()
        new_signals, ids = [], set()
        for sig in batch:
            self._note_race(sig)
            if sig.signal_id in self.seen_signal_ids or sig.signal_id in ids:
                continue
            reason = self.buy_gate(sig, now, max_age)
            if reason:
                self.seen_signal_ids.add(sig.signal_id)  # counted once, never copied
                if reason == "pre_entry":
                    self.pre_entry_skipped += 1
                else:
                    self.stale_skipped += 1
                logger.debug(f"[CopyTrade] Skipping {sig.whale_name} BUY ({reason})")
                continue
            ids.add(sig.signal_id)
            new_signals.append(sig)
        return new_signals

    def _note_race(self, sig: Signal) -> None:
        """Record the first detector per signal id; when the other one reports it too, count the winner's lead."""
        if sig.source not in ("rtds", "chain"):
            return
        first = self._first_seen.get(sig.signal_id)
        if first is None:
            self._first_seen[sig.signal_id] = (sig.source, sig.detected_at)
            if len(self._first_seen) > 5000:
                self._first_seen.pop(next(iter(self._first_seen)))
        elif first[0] != sig.source and first[0] != "done":
            self.race_wins[first[0]] = self.race_wins.get(first[0], 0) + 1
            self.race_leads.append((sig.detected_at - first[1]).total_seconds())
            del self.race_leads[:-500]
            self._first_seen[sig.signal_id] = ("done", first[1])

    def race_status(self) -> str:
        if not self.race_leads:
            return "first: no shared fills yet"
        leads = sorted(self.race_leads)
        return (f"first: {self.race_wins.get('rtds', 0)} stream / {self.race_wins.get('chain', 0)} blocks, "
                f"winner lead median {leads[len(leads) // 2]:.1f}s")

    def buy_gate(self, signal: Signal, now: float, max_age: float) -> Optional[str]:
        """Why a newly detected BUY must not be copied (None = copy), for both detectors.

        pre_entry: traded before the wallet entered the tracked list (tracked_since).
        stale: older than max_age seconds at detection (e.g. backlog while the service was down).
        SELLs always pass: they only ever close positions we already hold.
        """
        if signal.side != "BUY":
            return None
        traded = signal.timestamp.timestamp() if signal.timestamp else now
        whale = self._whale_map.get(str(signal.whale_address).strip().lower())
        since = getattr(whale, "tracked_since", None)
        if since and traded < float(since):
            return "pre_entry"
        if max_age and max_age > 0 and now - traded > max_age:
            return "stale"
        return None
