"""Per-market exposure cap (copy_trading.market_cap_frac): adds stop at the cap, a buy that would
cross it is sized down to the room left, and nothing already held is ever sold for it."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import queries
import store
from copytrade import executor
from copytrade.executor import GUARD_SKIPS, execute_copy_buy, market_cap_room, market_exposure
from copytrade.wallet_nav import reset_cache
from shadow import ShadowClient
from tests.test_copy_prop_sizing import PROP, Market, _signal

UTC = timezone.utc
FIXED = dict(PROP, size_mode="fixed", min_order_mode="round_up")


def _groups(**tokens):
    for tok, grp in tokens.items():
        executor._MARKET_GROUPS[tok] = {"cond": grp, "event_id": None, "group": f"c:{grp}"}


def _clear(*tokens):
    for tok in tokens:
        executor._MARKET_GROUPS.pop(tok, None)


def test_room_is_cap_times_equity_minus_exposure_and_never_negative():
    assert market_cap_room(D("100"), D("4"), None) is None
    assert market_cap_room(D("100"), D("4"), 0.10) == D("6.00")
    # live FURIA vs NAVI: $87.76 held on $157.81 equity, 10% cap -> no room (not negative, nothing sold)
    assert market_cap_room(D("157.81"), D("87.76"), 0.10) == D("0.00")


def test_exposure_sums_both_outcomes_of_one_market_only():
    _groups(yes="m1", no="m1", other="m2")
    holdings = [dict(token_id="yes", shares=D("10"), average_purchase_price=D("0.40")),
                dict(token_id="no", shares=D("5"), average_purchase_price=D("0.50")),
                dict(token_id="other", shares=D("100"), average_purchase_price=D("0.50"))]
    group, total = market_exposure(None, "no", holdings)
    assert group == "c:m1" and total == D("6.50")
    _clear("yes", "no", "other")


def test_unknown_market_counts_only_its_own_token():
    class NoMarkets:
        def list_markets(self, **kwargs):
            raise RuntimeError("down")
    holdings = [dict(token_id="a", shares=D("10"), average_purchase_price=D("0.40")),
                dict(token_id="b", shares=D("10"), average_purchase_price=D("0.40"))]
    group, total = market_exposure(NoMarkets(), "a", holdings)
    assert group == "t:a" and total == D("4.0")


def test_adds_stop_at_the_cap_and_nothing_is_sold(tmp_path, capsys):
    reset_cache()
    conn = store.connect(tmp_path / "cap.sqlite")
    client = ShadowClient(Market(ask="0.39", bid="0.38"), connection=conn, starting_cash=D("100"))
    cfg = dict(FIXED, market_cap_frac=0.05)          # $5 of $100 equity; 5 shares at the 0.40 limit = $2
    now = datetime.now(UTC)
    for i in range(2):
        t = execute_copy_buy(conn, client, _signal(tx=f"0x{i}"), cfg, now + timedelta(seconds=2 * i))
        assert t is not None and t.phase == "recorded" and t.budget == D("2.00")   # fills 5 @ 0.39 = $1.95
    before = queries.holdings(conn, "tok")[0]["shares"]
    skips = GUARD_SKIPS["market_cap"]
    # $3.90 held, room $1.10 < the $2 minimum order -> skipped
    assert execute_copy_buy(conn, client, _signal(tx="0x9"), cfg, now + timedelta(seconds=10)) is None
    out = capsys.readouterr().out
    assert "market cap reached" in out and "room $1.10" in out
    assert GUARD_SKIPS["market_cap"] == skips + 1
    assert queries.holdings(conn, "tok")[0]["shares"] == before
    assert not [a for a in store.load_attempts(conn) if a.get("direction") == "SELL"]


def test_a_buy_crossing_the_cap_is_sized_down_to_the_room(tmp_path, capsys):
    cache = reset_cache()
    cache.put("0x" + "aa" * 20, dict(nav=D("1000"), positions_value=D("1000"), cash=D(0), ts=0))
    conn = store.connect(tmp_path / "down.sqlite")
    client = ShadowClient(Market(ask="0.39", bid="0.38"), connection=conn, starting_cash=D("500"))
    cfg = dict(PROP, market_cap_frac=0.05)           # $25 of $500
    now = datetime.now(UTC)
    first = execute_copy_buy(conn, client, _signal(tx="0xa", shares="100", price="0.40"), cfg, now)
    assert first.budget == D("20.00")                # prop $20, under the $25 cap (fills at the 0.39 ask: $19.50)
    second = execute_copy_buy(conn, client, _signal(tx="0xb", shares="100", price="0.40"), cfg, now + timedelta(seconds=2))
    assert second is not None and second.phase == "recorded"
    assert "sized down to the room" in capsys.readouterr().out
    assert second.budget == D("5.50") and second.shares == D("13.75")   # room $25 - $19.50, not $20
    reset_cache()


def test_other_outcome_of_the_same_market_shares_the_cap(tmp_path):
    reset_cache()
    _groups(yes="m1", no="m1")
    conn = store.connect(tmp_path / "both.sqlite")
    client = ShadowClient(Market(ask="0.39", bid="0.38"), connection=conn, starting_cash=D("100"))
    cfg = dict(FIXED, market_cap_frac=0.05, skip_two_sided=False)
    now = datetime.now(UTC)
    assert execute_copy_buy(conn, client, _signal(token="yes", tx="0x1"), cfg, now).budget == D("2.00")
    assert execute_copy_buy(conn, client, _signal(token="no", tx="0x2"), cfg, now + timedelta(seconds=2)).budget == D("2.00")
    assert execute_copy_buy(conn, client, _signal(token="no", tx="0x3"), cfg, now + timedelta(seconds=4)) is None
    _clear("yes", "no")


def test_no_cap_configured_keeps_adding(tmp_path):
    reset_cache()
    conn = store.connect(tmp_path / "nocap.sqlite")
    client = ShadowClient(Market(ask="0.39", bid="0.38"), connection=conn, starting_cash=D("100"))
    now = datetime.now(UTC)
    for i in range(4):
        assert execute_copy_buy(conn, client, _signal(tx=f"0x{i}"), FIXED, now + timedelta(seconds=2 * i)) is not None
    assert queries.holdings(conn, "tok")[0]["shares"] == D("20")
