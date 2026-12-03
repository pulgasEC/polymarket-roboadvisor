"""Copy lane: GTD mirror limits (venue + honest paper model), expiry, fast-loop guards, SQLite sharing."""
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace as N

import engine
import queries
import store
import venue
from copytrade.executor import execute_copy_buy, get_available_copy_bankroll, manage_copy_orders, copy_position
from copytrade.models import Signal
from copytrade.runner import CopyRunner
from shadow import ShadowClient

UTC = timezone.utc
MIRROR = {"mode": "mirror", "allocation_pct": 0.5, "shares_per_trade": 5.0, "max_spend_per_trade": 5.0,
          "min_shares": 5.0, "mirror_limit_ticks": 1, "mirror_order_ttl_seconds": 45, "skip_live_events": False,
          "reconcile_interval_seconds": 10_000, "data_api_poll_seconds": 10_000, "status_log_seconds": 10_000}


class Market:
    """Public market data whose best ask the test moves."""
    def __init__(self, ask="0.60", bid="0.55"):
        self.ask, self.bid, self.reads = D(ask), D(bid), 0

    def get_order_book(self, token_id=None, asset_id=None, **kwargs):
        self.reads += 1
        return N(asset_id=token_id or asset_id, timestamp=datetime.now(UTC), tick_size=D("0.01"), min_order_size=D("5"),
                 bids=[N(price=self.bid, size=D("100"))], asks=[N(price=self.ask, size=D("100"))])

    def list_markets(self, **kwargs):
        return N(iter_items=lambda: iter(()))


def _signal(token="tok", last="0.55", tx="0xtx", age=1.0):
    now = datetime.now(UTC)
    return Signal(whale_address="0x" + "aa" * 20, whale_name="W", side="BUY", token_id=token, price=D(last),
                  shares=D("100"), tx_hash=tx, timestamp=now - timedelta(seconds=age), source="chain",
                  last_price=D(last), detected_at=now, market_title="M", outcome="Yes")


def _shadow(tmp_path, market, cash="100"):
    conn = store.connect(tmp_path / "lane.sqlite")
    return conn, ShadowClient(market, connection=conn, starting_cash=D(cash))


def test_venue_limit_buy_uses_gtd_reuses_the_book_and_may_rest_below_the_ask():
    seen = {}
    client = N(create_limit_order=lambda **kw: dict(kw, order_type="GTD"),
               post_order=lambda signed: (seen.update(signed), N(ok=True, order_id="o", trade_ids=()))[1],
               get_order_book=lambda **kw: (_ for _ in ()).throw(AssertionError("book must be reused")))
    book = dict(bid=D("0.55"), ask=D("0.60"), tick=D("0.01"), min_size=D("5"))
    exp = int(time.time()) + 300
    out = venue.submit(client, book=book, token_id="t", side="BUY", order_type="GTD", price="0.56", size="5", expiration=exp)
    assert out == dict(ok=True, order_id="o", trade_ids=[])
    assert (seen["price"], seen["size"], seen["expiration"], seen["side"]) == ("0.56", "5.00", exp, "BUY")
    cancelled = N(cancel_order=lambda order_id: N(canceled=(order_id,), not_canceled={}))
    assert venue.cancel(cancelled, "o") is True
    assert venue.cancel(N(cancel_order=lambda order_id: (_ for _ in ()).throw(OSError("down"))), "o") is False


def test_mirror_limit_fills_at_the_ask_when_marketable_with_one_book_read(tmp_path):
    market = Market(ask="0.55")
    conn, client = _shadow(tmp_path, market)
    trade = execute_copy_buy(conn, client, _signal(last="0.55"), MIRROR, datetime.now(UTC))
    assert trade.phase == "recorded" and trade.price_bound == D("0.56") and trade.order_type == "GTD"
    assert queries.holdings(conn, "tok")[0]["average_purchase_price"] == D("0.55")  # paid the ask, not the limit
    assert market.reads == 2  # one decision quote + the paper venue's own fill check
    assert "trade→detect" in trade.reason and "Mirror limit @ 0.56" in trade.reason


