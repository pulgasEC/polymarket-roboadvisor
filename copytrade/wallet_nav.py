"""Point-in-time NAV of tracked copy wallets, refreshed in the background.

NAV = Data API open-position current_value + on-chain USDC/USDC.e cash. The copy hot path
only reads the cache (get_cached_nav); a missing or non-positive value means "unknown"
and the sizer falls back to the fixed 5-share rule. Fetches never run on the hot path.
"""
from __future__ import annotations

import logging
import threading
import time
from decimal import Decimal
from typing import Callable, Dict, Iterable, List, Optional

from copytrade.tracker import DEFAULT_RPC_ENDPOINTS, POSITIONS_URL, _http_json, rpc_call

logger = logging.getLogger(__name__)
D = Decimal

# Native USDC and bridged USDC.e on Polygon (6 decimals), the collateral whales keep as cash.
_USDC = ("0x3c499c542cef5e3811e1192ce70d8cc03d5c3359", "0x2791bca1f2de4661ed88a30c99a7a9449aa84174")
_BALANCE_OF = "0x70a08231"
_POS_PAGES = 20


def _short(address: str) -> str:
    a = (address or "").strip()
    return f"{a[:6]}…{a[-4:]}" if len(a) >= 10 else a


def positions_value(address: str, http_json=_http_json, max_pages: int = _POS_PAGES) -> Decimal:
    """Sum of current_value (else current_price × current_size) across every OPEN position."""
    total = D(0)
    cursor = None
    base = f"{POSITIONS_URL}?user={address}&status=OPEN&limit=500"
    for _ in range(max(1, int(max_pages))):
        payload = http_json(base + (f"&cursor={cursor}" if cursor else ""), timeout=15)
        page = (payload.get("data") if isinstance(payload, dict) else payload) or []
        for row in page:
            if row.get("current_value") is not None:
                total += D(str(row.get("current_value") or 0))
            else:
                total += D(str(row.get("current_price") or 0)) * D(str(row.get("current_size") or row.get("total_size") or 0))
        cursor = (payload.get("pagination") or {}).get("next_cursor") if isinstance(payload, dict) else None
        if not page or not cursor or not (payload.get("pagination") or {}).get("has_more", True):
            break
    return total


def _eth_balance(token: str, owner: str, endpoints: List[str], rpc=rpc_call) -> Optional[Decimal]:
    owner_hex = (owner or "").strip().lower().removeprefix("0x")
    if len(owner_hex) != 40:
        return None
    data = _BALANCE_OF + owner_hex.zfill(64)
    try:
        raw = rpc(endpoints, "eth_call", [{"to": token, "data": data}, "latest"], timeout=5)
    except Exception as e:
        logger.debug("USDC balance failed for %s: %s", _short(owner), e)
        return None
    try:
        return D(int(raw, 16)) / D(1_000_000)
    except (TypeError, ValueError):
        return None


def onchain_usdc_cash(address: str, endpoints: Optional[List[str]] = None, rpc=rpc_call) -> Optional[Decimal]:
    """USDC + USDC.e of the wallet; None if every RPC call failed (0 is a real empty balance)."""
    urls = list(endpoints or DEFAULT_RPC_ENDPOINTS)
    parts: List[Decimal] = []
    failed = 0
    for token in _USDC:
        bal = _eth_balance(token, address, urls, rpc=rpc)
        if bal is None:
            failed += 1
        else:
            parts.append(bal)
    if failed == len(_USDC):
        return None
    return sum(parts, D(0))


def fetch_wallet_nav(address: str, http_json=_http_json, endpoints: Optional[List[str]] = None,
                     rpc=rpc_call) -> Optional[dict]:
    """Refresh one wallet. Returns None when the positions read fails (cash-only is not enough)."""
    try:
        pos = positions_value(address, http_json=http_json)
    except Exception as e:
        logger.debug("NAV positions failed for %s: %s", _short(address), e)
        return None
    cash = onchain_usdc_cash(address, endpoints=endpoints, rpc=rpc)
    nav = pos + (cash if cash is not None else D(0))
    return dict(nav=nav, positions_value=pos, cash=cash, ts=time.time(),
                cash_missing=cash is None)


