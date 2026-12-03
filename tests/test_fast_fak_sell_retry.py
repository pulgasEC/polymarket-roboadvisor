"""Live 2026-12-02 13:44 UTC (THEHIGHLIFE): a followed whale exit (FAK SELL at a stale bid) was killed
unmatched, then sat 'pending' for the 60 s fill grace and was re-sent only by the router (65 s, 8c worse).
A FAK SELL the venue shows nothing for is now called unfilled after FAK_SELL_GRACE_SECONDS and the copy lane
re-sends it at a fresh bid; a fill the venue lists late is never sold twice. BUYs keep the 60 s grace."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as N

import queries
import store
import venue
from copytrade.executor import EXIT_RETRY_KEY, EXIT_RETRY_MAX, handle_whale_exit, retry_unfilled_exits
from copytrade.models import Signal
from engine import Trade, confirm

D = Decimal
UTC = timezone.utc
TOKEN = "tok_fast"


def _page(items):
    return N(iter_items=lambda: iter(list(items)))


class Venue:
    """Live-like client: get_order answers null (parse error), no trade is listed unless added, the
    position is what `position` says."""
    def __init__(self, position="20"):
        self.position, self.trades = D(position), []

    def get_order(self, order_id):
        raise ValueError("OpenOrder response did not match expected shape")

    def list_account_trades(self, **kw):
        if "id" in kw:
            return _page(t for t in self.trades if t.id == kw["id"])
        if "asset_id" in kw:
            return _page(t for t in self.trades if t.asset_id == kw["asset_id"])
        return _page([])

    def list_open_orders(self):
        return _page([])

    def list_positions(self):
        return _page([N(token_id=TOKEN, current_size=self.position)] if self.position > 0 else [])


def _hold(conn, shares="20"):
    store.save_fills(conn, Trade(token_id=TOKEN, question="Q", option="Yes", direction="BUY", order_id="b1", phase="confirmed",
                                 fills=[dict(trade_id="f1", shares=D(shares), execution_price=D("0.40"),
                                             executed_at=datetime(2026, 12, 2, 13, 0, tzinfo=UTC))]))
    store.set_state(conn, f"copytrade:position:{TOKEN}", '{"whale_address": "0xw"}')


def _signal(shares="100", tx="0xtx1"):
    return Signal(whale_address="0xw", whale_name="W", side="SELL", token_id=TOKEN, price=D("0.43"),
                  shares=D(shares), tx_hash=tx, timestamp=datetime(2026, 12, 2, 13, 44, 11, tzinfo=UTC), source="data_api")


def _book(monkeypatch, bids):
    """venue.quote answers the next bid of `bids` (the last one repeats); venue.submit records the sends."""
    sent, asked = [], []

    def quote(c, t):
        asked.append(1)
        bid = bids[min(len(asked) - 1, len(bids) - 1)]
        return dict(bid=D(bid), ask=D("0.60"), tick=D("0.01"), min_size=D("1"))

    def submit(c, **a):
        sent.append(a)
        return dict(ok=True, order_id=f"o{len(sent)}", trade_ids=[])

    monkeypatch.setattr(venue, "quote", quote)
    monkeypatch.setattr(venue, "submit", submit)
    return sent


def _age(conn, seconds):
    """Make every open attempt look `seconds` old."""
    for state in store.load_attempts(conn):
        t = Trade(**state)
        t.submitted_at = datetime.now(UTC) - timedelta(seconds=seconds)
        store.save_attempt(conn, t)


def _first_exit(conn, client, monkeypatch, bids=("0.40", "0.35"), signal=None, **kw):
    sent = _book(monkeypatch, list(bids))
    trade = handle_whale_exit(conn, client, signal or _signal(), datetime.now(UTC), position_fn=lambda w, t, c: {"size": D("0"), "last_event_at": None})
    return trade, sent


def test_unlisted_fak_sell_is_unfilled_after_the_short_grace_but_buys_keep_the_long_one():
    conn = store.connect(":memory:")
    _hold(conn)
    client = Venue()

    def pending(direction, order_type, age):
        t = Trade(TOKEN, direction=direction, order_type=order_type, order_id=f"o_{direction}{order_type}{age}", phase="pending",
                  shares=D("20"), budget=D("1"), price_bound=D("0.40"), held_at_submit=D("20"),
                  submitted_at=datetime.now(UTC) - timedelta(seconds=age))
        confirm(t, client, conn)
        return t.phase

    assert pending("SELL", "FAK", 1) == "pending"      # inside the 3 s grace
    assert pending("SELL", "FAK", 4) == "empty"        # no trade, position unchanged: killed unmatched
    assert pending("BUY", "FAK", 10) == "pending"      # buys: unchanged 60 s grace
    assert pending("BUY", "GTD", 10) == "pending"      # resting limit buys: unchanged
    assert pending("BUY", "FAK", 70) == "empty"


def test_unfilled_fak_exit_is_resent_from_the_lane_at_a_fresh_bid_within_seconds(monkeypatch):
    conn = store.connect(":memory:")
    _hold(conn)
    client = Venue()
    trade, sent = _first_exit(conn, client, monkeypatch)
    assert trade.phase == "pending" and [a["min_price"] for a in sent] == ["0.40"]
    assert store.get_state(conn, EXIT_RETRY_KEY + TOKEN)["retries"] == 0

    now = datetime.now(UTC)
    assert retry_unfilled_exits(conn, client, now) == [] and len(sent) == 1  # inside the grace: nothing yet
    _age(conn, 3.5)                                                         # lane pass ~3.5 s after the send
    done = retry_unfilled_exits(conn, client, now)
    assert len(sent) == 2 and sent[1]["min_price"] == "0.35" and sent[1]["shares"] == "20"  # whole holding, fresh bid
    assert [t.phase for t in done] == ["pending"] and "retry 1" in done[0].reason
    assert store.get_state(conn, EXIT_RETRY_KEY + TOKEN)["retries"] == 1
    assert store.is_force_closed(conn, TOKEN)  # the router fallback is still armed


def test_fill_the_venue_lists_late_is_booked_and_never_sold_twice(monkeypatch):
    conn = store.connect(":memory:")
    _hold(conn)
    client = Venue()
    trade, sent = _first_exit(conn, client, monkeypatch)
    _age(conn, 4)
    client.position = D("0")  # the position shrank: the first FAK did fill, only the order listing lags
    done = retry_unfilled_exits(conn, client, datetime.now(UTC))
    assert done == [] and len(sent) == 1
    assert store.get_state(conn, EXIT_RETRY_KEY + TOKEN) is None  # marker cleared
    assert store.get_state(conn, f"attempt:{trade.attempt_id}")["phase"] == "recorded"


def test_fill_found_in_the_trade_list_is_not_resent_either(monkeypatch):
    conn = store.connect(":memory:")
    _hold(conn)
    client = Venue()
    trade, sent = _first_exit(conn, client, monkeypatch)
    _age(conn, 4)
    leg = N(order_id="maker", asset_id=TOKEN, side="BUY", price=D("0.40"), matched_amount=D("20"))
    client.trades.append(N(id="t1", taker_order_id=trade.order_id, asset_id=TOKEN, side="SELL", price=D("0.40"), size=D("20"),
                           status="CONFIRMED", matched_at=datetime.now(UTC), maker_orders=[leg]))
    assert retry_unfilled_exits(conn, client, datetime.now(UTC)) == [] and len(sent) == 1
    assert store.get_state(conn, EXIT_RETRY_KEY + TOKEN) is None


def test_partial_exit_resends_the_same_size_and_gives_up_after_the_limit(monkeypatch):
    conn = store.connect(":memory:")
    _hold(conn, "20")
    client = Venue()
    sent = _book(monkeypatch, ["0.40"])
    # whale sold 30 and keeps 70: 30% of our 20 shares = 6
    handle_whale_exit(conn, client, _signal("30"), datetime.now(UTC), position_fn=lambda w, t, c: {"size": D("70"), "last_event_at": None})
    assert [a["shares"] for a in sent] == ["6.00"] and not store.is_force_closed(conn, TOKEN)
    for _ in range(EXIT_RETRY_MAX + 1):
        _age(conn, 4)
        retry_unfilled_exits(conn, client, datetime.now(UTC))
    assert [a["shares"] for a in sent] == ["6.00"] * (1 + EXIT_RETRY_MAX)  # same size each time, then it stops
    assert store.get_state(conn, EXIT_RETRY_KEY + TOKEN) is None
    assert queries.holdings(conn, TOKEN)[0]["shares"] == D("20")


def test_no_resend_after_the_window_or_without_holdings(monkeypatch):
    conn = store.connect(":memory:")
    _hold(conn)
    client = Venue()
    _, sent = _first_exit(conn, client, monkeypatch)
    _age(conn, 4)
    retry_unfilled_exits(conn, client, datetime.now(UTC) + timedelta(seconds=300))  # far past the window
    assert len(sent) == 1 and store.get_state(conn, EXIT_RETRY_KEY + TOKEN) is None


def test_every_lane_pass_runs_the_exit_retry_after_the_signals(tmp_path, monkeypatch):
    from copytrade.runner import CopyRunner
    conn = store.connect(tmp_path / "r.sqlite")
    order = []
    tracker = N(seen_signal_ids=set(), whales=[], detector_status=lambda: "ok",
                poll_new_signals=lambda include_data_api=True, max_signal_age=None: [N(signal_id="s1")] if not include_data_api else [])
    monkeypatch.setattr("copytrade.runner.process_copy_signals", lambda *a, **k: order.append("signals") or [])
    monkeypatch.setattr("copytrade.runner.retry_unfilled_exits", lambda *a, **k: order.append("retry") or [])
    monkeypatch.setattr("copytrade.runner.manage_copy_orders", lambda *a, **k: [])
    runner = CopyRunner(tmp_path / "r.sqlite", object(), tracker, {"data_api_poll_seconds": 10_000, "status_log_seconds": 10_000})
    runner.step(conn, reconcile=False)
    assert order == ["signals", "retry"]
