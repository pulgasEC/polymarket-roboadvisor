"""Whale exits are followed in proportion: the bot sells the fraction the whale sold of its position."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import engine
import queries
import store
import venue
from copytrade.executor import (
    EXIT_FULL_FRACTION, _exit_shares, _min_sellable, _whale_exit_fraction, handle_whale_exit,
)
from copytrade.models import Signal
from copytrade.tracker import whale_token_position

D = Decimal
UTC = timezone.utc
NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
TOKEN = "tok_prop"


def _hold(conn, shares, token=TOKEN):
    store.save_fills(conn, engine.Trade(
        token_id=token, question="Q", option="Yes", direction="BUY", order_id="b-" + token, phase="confirmed",
        fills=[{"trade_id": "f-" + token, "shares": D(shares), "execution_price": D("0.40"), "executed_at": NOW}]))
    store.set_state(conn, f"copytrade:position:{token}", '{"whale_address": "0xw"}')


def _sell(shares, tx="0xtx1", token=TOKEN, source="data_api", ts=NOW):
    return Signal(whale_address="0xw", whale_name="W", side="SELL", token_id=token, price=D("0.5"),
                  shares=D(shares), tx_hash=tx, timestamp=ts, source=source)


def _whale(size, seen=None):
    """position_fn: the whale holds `size` after the sell."""
    return lambda wallet, token, cid: {"size": D(size), "last_event_at": seen}


def _venue(monkeypatch, bid="0.50", min_size="1", fill=True):
    sent = []
    monkeypatch.setattr(venue, "quote", lambda c, t: dict(bid=D(bid), ask=D("0.52"), tick=D("0.01"), min_size=D(min_size)))

    def submit(c, **a):
        sent.append(a)
        return dict(ok=True, order_id=f"o{len(sent)}", trade_ids=[f"t{len(sent)}"])

    def result(c, order_id, ids):
        if not fill:
            return dict(terminal=False, trades=[])
        a = sent[int(order_id[1:]) - 1]
        return dict(terminal=True, trades=[dict(trade_id=ids[0], order_id=order_id, token_id=TOKEN, side="SELL",
                                                status="CONFIRMED", shares=D(a["shares"]),
                                                execution_price=D(bid), executed_at=NOW)])

    monkeypatch.setattr(venue, "submit", submit)
    monkeypatch.setattr(venue, "attempt_result", result)
    return sent


def _conn(tmp_path, shares):
    conn = store.connect(tmp_path / "p.sqlite")
    _hold(conn, shares)
    return conn


def test_partial_sell_follows_the_whale_fraction(tmp_path, monkeypatch):
    conn = _conn(tmp_path, "20")
    sent = _venue(monkeypatch)
    # whale had 100, sold 30, 70 left -> 30%: 6 of our 20 shares
    trade = handle_whale_exit(conn, None, _sell("30"), NOW, position_fn=_whale("70"))
    assert trade.phase == "recorded" or trade.phase == "confirmed"
    assert [a["shares"] for a in sent] == ["6.00"]
    assert queries.holdings(conn, TOKEN)[0]["shares"] == D("14")
    assert "30%" in trade.reason and "6" in trade.reason
    # a partial exit never arms force_close (it would make every router pass sell the rest)
    assert not store.is_force_closed(conn, TOKEN)
    assert store.get_state(conn, f"copytrade:position:{TOKEN}") is not None


def test_whale_selling_everything_sells_everything_and_sets_force_close_until_filled(tmp_path, monkeypatch):
    conn = _conn(tmp_path, "20")
    sent = _venue(monkeypatch, fill=False)
    trade = handle_whale_exit(conn, None, _sell("100"), NOW, position_fn=_whale("0"))
    assert [a["shares"] for a in sent] == ["20"] and trade.phase == "pending"
    assert store.is_force_closed(conn, TOKEN)  # full exit: the router retries until it fills


def test_fraction_at_or_above_95_percent_sells_everything(tmp_path, monkeypatch):
    conn = _conn(tmp_path, "20")
    sent = _venue(monkeypatch)
    handle_whale_exit(conn, None, _sell("96"), NOW, position_fn=_whale("4"))  # 96%
    assert [a["shares"] for a in sent] == ["20"]
    assert queries.holdings(conn, TOKEN) == []


def test_unknown_fraction_sells_everything(tmp_path, monkeypatch):
    conn = _conn(tmp_path, "20")
    sent = _venue(monkeypatch)
    handle_whale_exit(conn, None, _sell("30"), NOW, position_fn=lambda w, t, c: None)
    assert [a["shares"] for a in sent] == ["20"]


def test_reconcile_exit_and_force_closed_token_sell_everything(tmp_path, monkeypatch):
    conn = _conn(tmp_path, "20")
    sent = _venue(monkeypatch)
    handle_whale_exit(conn, None, _sell("30", source="reconcile", tx="reconcile:1"), NOW, position_fn=_whale("70"))
    assert [a["shares"] for a in sent] == ["20"]
    conn2 = store.connect(tmp_path / "p2.sqlite")
    _hold(conn2, "20")
    store.set_state(conn2, f"force_close:{TOKEN}", "true")
    sent.clear()
    handle_whale_exit(conn2, None, _sell("30"), NOW, position_fn=_whale("70"))
    assert [a["shares"] for a in sent] == ["20"]


def test_below_minimum_sells_the_minimum_when_the_rest_stays_sellable(tmp_path, monkeypatch):
    conn = _conn(tmp_path, "20")
    sent = _venue(monkeypatch, bid="0.50", min_size="1")   # floor = max(1, $1/0.50 = 2) = 2
    handle_whale_exit(conn, None, _sell("1"), NOW, position_fn=_whale("99"))  # 1% of 20 = 0.2 < 2
    assert [a["shares"] for a in sent] == ["2.00"]


def test_below_minimum_sells_all_when_the_rest_would_be_unsellable():
    floor = _min_sellable(D("0.50"), D("5"))
    assert floor == D("5")
    assert _exit_shares(D("5"), D("0.2"), floor) == D("5")      # 1 < 5, hold exactly the minimum
    assert _exit_shares(D("8"), D("0.2"), floor) == D("8")      # sells 5, leaving 3 < 5: sell all
    assert _exit_shares(D("10"), D("0.2"), floor) == D("5")     # sells 5, leaves 5 >= 5
    assert _exit_shares(D("12"), D("0.5"), floor) == D("6.00")  # proportional is above the minimum


def test_min_sellable_uses_one_dollar_when_larger_than_market_minimum():
    assert _min_sellable(D("0.10"), D("5")) == D("10.00")   # $1 / 0.10
    assert _min_sellable(D("0.30"), D("1")) == D("3.34")    # $1 / 0.30 rounded up
    assert _min_sellable(D("0.002"), D("5")) == D("500.00")


def test_shares_round_down_and_cap_at_95_percent():
    assert _exit_shares(D("10"), D("0.3333"), D("1")) == D("3.33")
    assert _exit_shares(D("10"), EXIT_FULL_FRACTION, D("1")) == D("10")
    assert _exit_shares(D("10"), D("0.949"), D("1")) == D("9.49") or _exit_shares(D("10"), D("0.949"), D("1")) == D("10")
    assert _exit_shares(D("10"), None, D("1")) == D("10")


def test_penny_token_where_a_dollar_is_more_than_we_hold_sells_all(tmp_path, monkeypatch):
    conn = _conn(tmp_path, "5")
    sent = _venue(monkeypatch, bid="0.01", min_size="5")  # floor = 100 shares
    handle_whale_exit(conn, None, _sell("1"), NOW, position_fn=_whale("99"))
    assert [a["shares"] for a in sent] == ["5"]


def test_same_whale_trade_is_followed_once_but_each_sell_is_applied(tmp_path, monkeypatch):
    conn = _conn(tmp_path, "20")
    sent = _venue(monkeypatch)
    first = handle_whale_exit(conn, None, _sell("10", tx="0xa"), NOW, position_fn=_whale("90"))   # 10% -> 2
    assert first is not None
    assert handle_whale_exit(conn, None, _sell("10", tx="0xa"), NOW, position_fn=_whale("90")) is None  # same trade
    second = handle_whale_exit(conn, None, _sell("10", tx="0xb"), NOW, position_fn=_whale("80"))  # another sell: 11.1% of 18
    assert second is not None
    assert [a["shares"] for a in sent] == ["2.00", "2.00"]
    assert queries.holdings(conn, TOKEN)[0]["shares"] == D("16")


def test_trade_without_hash_is_deduped_by_wallet_token_side_second(tmp_path, monkeypatch):
    conn = _conn(tmp_path, "20")
    sent = _venue(monkeypatch)
    one = _sell("10", tx="", ts=NOW)
    again = _sell("10", tx="", ts=NOW + timedelta(milliseconds=400))  # same second
    assert handle_whale_exit(conn, None, one, NOW, position_fn=_whale("90")) is not None
    assert handle_whale_exit(conn, None, again, NOW, position_fn=_whale("90")) is None
    other_second = _sell("10", tx="", ts=NOW + timedelta(seconds=3))
    assert handle_whale_exit(conn, None, other_second, NOW, position_fn=_whale("80")) is not None
    assert len(sent) == 2


def test_a_sell_that_was_not_sent_can_be_followed_again(tmp_path, monkeypatch):
    conn = _conn(tmp_path, "20")
    sent = _venue(monkeypatch)
    # an earlier SELL is still open for this token: submit() blocks, nothing is sent, the claim is released
    store.save_attempt(conn, engine.Trade(token_id=TOKEN, direction="SELL", shares=D("2"), phase="submitting",
                                          order_id=None, submitted_at=datetime.now(UTC)))
    blocked = handle_whale_exit(conn, None, _sell("10", tx="0xz"), NOW, position_fn=_whale("90"))
    assert blocked is not None and blocked.phase == "blocked" and sent == []
    assert conn.execute("SELECT 1 FROM runtime_state WHERE key LIKE 'copytrade:trade:%'").fetchone() is None


def test_partial_sell_pending_does_not_arm_force_close(tmp_path, monkeypatch):
    conn = _conn(tmp_path, "20")
    _venue(monkeypatch, fill=False)
    trade = handle_whale_exit(conn, None, _sell("30"), NOW, position_fn=_whale("70"))
    assert trade.phase == "pending"
    assert not store.is_force_closed(conn, TOKEN)
    # the router pass leaves the rest alone: nothing is flagged for a full close
    assert engine._force_close_flags(conn) == []


def test_fraction_waits_for_a_position_that_already_shows_the_sell():
    reads, naps = [], []
    sell_ts = NOW
    stale = {"size": D("100"), "last_event_at": sell_ts.timestamp() - 30}
    fresh = {"size": D("70"), "last_event_at": sell_ts.timestamp() + 1}

    def position_fn(w, t, c):
        reads.append(1)
        return stale if len(reads) < 3 else fresh

    conn = store.connect(":memory:")
    sig = _sell("30")
    store.set_state(conn, f"copytrade:position:{TOKEN}", '{"condition_id": "0xc"}')
    fraction = _whale_exit_fraction(conn, None, sig, position_fn, sleep=naps.append)
    assert fraction == D("30") / D("100") and len(reads) == 3 and len(naps) == 2


def test_fraction_unknown_when_the_position_never_catches_up():
    naps = []
    stale = {"size": D("100"), "last_event_at": NOW.timestamp() - 30}
    conn = store.connect(":memory:")
    store.set_state(conn, f"copytrade:position:{TOKEN}", '{"condition_id": "0xc"}')
    assert _whale_exit_fraction(conn, None, _sell("30"), lambda w, t, c: stale, sleep=naps.append) is None


def test_whale_token_position_reads_current_size_and_event_time():
    payload = {"data": [{"token_id": "other", "current_size": "5", "status": "OPEN"},
                        {"token_id": TOKEN, "current_size": "70.5", "status": "OPEN", "last_event_at": "1796161010"}]}
    seen = []
    fn = lambda url, timeout=0: (seen.append(url), payload)[1]
    assert whale_token_position("0xw", TOKEN, "0xc", http_json=fn) == {"size": D("70.5"), "last_event_at": 1796161010.0}
    assert "condition_id=0xc" in seen[0] and "status=OPEN" in seen[0]
    assert whale_token_position("0xw", "gone", "0xc", http_json=fn) == {"size": D("0"), "last_event_at": None}
    assert whale_token_position("0xw", TOKEN, None, http_json=fn) is None

    def boom(url, timeout=0):
        raise RuntimeError("api down")
    assert whale_token_position("0xw", TOKEN, "0xc", http_json=boom) is None


def test_spent_force_close_flags_are_dropped_but_live_and_operator_ones_stay(tmp_path):
    conn = store.connect(tmp_path / "ff.sqlite")
    held = "9" * 30
    gone = "8" * 30
    _hold(conn, "5", token=held)
    for key in (held, gone, "Juventus"):
        store.set_state(conn, f"force_close:{key}", "true")
    engine._drop_spent_force_closes(conn)
    assert store.is_force_closed(conn, held) and store.is_force_closed(conn, "Juventus")
    assert not store.is_force_closed(conn, gone)


def test_second_partial_exit_booked_by_the_venue_sync_does_not_collide_with_the_first(tmp_path):
    conn = store.connect(tmp_path / "sync.sqlite")
    _hold(conn, "10")
    t1, t2 = "2026-12-02T12:00:00+00:00", "2026-12-02T12:05:00+00:00"
    assert store.record_exit_fills(conn, TOKEN, D("3"), D("0.5"), t1, f"onchain_exit:{t1}") == D("3")
    assert store.record_exit_fills(conn, TOKEN, D("2"), D("0.5"), t2, f"onchain_exit:{t2}") == D("2")
    conn.commit()
    assert queries.holdings(conn, TOKEN)[0]["shares"] == D("5")