def test_paper_limit_rests_fills_only_when_fresh_ask_reaches_it_else_expires_and_frees_the_slot(tmp_path):
    market = Market(ask="0.60")
    conn, client = _shadow(tmp_path, market)
    now = datetime.now(UTC)
    trade = execute_copy_buy(conn, client, _signal(last="0.55"), MIRROR, now)
    assert trade.phase == "pending" and queries.holdings(conn, "tok") == []
    assert copy_position(conn, "tok") is not None
    reserved = (D("5") * D("0.56")).quantize(D("0.01"), rounding=__import__("decimal").ROUND_DOWN)
    assert reserved == D("2.80") and client.cash == D("100") - reserved
    # A resting posted GTD no longer occupies the send slot, but its notional stays reserved
    # until it fills or is cancelled.
    assert manage_copy_orders(conn, client, now + timedelta(seconds=10)) == []  # ask 0.60 > 0.56: still resting
    assert client.cash == D("100") - reserved
    # Past the TTL with no fill: cancelled -> 'expired', reservation released, metadata cleaned.
    done = manage_copy_orders(conn, client, now + timedelta(seconds=46))
    assert [t.phase for t in done] == ["expired"]
    assert store.load_attempts(conn) == [] and copy_position(conn, "tok") is None
    assert not store.is_cooling_down(conn, "tok", now)
    assert client.cash == D("100")
    # A second resting order fills at its limit as soon as a fresh book shows ask <= limit.
    again = execute_copy_buy(conn, client, _signal(last="0.55", tx="0xtx2"), MIRROR, now + timedelta(seconds=400))
    assert again.phase == "pending"
    market.ask = D("0.56")
    done = manage_copy_orders(conn, client, now + timedelta(seconds=401))
    assert [t.phase for t in done] == ["recorded"]
    assert queries.holdings(conn, "tok")[0]["average_purchase_price"] == D("0.56")
    assert client.cash == D("100") - D("2.80")


def test_fast_lane_copies_at_once_while_a_router_buy_is_in_flight(tmp_path):
    market = Market(ask="0.55")
    conn, client = _shadow(tmp_path, market)
    store.save_attempt(conn, engine.Trade("router_tok", budget=D("2"), order_id="r", phase="pending"))
    sig = _signal(token="tok", last="0.55")
    queue = [sig]
    tracker = N(poll_new_signals=lambda include_data_api=True, max_signal_age=None: [queue.pop()] if queue else [],
                seen_signal_ids=set(), whales=[], detector_status=lambda: "ok")
    runner = CopyRunner(tmp_path / "lane.sqlite", client, tracker, MIRROR)
    trades = runner.step(conn, reconcile=False)
    assert [t.phase for t in trades] == ["recorded"] and sig.signal_id in tracker.seen_signal_ids
    assert store.get_state(conn, f"copytrade:signal:{sig.signal_id}") is not None
    # Operator pause is honoured by the lane too.
    store.set_paused(conn, True)
    queue.append(_signal(token="tok2", tx="0xtx3"))
    assert runner.step(conn, reconcile=False) == [] and queries.holdings(conn, "tok2") == []


def test_two_threads_never_both_send_for_the_same_token_but_other_tokens_do_not_wait(tmp_path):
    path = tmp_path / "race.sqlite"
    store.connect(path).close()

    def slow_submit(client, **kw):
        time.sleep(0.05)
        return dict(ok=True, order_id=f"o-{kw['token_id']}-{threading.get_ident()}", trade_ids=[])

    def race(tokens):
        results, start = [], threading.Barrier(len(tokens))

        def worker(token):
            conn = store.connect(path)
            t = engine.Trade(token, budget=D("2"), price_bound=D(".4"), sl_price=D(".2"), tp_price=D(".6"), screening_result="pass")
            start.wait()
            results.append(engine.submit(t, None, conn, submit_order=slow_submit, now=datetime.now(UTC)).phase)
            conn.close()

        threads = [threading.Thread(target=worker, args=(tok,)) for tok in tokens]
        [t.start() for t in threads]
        [t.join(5) for t in threads]
        return sorted(results)

    assert race(("a", "a")) == ["blocked", "pending"]
    assert race(("b", "c")) == ["pending", "pending"]


