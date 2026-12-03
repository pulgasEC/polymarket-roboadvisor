"""Data models for copy-trading signals and whale profiles."""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional


@dataclass(frozen=True)
class WhaleTarget:
    address: str
    name: str
    enabled: bool = True
    # Selection metadata (dynamic leaderboard picks); seeds leave these empty.
    source: str = ""
    win_rate: Optional[float] = None
    pnl: Optional[Decimal] = None
    resolved: int = 0
    roi: Optional[float] = None
    entries_7d: int = 0
    top3_share: Optional[float] = None
    high_price_share: Optional[float] = None
    # Consistency gate (history_months x 30-day windows of settled returns).
    median_monthly: Optional[float] = None
    mean_monthly: Optional[float] = None
    positive_months: Optional[float] = None
    active_months: int = 0
    # Market-maker exclusions: two-sided market share, position entries per week, maker share of fills.
    two_sided_ratio: Optional[float] = None
    buys_per_week: Optional[float] = None
    maker_share: Optional[float] = None
    # UTC epoch seconds when the wallet entered the tracked list: BUYs traded before it are not copied.
    tracked_since: Optional[float] = None

    def normalized_address(self) -> str:
        return self.address.strip().lower()


@dataclass
class Signal:
    whale_address: str
    whale_name: str
    side: str  # 'BUY' or 'SELL'
    token_id: str
    price: Decimal
    shares: Decimal
    tx_hash: str
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    market_title: str = ""
    outcome: str = ""
    source: str = "data_api"  # "chain" (block poller), "data_api" (fallback) or "reconcile"
    # Worst price level the whale's order reached in its tx (BUY: highest, SELL: lowest);
    # None when unknown (Data API fallback), then `price` (the whale's average) is used.
    last_price: Optional[Decimal] = None
    detected_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def signal_id(self) -> str:
        return f"{self.tx_hash.lower()}:{self.token_id}:{self.side.upper()}"


def trade_identity(signal: Signal) -> str:
    """One id for one wallet trade, used so that trade is copied at most once.

    Prefers the source tx hash / trade id when the signal has one (same shape as signal_id).
    If the hash is missing, falls back to wallet + token + side + timestamp (whole seconds)
    so two reports of the same fill still collapse.
    """
    tx = (signal.tx_hash or "").strip().lower()
    if tx:
        return f"{tx}:{signal.token_id}:{signal.side.upper()}"
    wallet = (signal.whale_address or "").strip().lower()
    ts = signal.timestamp
    if ts is not None and getattr(ts, "tzinfo", None) is None:
        ts = ts.replace(tzinfo=timezone.utc)
    epoch = int(ts.timestamp()) if ts is not None else 0
    return f"{wallet}:{signal.token_id}:{signal.side.upper()}:{epoch}"
