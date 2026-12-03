from datetime import datetime, timezone
from decimal import Decimal as D, ROUND_DOWN
from types import SimpleNamespace

import store
import venue
from shadow import ShadowClient, STARTING_CASH, seed_bankroll, DEFAULT_DB


def _book(token_id, bid="0.40", ask="0.42", ts=None):
    return SimpleNamespace(
        asset_id=token_id,
        timestamp=ts or datetime.now(timezone.utc),
        tick_size=D("0.01"),
        min_order_size=D("5"),
        bids=[SimpleNamespace(price=D(bid), size=D("100"))],
        asks=[SimpleNamespace(price=D(ask), size=D("100"))],
    )


class FakeMarket:
    def __init__(self):
        self.posted = 0

    def get_order_book(self, token_id=None, asset_id=None, **kwargs):
        return _book(token_id or asset_id)

    def list_markets(self, **kwargs):
        return SimpleNamespace(iter_items=lambda: iter(()))

    def create_market_order(self, **arguments):
        raise AssertionError("shadow must not sign live orders")

    def post_order(self, signed):
        self.posted += 1
        raise AssertionError("shadow must not post live orders")


def test_default_bankroll_is_500():
    assert STARTING_CASH == D("500")
    assert DEFAULT_DB == "advisor.shadow.sqlite"


def test_paper_buy_and_sell_moves_cash_without_touching_live_client(tmp_path):
    conn = store.connect(tmp_path / "shadow.sqlite")
    market = FakeMarket()
    client = ShadowClient(market, connection=conn, starting_cash=STARTING_CASH)
    assert client.cash == D("500")

    placed = venue.submit(
        client,
        side="BUY",
        token_id="tok-a",
        order_type="FAK",
        max_price="0.42",
        amount="5.00",
        max_spend="5.00",
    )
    assert placed["ok"] is True
    assert market.posted == 0
    result = venue.attempt_result(client, placed["order_id"], placed["trade_ids"])
    assert result["terminal"] is True
    assert result["trades"][0]["status"] == "CONFIRMED"
    shares = D(str(result["trades"][0]["shares"]))
    price = D(str(result["trades"][0]["execution_price"]))
    cost = (shares * price).quantize(D("0.01"), rounding=ROUND_DOWN)
    assert client.cash == D("500") - cost

    # Record the fill so a subsequent sell can see the holding.
    now = datetime.now(timezone.utc)
    conn.execute(
        "INSERT INTO buy_fills VALUES (?,?,?,?,?,?,?,?)",
        ("b1", "tok-a", "YES", str(shares), str(price), None, None, now.isoformat()),
    )
    conn.commit()
    sold = venue.submit(
        client,
        side="SELL",
        token_id="tok-a",
        order_type="FAK",
        min_price="0.40",
        shares=str(shares),
    )
    assert sold["ok"] is True
    sold_res = venue.attempt_result(client, sold["order_id"], sold["trade_ids"])
    sell_px = D(str(sold_res["trades"][0]["execution_price"]))
    proceeds = (shares * sell_px).quantize(D("0.01"), rounding=ROUND_DOWN)
    expected = D("500") - cost + proceeds
    assert client.cash == expected
    assert client.get_balance_allowance().balance == str(int(expected * D("1000000")))


def test_seed_bankroll_rebuilds_cash_from_fills(tmp_path):
    conn = store.connect(tmp_path / "shadow.sqlite")
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO buy_fills VALUES (?,?,?,?,?,?,?,?)",
        ("b1", "tok-a", "YES", "10", "0.50", None, None, now),
    )
    conn.commit()
    cash = seed_bankroll(conn, D("500"))
    assert cash == D("495.00")
    client = ShadowClient(FakeMarket(), connection=conn, starting_cash=D("500"))
    assert client.cash == D("495.00")


def test_rejected_when_paper_cash_is_insufficient(tmp_path):
    conn = store.connect(tmp_path / "shadow.sqlite")
    client = ShadowClient(FakeMarket(), connection=conn, starting_cash=D("1.00"))
    placed = venue.submit(
        client,
        side="BUY",
        token_id="tok-a",
        order_type="FAK",
        max_price="0.42",
        amount="5.00",
        max_spend="5.00",
    )
    assert placed["ok"] is False
    assert client.cash == D("1.00")