def test_reconcile_runs_apart_from_the_signal_pass(tmp_path):
    market = Market(ask="0.55")
    conn, client = _shadow(tmp_path, market)
    tracker = N(poll_new_signals=lambda include_data_api=True, max_signal_age=None: [],
                seen_signal_ids=set(), whales=[], detector_status=lambda: "ok")
    runner = CopyRunner(tmp_path / "lane.sqlite", client, tracker, MIRROR)
    runner.step(conn, reconcile=False)
    assert runner._last_reconcile == 0.0          # the fast pass never reconciles
    runner.reconcile(conn)
    assert runner._last_reconcile > 0.0
    assert runner.reconcile(conn) == []           # not due again yet


def test_recovery_does_not_turn_another_threads_in_flight_send_into_uncertain(tmp_path):
    conn = store.connect(tmp_path / "send.sqlite")
    trade = engine.Trade("tok", budget=D("2"), phase="submitting")
    store.save_attempt(conn, trade)
    engine._SENDING.add(trade.attempt_id)
    try:
        engine.tick(conn, None, lambda m: [], [], D("5"), D("0"), datetime.now(UTC))
        assert store.load_attempts(conn)[0]["phase"] == "submitting"
    finally:
        engine._SENDING.discard(trade.attempt_id)


def test_position_sync_never_holds_a_write_lock_during_venue_calls(tmp_path):
    path = tmp_path / "lock.sqlite"
    conn = store.connect(path)
    store.save_fills(conn, engine.Trade(token_id="gone", direction="BUY", order_id="b", phase="confirmed",
                     fills=[{"trade_id": "f", "shares": D("5"), "execution_price": D("0.4"), "executed_at": datetime.now(UTC)}]))
    other = store.connect(path)

    def venue_call(items):
        assert not conn.in_transaction
        with other:  # the copy lane can write while the router talks to the venue
            other.execute("INSERT OR REPLACE INTO runtime_state VALUES ('probe', '1')")
        return N(iter_items=lambda: iter(items))

    client = N(list_positions=lambda: venue_call([]), get_balance_allowance=lambda **k: N(balance="1000000"),
               list_account_trades=lambda **k: venue_call([N(asset_id="gone", side="SELL", price=D("0.5"))]))
    engine.sync_onchain_positions(conn, client)
    assert not conn.in_transaction and queries.holdings(conn, "gone") == []


def _ok_submit(client, **kw):
    return dict(ok=True, order_id=f"o-{kw.get('token_id')}", trade_ids=[])


def test_concurrent_resting_gtd_buys_on_different_tokens(tmp_path):
    market = Market(ask="0.60")
    conn, client = _shadow(tmp_path, market)
    now = datetime.now(UTC)
    first = execute_copy_buy(conn, client, _signal(token="tok_a", last="0.55", tx="0xa"), MIRROR, now)
    second = execute_copy_buy(conn, client, _signal(token="tok_b", last="0.55", tx="0xb"), MIRROR, now)
    assert first.phase == "pending" and second.phase == "pending"
    assert {a["token_id"] for a in store.load_attempts(conn)} == {"tok_a", "tok_b"}
    assert client.cash == D("100") - D("2.80") * 2
    # A router FAK on a third token can also send: only the same token is ever blocked.
    router = engine.Trade("tok_r", budget=D("2"), price_bound=D(".4"), sl_price=D(".2"), tp_price=D(".6"),
                          screening_result="pass")
    assert engine.submit(router, client, conn, submit_order=_ok_submit, now=now).phase == "pending"


