"""Proportional copy sizing and allow-adds, matching the d1_gtd prop-every backtest."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace as N

import queries
import store
from copytrade.executor import execute_copy_buy
from copytrade.models import Signal
from copytrade.sizing import calculate_copy_order_size, calculate_prop_copy_order_size
from copytrade.wallet_nav import (
    WalletNavCache,
    fetch_wallet_nav,
    get_cached_nav,
    positions_value,
    prefetch_if_missing,
    reset_cache,
)
from shadow import ShadowClient

UTC = timezone.utc
PROP = {
    "mode": "mirror",
    "allocation_pct": 1.0,
    "size_mode": "prop",
    "allow_adds": True,
    "size_cap_frac": 0.10,
    "min_copy_usd": 1.0,
    "shares_per_trade": 5.0,
    "max_spend_per_trade": 5.0,
    "min_shares": 5.0,
    "mirror_limit_ticks": 1,
    "mirror_order_ttl_seconds": 45,
    "skip_live_events": False,
}


def test_prop_size_is_wallet_fraction_of_equity():
    # buy $20 of a $1,000 wallet on $500 equity → $10, 25 shares at 0.40. Under the 10% cap.
    budget, shares, reason = calculate_prop_copy_order_size(
        price_bound=D("0.40"),
        min_order_size=D("5"),
        available_cash=D("500"),
        equity=D("500"),
        buy_usd=D("20"),
        nav=D("1000"),
    )
    assert shares == D("25.00")
    assert budget == D("10.00")
    assert "capped" not in reason
    assert "2.00%" in reason


def test_prop_caps_at_10_percent_of_equity():
    budget, shares, reason = calculate_prop_copy_order_size(
        price_bound=D("0.40"),
        min_order_size=D("5"),
        available_cash=D("500"),
        equity=D("500"),
        buy_usd=D("200"),
        nav=D("1000"),  # 20% raw, capped at 10% = $50 → 125 shares
    )
    assert shares == D("125.00")
    assert budget == D("50.00")
    assert "capped at 10%" in reason


def test_prop_clips_to_free_cash():
    budget, shares, reason = calculate_prop_copy_order_size(
        price_bound=D("0.40"),
        min_order_size=D("5"),
        available_cash=D("8.00"),
        equity=D("500"),
        buy_usd=D("20"),
        nav=D("1000"),  # want $10, only $8 cash
    )
    assert shares == D("20.00")
    assert budget == D("8.00")
    assert "clipped to free cash" in reason


def test_prop_skips_below_min_shares_and_min_usd():
    budget, shares, reason = calculate_prop_copy_order_size(
        price_bound=D("0.40"),
        min_order_size=D("5"),
        available_cash=D("500"),
        equity=D("500"),
        buy_usd=D("1"),
        nav=D("1000"),  # want $0.50 → below $1 and below 5 shares
    )
    assert budget == D("0") and shares == D("0")
    assert "below min" in reason

    budget, shares, reason = calculate_prop_copy_order_size(
        price_bound=D("0.10"),
        min_order_size=D("5"),
        available_cash=D("500"),
        equity=D("500"),
        buy_usd=D("1.6"),
        nav=D("1000"),  # want $0.80, 8 shares, but under $1
    )
    assert budget == D("0") and shares == D("0")
    assert "below min" in reason


def test_prop_round_up_buys_the_venue_minimum_when_cash_allows():
    # Same frac as the skip test: want $0.50 at 0.40 → below 5 shares / $1; round up to 5 shares ($2).
    budget, shares, reason = calculate_prop_copy_order_size(
        price_bound=D("0.40"),
        min_order_size=D("5"),
        available_cash=D("500"),
        equity=D("500"),
        buy_usd=D("1"),
        nav=D("1000"),
        min_order_mode="round_up",
    )
    assert shares == D("5.00")
    assert budget == D("2.00")
    assert "rounded up to min" in reason

    # Cheap shares: 5 x 0.10 = $0.50, so the dollar floor is $1 → 10 shares.
    budget, shares, reason = calculate_prop_copy_order_size(
        price_bound=D("0.10"),
        min_order_size=D("5"),
        available_cash=D("500"),
        equity=D("500"),
        buy_usd=D("1.6"),
        nav=D("1000"),  # want $0.80
        min_order_mode="round_up",
    )
    assert shares == D("10.00")
    assert budget == D("1.00")
    assert "rounded up to min" in reason


def test_prop_round_up_still_skips_when_cash_cannot_pay_the_minimum():
    budget, shares, reason = calculate_prop_copy_order_size(
        price_bound=D("0.40"),
        min_order_size=D("5"),
        available_cash=D("1.00"),  # 5 shares at 0.40 cost $2
        equity=D("500"),
        buy_usd=D("1"),
        nav=D("1000"),
        min_order_mode="round_up",
    )
    assert budget == D("0") and shares == D("0")
    assert "exceeds available cash" in reason


def test_nav_unknown_falls_back_to_fixed_five_shares():
    budget, shares, reason = calculate_prop_copy_order_size(
        price_bound=D("0.25"),
        min_order_size=D("5"),
        available_cash=D("50"),
        equity=D("500"),
        buy_usd=D("20"),
        nav=None,
    )
    assert shares == D("5.00") and budget == D("1.25")
    assert "NAV unknown" in reason and "fallback" in reason

    fixed_b, fixed_s, _ = calculate_copy_order_size(
        price_bound=D("0.25"), min_order_size=D("5"), available_bankroll=D("50"),
        max_spend=D("5.00"), fixed_shares=D("5.00"),
    )
    assert (budget, shares) == (fixed_b, fixed_s)

    budget, shares, reason = calculate_prop_copy_order_size(
        price_bound=D("0.25"),
        min_order_size=D("5"),
        available_cash=D("50"),
        equity=D("500"),
        buy_usd=D("0"),
        nav=D("1000"),
    )
    assert shares == D("5.00") and "wallet buy USDC missing" in reason


def test_equity_at_cost_is_cash_plus_open_lots(tmp_path):
    conn = store.connect(tmp_path / "eq.sqlite")
    conn.execute("INSERT OR REPLACE INTO runtime_state VALUES ('collateral_balance', '300.00')")
    conn.execute(
        "INSERT INTO buy_fills VALUES ('b1', 'tok', 'YES', '100', '0.50', NULL, NULL, '2026-11-30T12:00:00+00:00')"
    )
    assert queries.equity_at_cost(conn) == D("350.00")
    assert queries.open_position_cost(conn) == D("50.00")


def test_nav_cache_get_never_fetches():
    calls = {"n": 0}

    def http(url, timeout=15):
        calls["n"] += 1
        raise AssertionError("hot path must not fetch NAV")

    cache = reset_cache(WalletNavCache(http_json=http, rpc=lambda *a, **k: (_ for _ in ()).throw(AssertionError("rpc"))))
    assert get_cached_nav("0x" + "ab" * 20) is None
    assert calls["n"] == 0
    cache.put("0x" + "ab" * 20, dict(nav=D("1234.50"), positions_value=D("1200"), cash=D("34.50"), ts=0))
    assert get_cached_nav("0x" + "AB" * 20) == D("1234.50")
    assert get_cached_nav("0x" + "cd" * 20) is None
    assert calls["n"] == 0
    reset_cache()


def test_positions_value_sums_current_value_and_fetch_adds_cash():
    pages = [
        {"data": [
            {"current_value": "100.25", "current_price": "0.5", "current_size": "10"},
            {"current_value": "50.00", "current_price": "0.1", "current_size": "100"},
        ], "pagination": {"has_more": False}},
    ]

    def http(url, timeout=15):
        return pages.pop(0)

    def rpc(endpoints, method, params, timeout=5, start=0):
        # 10 USDC and 5 USDC.e (6 decimals)
        data = params[0]["data"]
        assert data.startswith("0x70a08231")
        token = params[0]["to"].lower()
        raw = 10_000_000 if token.endswith("3359") else 5_000_000
        return hex(raw)

    assert positions_value("0x" + "ab" * 20, http_json=http) == D("150.25")
    pages.append({"data": [{"current_value": "100.25"}, {"current_price": "0.50", "current_size": "10"}],
                  "pagination": {"has_more": False}})
    row = fetch_wallet_nav("0x" + "ab" * 20, http_json=http, rpc=rpc)
    # second page used current_value 100.25 + price*size 5 = 105.25, plus 15 cash
    assert row["cash"] == D("15")
    assert row["positions_value"] == D("105.25")
    assert row["nav"] == D("120.25")
    assert row["cash_missing"] is False


def test_prefetch_if_missing_does_not_block_or_fetch():
    calls = {"n": 0}

    def http(url, timeout=15):
        calls["n"] += 1
        return {"data": [], "pagination": {"has_more": False}}

    reset_cache(WalletNavCache(http_json=http, rpc=lambda *a, **k: "0x0"))
    prefetch_if_missing("0x" + "ab" * 20)
    assert calls["n"] == 0  # queued only; no thread started
    reset_cache()


class Market:
    def __init__(self, ask="0.40", bid="0.39"):
        self.ask, self.bid, self.reads = D(ask), D(bid), 0

    def get_order_book(self, token_id=None, asset_id=None, **kwargs):
        self.reads += 1
        return N(asset_id=token_id or asset_id, timestamp=datetime.now(UTC), tick_size=D("0.01"),
                 min_order_size=D("5"), bids=[N(price=self.bid, size=D("10000"))],
                 asks=[N(price=self.ask, size=D("10000"))])

    def list_markets(self, **kwargs):
        return N(iter_items=lambda: iter(()))


def _signal(token="tok", last="0.39", tx="0xtx", shares="100", price=None, age=1.0):
    now = datetime.now(UTC)
    px = D(price if price is not None else last)
    return Signal(whale_address="0x" + "aa" * 20, whale_name="W", side="BUY", token_id=token,
                  price=px, shares=D(shares), tx_hash=tx, timestamp=now - timedelta(seconds=age),
                  source="chain", last_price=D(last), detected_at=now, market_title="M", outcome="Yes")


def test_execute_copy_buy_uses_cached_nav_and_logs_size(tmp_path, capsys):
    cache = reset_cache()
    cache.put("0x" + "aa" * 20, dict(nav=D("1000"), positions_value=D("1000"), cash=D(0), ts=0))
    conn = store.connect(tmp_path / "prop.sqlite")
    client = ShadowClient(Market(ask="0.39", bid="0.38"), connection=conn, starting_cash=D("500"))
    # buy $40 / NAV $1000 * equity $500 = $20, cap $50 → 20 / 0.40 limit = 50 shares
    # limit = 0.39 rounded up + 1 tick = 0.40
    trade = execute_copy_buy(conn, client, _signal(shares="100", price="0.40", last="0.39"), PROP, datetime.now(UTC))
    assert trade is not None and trade.phase in ("recorded", "pending")
    assert trade.shares == D("50.00")
    assert trade.budget == D("20.00")
    log = capsys.readouterr().out
    assert "[CopyTrade] size W" in log
    assert "2.00%" in log or "Prop 50" in log
    reset_cache()


def test_execute_copy_buy_falls_back_when_nav_missing(tmp_path, capsys):
    reset_cache()
    conn = store.connect(tmp_path / "fb.sqlite")
    client = ShadowClient(Market(ask="0.39"), connection=conn, starting_cash=D("500"))
    trade = execute_copy_buy(conn, client, _signal(shares="100", price="0.40", last="0.39"), PROP, datetime.now(UTC))
    assert trade is not None and trade.shares == D("5.00")
    assert "NAV unknown" in capsys.readouterr().out
    reset_cache()


def test_allow_adds_after_fill_same_token(tmp_path):
    cache = reset_cache()
    cache.put("0x" + "aa" * 20, dict(nav=D("1000"), positions_value=D("1000"), cash=D(0), ts=0))
    market = Market(ask="0.39")  # marketable at the 0.40 limit
    conn = store.connect(tmp_path / "adds.sqlite")
    client = ShadowClient(market, connection=conn, starting_cash=D("500"))
    now = datetime.now(UTC)
    first = execute_copy_buy(conn, client, _signal(tx="0xa", shares="100", price="0.40", last="0.39"), PROP, now)
    assert first.phase == "recorded"
    held = queries.holdings(conn, "tok")[0]["shares"]
    second = execute_copy_buy(conn, client, _signal(tx="0xb", shares="100", price="0.40", last="0.39"), PROP,
                              now + timedelta(seconds=2))
    assert second is not None and second.phase == "recorded"
    assert queries.holdings(conn, "tok")[0]["shares"] == held + second.shares
    reset_cache()


def test_allow_adds_false_still_skips_held_token(tmp_path):
    reset_cache()
    market = Market(ask="0.39")
    conn = store.connect(tmp_path / "once.sqlite")
    client = ShadowClient(market, connection=conn, starting_cash=D("500"))
    now = datetime.now(UTC)
    cfg = dict(PROP, allow_adds=False, size_mode="fixed")
    first = execute_copy_buy(conn, client, _signal(tx="0xa", last="0.39"), cfg, now)
    assert first.phase == "recorded"
    assert execute_copy_buy(conn, client, _signal(tx="0xb", last="0.39"), cfg, now + timedelta(seconds=400)) is None
    assert queries.holdings(conn, "tok")[0]["shares"] == D("5")
    reset_cache()


def test_pending_gtd_still_blocks_same_token_when_allow_adds(tmp_path):
    reset_cache()
    market = Market(ask="0.60")  # rests below the 0.40? last 0.39 + tick = 0.40, ask 0.60 so it rests
    conn = store.connect(tmp_path / "pend.sqlite")
    client = ShadowClient(market, connection=conn, starting_cash=D("500"))
    now = datetime.now(UTC)
    first = execute_copy_buy(conn, client, _signal(tx="0xa", last="0.39"), dict(PROP, size_mode="fixed"), now)
    assert first.phase == "pending"
    assert execute_copy_buy(conn, client, _signal(tx="0xb", last="0.39"), dict(PROP, size_mode="fixed"), now) is None
    assert len(store.load_attempts(conn)) == 1
    reset_cache()


def test_burst_window_does_not_block_when_allow_adds(tmp_path):
    reset_cache()
    market = Market(ask="0.39")
    conn = store.connect(tmp_path / "burst.sqlite")
    client = ShadowClient(market, connection=conn, starting_cash=D("500"))
    now = datetime.now(UTC)
    # Simulate a recent last_buy marker; with allow_adds the 300s window must not apply.
    store.set_state(conn, "copytrade:last_buy:tok", (now - timedelta(seconds=60)).isoformat())
    trade = execute_copy_buy(conn, client, _signal(tx="0xa", last="0.39"), dict(PROP, size_mode="fixed"), now)
    assert trade is not None and trade.phase == "recorded"
    reset_cache()



def test_execute_copy_buy_rounds_up_to_min(tmp_path, capsys):
    cache = reset_cache()
    cache.put("0x" + "aa" * 20, dict(nav=D("1000"), positions_value=D("1000"), cash=D(0), ts=0))
    conn = store.connect(tmp_path / "roundup.sqlite")
    client = ShadowClient(Market(ask="0.39", bid="0.38"), connection=conn, starting_cash=D("500"))
    cfg = dict(PROP, min_order_mode="round_up")
    # buy $1 / NAV $1000 * equity $500 = $0.50, below min; limit 0.40 → 5 shares / $2
    trade = execute_copy_buy(conn, client, _signal(shares="2.5", price="0.40", last="0.39"), cfg, datetime.now(UTC))
    assert trade is not None and trade.phase in ("recorded", "pending")
    assert trade.shares == D("5.00")
    assert trade.budget == D("2.00")
    assert "rounded up to min" in capsys.readouterr().out
    reset_cache()


def test_execute_copy_buy_fixed_round_up_meets_one_dollar_floor(tmp_path, capsys):
    reset_cache()
    # last 0.10 + 1 tick → limit 0.11; 5 shares = $0.55 < $1 → 9.10 shares / $1.01
    conn = store.connect(tmp_path / "fixedmin.sqlite")
    client = ShadowClient(Market(ask="0.10", bid="0.09"), connection=conn, starting_cash=D("100"))
    cfg = dict(PROP, size_mode="fixed", min_order_mode="round_up")
    trade = execute_copy_buy(conn, client, _signal(last="0.10"), cfg, datetime.now(UTC))
    assert trade is not None and trade.phase in ("recorded", "pending")
    assert trade.shares == D("9.10")
    assert trade.budget == D("1.01")
    assert "rounded up to min" in capsys.readouterr().out
    reset_cache()