# --- trade-through fills for resting paper BUYs --------------------------------------------
EXCH = "0xe111180000d2663c0091e4f400237545b87b996b"


def _fill_log(token, side, price, shares, taker="0x" + "ab" * 20, idx=0):
    from copytrade.tracker import ORDER_FILLED_TOPIC
    sh = int(D(shares) * 1_000_000)
    usdc = int(D(shares) * D(price) * 1_000_000)
    maker_amt, taker_amt = (usdc, sh) if side == "BUY" else (sh, usdc)
    words = [0 if side == "BUY" else 1, int(token), maker_amt, taker_amt, 0]
    return {"address": EXCH, "transactionHash": f"0x{idx:064x}", "logIndex": hex(idx),
            "topics": [ORDER_FILLED_TOPIC, "0x" + "11" * 32, "0x" + "0" * 24 + "cd" * 20, "0x" + "0" * 24 + taker[2:]],
            "data": "0x" + "".join(f"{w:064x}" for w in words)}


class BookMarket(FakeMarket):
    def __init__(self, bid, ask, bid_size="100"):
        super().__init__()
        self.bid, self.ask, self.bid_size = bid, ask, bid_size

    def get_order_book(self, token_id=None, asset_id=None, **kwargs):
        book = _book(token_id or asset_id, bid=self.bid, ask=self.ask)
        book.bids[0].size = D(self.bid_size)
        return book


def _resting_client(tmp_path, market, logs, cfg=None, calls=None):
    conn = store.connect(tmp_path / "shadow.sqlite")
    client = ShadowClient(market, connection=conn, starting_cash=STARTING_CASH, fill_cfg=cfg or {})

    blocks = iter(range(1000, 2000, 25))  # ~50 s of Polygon blocks between post and cancel

    def rpc(method, params):
        if calls is not None:
            calls.append(method)
        return hex(next(blocks)) if method == "eth_blockNumber" else logs
    client._rpc = rpc
    import time as _t
    placed = client.post_order({"token_id": "123", "price": "0.41", "size": "5", "order_type": "GTD",
                                "expiration": int(_t.time()) + 3600})
    assert placed.ok and not placed.trade_ids  # ask above the limit: it rests
    return client, placed.order_id


def test_trade_through_shares_queue_rule():
    from shadow import trade_through_shares
    below = [("BUY", D("0.40"), D("3"))]
    lifted = [("SELL", D("0.41"), D("2"))]
    at = [("BUY", D("0.41"), D("60"))]
    assert trade_through_shares(below + lifted, "0.41", "0.40", "0") == D("5")
    assert trade_through_shares(at, "0.41", "0.40", "100") == D("60")   # alone at the top
    assert trade_through_shares(at, "0.41", "0.41", "100") == D("0")    # 100 queued ahead
    assert trade_through_shares(at, "0.41", "0.41", "50") == D("10")
    assert trade_through_shares([("BUY", D("0.42"), D("9")), ("SELL", D("0.43"), D("9"))], "0.41", "0.40", "0") == 0


def test_token_maker_fills_skips_taker_aggregates_and_other_tokens():
    from copytrade.tracker import token_maker_fills
    logs = [_fill_log("123", "BUY", "0.40", "3", idx=1), _fill_log("123", "SELL", "0.40", "4", taker=EXCH, idx=2),
            _fill_log("999", "BUY", "0.40", "7", idx=3), _fill_log("123", "BUY", "0.40", "3", idx=1)]
    fills = token_maker_fills(logs, "123")
    assert [(s, round(p, 2), q) for s, p, q in fills] == [("BUY", D("0.40"), D("3"))]


def test_resting_buy_fills_at_limit_when_sellers_trade_below_it(tmp_path):
    client, oid = _resting_client(tmp_path, BookMarket("0.40", "0.43"), [_fill_log("123", "BUY", "0.40", "6")])
    cancelled = client.cancel_order(order_id=oid)
    assert not cancelled.canceled  # filled before the cancel took effect
    order = client.get_order(order_id=oid)
    assert order.status == "MATCHED" and order.size_matched == D("5")
    trade = client.list_account_trades(id=order.associate_trades[0])
    assert next(trade.iter_items()).price == D("0.41")
    assert client.cash == D("500") - D("2.05")