def test_same_token_is_still_blocked_while_a_gtd_rests(tmp_path):
    market = Market(ask="0.60")
    conn, client = _shadow(tmp_path, market)
    now = datetime.now(UTC)
    first = execute_copy_buy(conn, client, _signal(token="tok", last="0.55", tx="0xa"), MIRROR, now)
    assert first.phase == "pending"
    assert execute_copy_buy(conn, client, _signal(token="tok", last="0.55", tx="0xb"), MIRROR, now) is None
    again = engine.Trade("tok", budget=D("2"), price_bound=D("0.56"), shares=D("5"),
                         order_type="GTD", expires_at=now + timedelta(seconds=45),
                         screening_result="pass", direction="BUY")
    assert engine.submit(again, client, conn, submit_order=_ok_submit, now=now, require_exits=False).phase == "blocked"
    assert client.cash == D("100") - D("2.80")
    assert len(store.load_attempts(conn)) == 1


def test_bankroll_reservation_prevents_over_commit(tmp_path):
    market = Market(ask="0.60")
    # Whole bankroll is the copy sleeve; 4.00 cash fits one 5 x 0.56 = 2.80 limit, not two.
    tight = dict(MIRROR, allocation_pct=1.0)
    conn, client = _shadow(tmp_path, market, cash="4.00")
    now = datetime.now(UTC)
    first = execute_copy_buy(conn, client, _signal(token="tok_a", last="0.55", tx="0xa"), tight, now)
    assert first is not None and first.phase == "pending" and client.cash == D("1.20")
    assert get_available_copy_bankroll(conn, allocation_pct=D("1.00")) == D("1.20")
    second = execute_copy_buy(conn, client, _signal(token="tok_b", last="0.55", tx="0xb"), tight, now)
    assert second is None
    assert client.cash == D("1.20")
    assert [a["token_id"] for a in store.load_attempts(conn)] == ["tok_a"]


def test_cancel_releases_the_reservation(tmp_path):
    market = Market(ask="0.60")
    conn, client = _shadow(tmp_path, market)
    now = datetime.now(UTC)
    trade = execute_copy_buy(conn, client, _signal(last="0.55"), MIRROR, now)
    assert trade.phase == "pending" and client.cash == D("97.20")
    done = manage_copy_orders(conn, client, now + timedelta(seconds=46))
    assert [t.phase for t in done] == ["expired"]
    assert client.cash == D("100")
    assert store.load_attempts(conn) == []


def test_step_expires_resting_order_before_processing_new_signals(tmp_path):
    """Due expiries run first so the released cash is there when the next BUY is sized; the
    other resting orders are confirmed after the new signals (hot path first)."""
    market = Market(ask="0.60")
    tight = dict(MIRROR, allocation_pct=1.0)
    conn, client = _shadow(tmp_path, market, cash="3.00")
    now = datetime.now(UTC)
    first = execute_copy_buy(conn, client, _signal(token="tok1", last="0.55", tx="0xa"), tight, now)
    assert first is not None and first.phase == "pending" and client.cash == D("0.20")
    sig = _signal(token="tok2", last="0.55", tx="0xb")
    queue = [sig]
    tracker = type("T", (), {})()
    tracker.poll_new_signals = lambda include_data_api=True, max_signal_age=None: [queue.pop()] if queue else []
    tracker.seen_signal_ids = set()
    tracker.whales = []
    tracker.detector_status = lambda: "ok"
    runner = CopyRunner(tmp_path / "lane.sqlite", client, tracker, tight)
    (state,) = store.load_attempts(conn)  # tok1's TTL ran out (real clock: the new order must not)
    store.save_attempt(conn, engine.Trade(**dict(state, expires_at=now - timedelta(seconds=1))))
    trades = runner.step(conn, now=now + timedelta(seconds=1))
    phases = {t.token_id: t.phase for t in trades}
    assert phases.get("tok1") == "expired"
    assert phases.get("tok2") == "pending"
    assert client.cash == D("3.00") - D("2.80")
    assert {a["token_id"] for a in store.load_attempts(conn)} == {"tok2"}