class WalletNavCache:
    """Thread-safe per-wallet NAV cache. get() never does I/O."""

    def __init__(self, refresh_seconds: float = 180, http_json=_http_json,
                 endpoints: Optional[List[str]] = None, rpc=rpc_call):
        self.refresh_seconds = float(refresh_seconds)
        self.http_json = http_json
        self.endpoints = list(endpoints or DEFAULT_RPC_ENDPOINTS)
        self.rpc = rpc
        self._lock = threading.Lock()
        self._rows: Dict[str, dict] = {}
        self._thread: Optional[threading.Thread] = None
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._external_stop: Optional[threading.Event] = None
        self._addresses_fn: Optional[Callable[[], Iterable[str]]] = None
        self._pending: set = set()

    def get(self, address: str) -> Optional[Decimal]:
        row = self.snapshot(address)
        if not row:
            return None
        nav = row.get("nav")
        if nav is None or nav <= 0:
            return None
        return D(str(nav))

    def snapshot(self, address: str) -> Optional[dict]:
        key = (address or "").strip().lower()
        with self._lock:
            row = self._rows.get(key)
            return dict(row) if row else None

    def put(self, address: str, row: dict) -> None:
        key = (address or "").strip().lower()
        with self._lock:
            self._rows[key] = dict(row)

    def _wanted(self) -> List[str]:
        addrs = []
        seen = set()
        if self._addresses_fn:
            try:
                raw = list(self._addresses_fn() or [])
            except Exception as e:
                logger.debug("NAV address list failed: %s", e)
                raw = []
        else:
            raw = []
        with self._lock:
            raw = list(raw) + list(self._pending)
        for a in raw:
            key = (a or "").strip().lower()
            if key and key not in seen:
                seen.add(key)
                addrs.append(key)
        return addrs

    def refresh_one(self, address: str) -> Optional[dict]:
        row = fetch_wallet_nav(address, http_json=self.http_json, endpoints=self.endpoints, rpc=self.rpc)
        if row is None:
            return None
        self.put(address, row)
        with self._lock:
            self._pending.discard((address or "").strip().lower())
        return row

    def refresh(self, addresses: Optional[Iterable[str]] = None) -> int:
        ok = 0
        for addr in list(addresses or self._wanted()):
            if self._stopped():
                break
            if self.refresh_one(addr) is not None:
                ok += 1
        return ok

    def prefetch(self, address: str) -> None:
        """Queue a wallet for a background refresh; returns immediately."""
        key = (address or "").strip().lower()
        if not key:
            return
        with self._lock:
            self._pending.add(key)
        self._wake.set()

    def _stopped(self) -> bool:
        return self._stop.is_set() or (self._external_stop is not None and self._external_stop.is_set())

    def start(self, addresses_fn: Optional[Callable[[], Iterable[str]]] = None,
              stop: Optional[threading.Event] = None) -> None:
        self._addresses_fn = addresses_fn
        self._external_stop = stop
        if self._thread and self._thread.is_alive():
            self._wake.set()
            return
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="copytrade-nav")
        self._thread.start()

    def stop(self, timeout: float = 4.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=timeout)

    def _run(self) -> None:
        print("[CopyTrade] wallet NAV cache: background refresh started "
              f"(every {self.refresh_seconds:.0f}s, {len(self._wanted())} wallets)", flush=True)
        while not self._stopped():
            wanted = self._wanted()
            with self._lock:
                have = set(self._rows)
            # Always fetch new wallets now; the rest on the regular cadence.
            first = [a for a in wanted if a not in have]
            rest = [a for a in wanted if a in have]
            n = self.refresh(first + rest)
            if n or first:
                print(f"[CopyTrade] wallet NAV cache: refreshed {n}/{len(wanted)} wallets", flush=True)
            self._wake.clear()
            self._wake.wait(self.refresh_seconds)


_CACHE: Optional[WalletNavCache] = None
_CACHE_LOCK = threading.Lock()


def get_cache() -> WalletNavCache:
    global _CACHE
    with _CACHE_LOCK:
        if _CACHE is None:
            _CACHE = WalletNavCache()
        return _CACHE


def reset_cache(instance: Optional[WalletNavCache] = None) -> WalletNavCache:
    """Tests: replace the process-wide cache. Stops a previous background thread if we own it."""
    global _CACHE
    with _CACHE_LOCK:
        old = _CACHE
        if old is not None and old is not instance:
            try:
                old.stop()
            except Exception:
                pass
        _CACHE = instance if instance is not None else WalletNavCache()
        return _CACHE


def get_cached_nav(address: str) -> Optional[Decimal]:
    """Hot-path read: last cached NAV, or None when unknown. Never fetches."""
    return get_cache().get(address)


def prefetch_if_missing(address: str) -> None:
    """If this wallet has no cached NAV, ask the background thread to fetch it. Never waits."""
    cache = get_cache()
    if cache.get(address) is None:
        cache.prefetch(address)


def start_nav_cache(addresses_fn: Callable[[], Iterable[str]], config: Optional[dict] = None,
                    stop: Optional[threading.Event] = None) -> WalletNavCache:
    cfg = config or {}
    cache = get_cache()
    cache.refresh_seconds = float(cfg.get("nav_refresh_seconds", cache.refresh_seconds or 180))
    cache.endpoints = list(cfg.get("rpc_endpoints") or cache.endpoints or DEFAULT_RPC_ENDPOINTS)
    cache.start(addresses_fn=addresses_fn, stop=stop)
    return cache