def test_resting_buy_behind_queue_at_limit_does_not_fill(tmp_path):
    client, oid = _resting_client(tmp_path, BookMarket("0.41", "0.43", bid_size="100"),
                                  [_fill_log("123", "BUY", "0.41", "60")])
    assert client.cancel_order(order_id=oid).canceled == (oid,)
    assert client.cash == D("500")


def test_resting_buy_trade_fills_can_be_disabled(tmp_path):
    calls = []
    client, oid = _resting_client(tmp_path, BookMarket("0.40", "0.43"), [_fill_log("123", "BUY", "0.39", "50")],
                                  cfg={"shadow_trade_fills": False}, calls=calls)
    assert client.cancel_order(order_id=oid).canceled == (oid,)
    assert calls == [] and client.cash == D("500")


def test_trade_fill_check_failure_leaves_order_unfilled(tmp_path):
    client, oid = _resting_client(tmp_path, BookMarket("0.40", "0.43"), [])
    def boom(method, params):
        raise RuntimeError("rpc down")
    client._rpc = boom
    assert client.cancel_order(order_id=oid).canceled == (oid,)
    assert client.cash == D("500")


def test_order_book_retried_once_after_a_dropped_connection_only():
    import httpx
    import pytest
    from polymarket.errors import TransportError
    from shadow import ShadowClient

    class Market:
        def __init__(self, cause):
            self.calls, self.cause = 0, cause

        def get_order_book(self, **kw):
            self.calls += 1
            if self.calls == 1:
                raise TransportError("request failed") from self.cause
            return "book"

    dropped = Market(httpx.RemoteProtocolError("Server disconnected"))
    assert ShadowClient(dropped).get_order_book(token_id="t") == "book" and dropped.calls == 2
    slow = Market(httpx.ConnectTimeout("timed out"))
    with pytest.raises(TransportError):
        ShadowClient(slow).get_order_book(token_id="t")
    assert slow.calls == 1


def test_restart_reapplies_reservation_for_live_orders(tmp_path):
    market = BookMarket("0.40", "0.43")
    client, oid = _resting_client(tmp_path, market, [])
    assert client.cash == D("500") - D("2.05")
    conn = client._connection
    restarted = ShadowClient(market, connection=conn, starting_cash=STARTING_CASH)
    assert restarted.cash == D("500") - D("2.05")
    assert restarted._orders[oid]["status"] == "LIVE"
    assert D(str(restarted._orders[oid]["reserved"])) == D("2.05")
    # Cancel still returns the reservation.
    assert restarted.cancel_order(order_id=oid).canceled == (oid,)
    assert restarted.cash == D("500")


def test_book_read_is_outside_the_ledger_lock_and_each_thread_has_its_own_client(tmp_path):
    import threading
    conn = store.connect(tmp_path / "shadow.sqlite")
    owner, made = FakeMarket(), []

    class LockCheckingMarket(FakeMarket):
        def get_order_book(self, token_id=None, asset_id=None, **kwargs):
            # Another thread must be able to take the ledger lock while this book is read.
            got = []
            t = threading.Thread(target=lambda: got.append(client._lock.acquire(timeout=1) and client._lock.release() is None))
            t.start(); t.join()
            assert got == [True]
            return super().get_order_book(token_id=token_id, asset_id=asset_id, **kwargs)

    def factory():
        made.append(LockCheckingMarket())
        return made[-1]

    client = ShadowClient(owner, connection=conn, starting_cash=STARTING_CASH, market_factory=factory)
    assert client._market is owner
    out = []
    lane = threading.Thread(target=lambda: out.append(venue.submit(
        client, side="BUY", token_id="tok-a", order_type="FAK", max_price="0.42", amount="5.00", max_spend="5.00")))
    lane.start(); lane.join(10)
    assert out and out[0]["ok"] is True
    assert len(made) == 1 and client._market is owner
