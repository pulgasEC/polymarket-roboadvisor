"""A whale trade is copied at most once, even when the stream repeats it quickly.

Regression for the LIVE NAVI Map 1 case (2026-12-01 12:36 CET): one whale trade
arrived as several rapid signals and the bot sent four orders. allow_adds still
copies a later, distinct wallet trade (no per-market cap).
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace as N

import queries
import store
from copytrade.executor import execute_copy_buy, process_copy_signals
from copytrade.models import Signal, trade_identity
from copytrade.tracker import CopyTradeTracker
from copytrade.models import WhaleTarget
from shadow import ShadowClient

UTC = timezone.utc
WHALE = "0x" + "aa" * 20
CFG = {
    "mode": "mirror",
    "allocation_pct": 1.0,
    "size_mode": "fixed",
    "allow_adds": True,
    "size_cap_frac": 0.10,
    "min_copy_usd": 1.0,
    "shares_per_trade": 5.0,
    "min_shares": 5.0,
    "mirror_limit_ticks": 1,
    "mirror_order_ttl_seconds": 45,
    "skip_live_events": False,
}


class Market:
    def __init__(self, ask="0.39", bid="0.38"):
        self.ask, self.bid, self.reads = D(ask), D(bid), 0

    def get_order_book(self, token_id=None, asset_id=None, **kwargs):
        self.reads += 1
        return N(asset_id=token_id or asset_id, timestamp=datetime.now(UTC), tick_size=D("0.01"),
                 min_order_size=D("5"), bids=[N(price=self.bid, size=D("10000"))],
                 asks=[N(price=self.ask, size=D("10000"))])

    def list_markets(self, **kwargs):
        return N(iter_items=lambda: iter(()))


def _signal(token="88614507", last="0.32", tx="0xnavi1", shares="6460", age=1.0, ts=None, name="W"):
    now = datetime.now(UTC)
    when = ts if ts is not None else now - timedelta(seconds=age)
    px = D(last)
    return Signal(whale_address=WHALE, whale_name=name, side="BUY", token_id=token,
                  price=px, shares=D(shares), tx_hash=tx, timestamp=when,
                  source="rtds", last_price=px, detected_at=now, market_title="Map 1 Winner",
                  outcome="Natus Vincere")


def test_trade_identity_prefers_tx_hash_and_falls_back_to_wallet_token_side_time():
    ts = datetime(2026, 12, 1, 11, 36, 44, tzinfo=UTC)
    with_hash = _signal(tx="0xAbC", ts=ts)
    assert trade_identity(with_hash) == f"0xabc:88614507:BUY"
    assert trade_identity(with_hash) == with_hash.signal_id
    blank = _signal(tx="", ts=ts)
    assert trade_identity(blank) == f"{WHALE}:88614507:BUY:{int(ts.timestamp())}"


def test_rapid_duplicate_signals_for_one_whale_trade_copy_once(tmp_path):
    """NAVI case: four rapid signals for the same whale trade, book is marketable so
    each would fill and free the in-flight slot; only the first must be sent."""
    conn = store.connect(tmp_path / "navi.sqlite")
    client = ShadowClient(Market(ask="0.32", bid="0.31"), connection=conn, starting_cash=D("100"))
    now = datetime.now(UTC)
    ts = now - timedelta(seconds=1)
    results = []
    for i in range(4):
        results.append(execute_copy_buy(conn, client, _signal(tx="0xnavi1", ts=ts), CFG, now + timedelta(seconds=i)))
    sent = [t for t in results if t is not None]
    assert len(sent) == 1 and sent[0].phase == "recorded"
    assert results[1:] == [None, None, None]
    assert queries.holdings(conn, "88614507")[0]["shares"] == D("5")


def test_rapid_duplicates_in_one_batch_copy_once(tmp_path):
    conn = store.connect(tmp_path / "batch.sqlite")
    client = ShadowClient(Market(ask="0.32", bid="0.31"), connection=conn, starting_cash=D("100"))
    now = datetime.now(UTC)
    ts = now - timedelta(seconds=1)
    sigs = [_signal(tx="0xnavi1", ts=ts) for _ in range(4)]
    trades = process_copy_signals(conn, client, sigs, CFG, now)
    copied = [t for t in trades if t is not None and t.phase in ("recorded", "pending", "confirmed")]
    assert len(copied) == 1
    assert queries.holdings(conn, "88614507")[0]["shares"] == D("5")


def test_allow_adds_still_copies_a_later_distinct_trade(tmp_path):
    conn = store.connect(tmp_path / "adds.sqlite")
    client = ShadowClient(Market(ask="0.32", bid="0.31"), connection=conn, starting_cash=D("100"))
    now = datetime.now(UTC)
    first = execute_copy_buy(conn, client, _signal(tx="0xnavi1", ts=now - timedelta(seconds=90)), CFG, now)
    assert first.phase == "recorded"
    held = queries.holdings(conn, "88614507")[0]["shares"]
    second = execute_copy_buy(
        conn, client, _signal(tx="0xnavi2", ts=now - timedelta(seconds=1)), CFG, now + timedelta(seconds=2)
    )
    assert second is not None and second.phase == "recorded"
    assert queries.holdings(conn, "88614507")[0]["shares"] == held + second.shares


def test_missing_hash_uses_wallet_token_side_timestamp(tmp_path):
    conn = store.connect(tmp_path / "nohash.sqlite")
    client = ShadowClient(Market(ask="0.32", bid="0.31"), connection=conn, starting_cash=D("100"))
    now = datetime.now(UTC)
    ts = now - timedelta(seconds=1)
    first = execute_copy_buy(conn, client, _signal(tx="", ts=ts), CFG, now)
    assert first.phase == "recorded"
    assert execute_copy_buy(conn, client, _signal(tx="", ts=ts), CFG, now + timedelta(seconds=1)) is None
    assert queries.holdings(conn, "88614507")[0]["shares"] == D("5")


def test_stream_merges_same_second_fills_with_different_trade_ids():
    whale = "0x" + "ab" * 20
    t = CopyTradeTracker(whales=[WhaleTarget(address=whale, name="W", enabled=True)])
    t._stream_cfg["stream_aggregate_seconds"] = 0.25
    ts = int(datetime.now(UTC).timestamp())

    def msg(tx, price="0.32", size="100"):
        return {"topic": "activity", "type": "trades", "payload": {
            "proxyWallet": whale, "asset": "88614507", "side": "BUY", "price": price, "size": size,
            "transactionHash": tx, "timestamp": ts, "title": "Map 1 Winner", "outcome": "Natus Vincere"}}

    t.handle_stream_message(msg("0x" + "11" * 32, size="3000"), now=100.0)
    t.handle_stream_message(msg("0x" + "22" * 32, size="3460"), now=100.1)
    assert t.flush_stream(now=100.1) == 0          # still inside the aggregation window
    assert t.flush_stream(now=100.3) == 1
    [sig] = t.poll_new_signals(include_data_api=False, max_signal_age=60)
    assert sig.shares == D("6460") and sig.token_id == "88614507"
    # The other trade id must not be emitted later as a second copy.
    assert t.poll_new_signals(include_data_api=False, max_signal_age=60) == []
