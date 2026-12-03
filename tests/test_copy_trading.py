"""Tests for copy-trading module: signal tracking, slippage gate plus, sizing, 50/50 bankroll, and two-way exits."""
import json
import time
from datetime import datetime, timezone
from decimal import Decimal

import engine
import store
import queries
from copytrade.models import Signal, WhaleTarget
from copytrade.sizing import calculate_copy_order_size
from copytrade.slippage import evaluate_slippage_gate
from copytrade.tracker import CopyTradeTracker, ORDER_FILLED_TOPIC, address_topic, decode_order_fills
from copytrade.executor import (
    calculate_copy_exits,
    get_available_copy_bankroll,
    handle_whale_exit,
    execute_copy_buy,
    process_copy_signals,
    event_has_started,
)
from types import SimpleNamespace as N
from datetime import timedelta

D = Decimal
UTC = timezone.utc


def test_whale_target_address_normalization():
    target = WhaleTarget(
        address="  0x3A8aa345d5Db7Ec5138298c8c4F4540259bE7699  ",
        name="TheReturnOfDarthMaul",
    )
    assert target.normalized_address() == "0x3a8aa345d5db7ec5138298c8c4f4540259be7699"


def test_signal_id_uniqueness():
    sig = Signal(
        whale_address="0x3a8aa345d5db7ec5138298c8c4f4540259be7699",
        whale_name="DarthMaul",
        side="BUY",
        token_id="12345",
        price=D("0.30"),
        shares=D("100"),
        tx_hash="0xAbCdEf",
    )
    assert sig.signal_id == "0xabcdef:12345:BUY"


def test_signal_deduplication_and_db_persistence(tmp_path):
    conn = store.connect(tmp_path / "copy.sqlite")
    tracker = CopyTradeTracker(whales=[
        WhaleTarget(address="0x3a8aa345d5db7ec5138298c8c4f4540259be7699", name="DarthMaul")
    ])

    sig = Signal(
        whale_address="0x3a8aa345d5db7ec5138298c8c4f4540259be7699",
        whale_name="DarthMaul",
        side="BUY",
        token_id="tok1",
        price=D("0.25"),
        shares=D("50"),
        tx_hash="0x1111",
    )

    assert sig.signal_id not in tracker.seen_signal_ids
    tracker.mark_signal_processed(conn, sig)
    assert sig.signal_id in tracker.seen_signal_ids

    # New tracker loads seen signals from db
    tracker2 = CopyTradeTracker(whales=tracker.whales)
    tracker2.load_seen_from_db(conn)
    assert sig.signal_id in tracker2.seen_signal_ids


FIXTURE_WHALE = "0x" + "aa" * 20  # anonymised taker wallet of a real Polygon match (block 97074341)


def _fixture_logs():
    from pathlib import Path
    return json.loads((Path(__file__).parent / "fixtures" / "orderfilled_whale_buy_tx.json").read_text())


def test_decode_order_fills_from_real_exchange_tx():
    """Whale market-bought 96.75 shares, hitting 4 resting complement bids at 0.45 (= 0.55 for its token)."""
    whale = WhaleTarget(address=FIXTURE_WHALE, name="W")
    sigs = decode_order_fills(_fixture_logs(), {FIXTURE_WHALE: whale})
    assert len(sigs) == 1
    sig = sigs[0]
    assert (sig.side, sig.source, sig.whale_name) == ("BUY", "chain", "W")
    assert sig.token_id == "86565232797255349249427576252706998174475090083968346754812248857974526665770"
    assert sig.shares == D("96.75") and sig.price == D("0.55") and sig.last_price == D("0.55")
    assert sig.timestamp == datetime(2026, 11, 10, 13, 22, 48, tzinfo=UTC)  # block time, not detection time
    assert sig.signal_id == f"{'0x' + 'ab' * 32}:{sig.token_id}:BUY"  # same id as the Data API trade
    # Unrelated wallets: nothing; removed (reorged) logs are ignored.
    assert decode_order_fills(_fixture_logs(), {"0x" + "cd" * 20: whale}) == []
    assert decode_order_fills([dict(l, removed=True) for l in _fixture_logs()], {FIXTURE_WHALE: whale}) == []


def test_decode_order_fills_reports_worst_walked_level_and_sell_side():
    def fill(maker, taker, side, token, maker_amt, taker_amt, idx):
        words = [side, token, maker_amt, taker_amt, 0, 0, 0]
        return {"topics": [ORDER_FILLED_TOPIC, "0x" + "11" * 32, address_topic(maker), address_topic(taker)],
                "data": "0x" + "".join(f"{w:064x}" for w in words), "transactionHash": "0xT", "logIndex": hex(idx),
                "blockTimestamp": hex(1794316968)}
    w, m1, m2, ex = "0x" + "aa" * 20, "0x" + "01" * 20, "0x" + "02" * 20, "0x" + "e1" * 20
    logs = [
        fill(m1, w, 1, 7, 10_000_000, 6_400_000, 1),   # resting SELL of token 7 @ 0.64
        fill(m2, w, 0, 8, 3_400_000, 10_000_000, 2),   # resting BUY of the complement @ 0.34 -> 0.66
        fill(w, ex, 0, 7, 13_000_000, 20_000_000, 3),  # whale's own BUY: 13 USDC for 20 shares
    ]
    sig = decode_order_fills(logs, {w: WhaleTarget(address=w, name="W")})[0]
    assert (sig.side, sig.token_id, sig.shares, sig.price, sig.last_price) == ("BUY", "7", D("20"), D("0.65"), D("0.66"))
    sell = decode_order_fills([fill(w, ex, 1, 7, 5_000_000, 2_000_000, 4)], {w: WhaleTarget(address=w, name="W")})[0]
    assert (sell.side, sell.shares, sell.price, sell.last_price) == ("SELL", D("5"), D("0.4"), D("0.4"))


def test_block_poller_queries_tracked_wallets_and_dedupes_with_data_api():
    whale = WhaleTarget(address=FIXTURE_WHALE, name="W")
    tracker = CopyTradeTracker(whales=[whale])
    calls = []
    head = {"n": 97074340}

    def rpc(method, params):
        calls.append((method, params))
        if method == "eth_blockNumber":
            return hex(head["n"])
        topics = params[0]["topics"]
        assert params[0]["address"] and topics[0] == ORDER_FILLED_TOPIC
        role = 2 if topics[2] is not None else 3
        wallet = address_topic(FIXTURE_WHALE)
        assert (topics[2] if role == 2 else topics[3]) == [wallet]
        lo, hi = int(params[0]["fromBlock"], 16), int(params[0]["toBlock"], 16)
        return [l for l in _fixture_logs() if l["topics"][0] == ORDER_FILLED_TOPIC and l["topics"][role] == wallet
                and lo <= int(l["blockNumber"], 16) <= hi]

    assert not tracker.detector_healthy  # nothing received yet
    assert tracker.poll_blocks_once(rpc) == 0 and tracker.detector_healthy  # blocks advance, no whale fill
    head["n"] = 97074341
    assert tracker.poll_blocks_once(rpc) == 1
    assert tracker.detector_healthy and tracker.blocks_seen >= 1
    assert tracker.poll_blocks_once(rpc) == 0  # same head: no re-query, no duplicate
    # The Data API fallback reports the same trade later: one signal in total.
    item = {"transaction_hash": "0x" + "AB" * 32, "side": "BUY", "token_id": tracker._chain_signals[0].token_id,
            "price": 0.55, "size": 96.75, "timestamp": 1794316968}
    tracker.fetch_whale_trades_data_api = lambda w, limit=5: [tracker.parse_data_api_trade(item, w)]
    first = tracker.poll_new_signals(max_signal_age=0)  # fixture trade is old; the age gate has its own test
    assert [s.source for s in first] == ["chain"]
    tracker.seen_signal_ids.update(s.signal_id for s in first)
    assert tracker.poll_new_signals(max_signal_age=0) == []


def test_parse_data_api_trade():
    whale = WhaleTarget(address="0x2a69660046d7acc4ab204d7cc5ba78b0776cd2f7", name="UpTheBlues")
    tracker = CopyTradeTracker(whales=[whale])

    raw_item = {
        "proxyWallet": "0x2a69660046d7acc4ab204d7cc5ba78b0776cd2f7",
        "side": "BUY",
        "asset": "987654321",
        "size": 15,
        "price": 0.42,
        "timestamp": 1791624000,
        "title": "Will SpaceX launch Starship?",
        "outcome": "Yes",
        "transactionHash": "0x5555",
    }
    sig = tracker.parse_data_api_trade(raw_item, whale)
    assert sig is not None
    assert sig.side == "BUY"
    assert sig.token_id == "987654321"
    assert sig.price == D("0.42")
    assert sig.shares == D("15")
    assert sig.market_title == "Will SpaceX launch Starship?"
    assert sig.outcome == "Yes"


def test_parse_data_api_v2_trade():
    whale = WhaleTarget(address="0x3a8aa345d5db7ec5138298c8c4f4540259be7699", name="TheReturnOfDarthMaul")
    tracker = CopyTradeTracker(whales=[whale])

    raw_v2_item = {
        "proxy_wallet": "0x3a8aa345d5db7ec5138298c8c4f4540259be7699",
        "side": "BUY",
        "token_id": "6302359956133594764084277082169634158291609371270652093164054687145970756151",
        "condition_id": "0x998bc71817b2d76921d1999ce0f3431cfd5945583667a371280ca2b430b0c06e",
        "size": 5000.0,
        "price": 0.28,
        "timestamp": 1792425599,
        "title": "2026 Balance of Power: R Senate, D House",
        "outcome": "Yes",
        "transaction_hash": "0xaa3a9a592411a6a8295f2ea8153ccdd1555eeed9279666eb996be756212a12a6",
    }
    sig = tracker.parse_data_api_trade(raw_v2_item, whale)
    assert sig is not None
    assert sig.side == "BUY"
    assert sig.token_id == "6302359956133594764084277082169634158291609371270652093164054687145970756151"
    assert sig.price == D("0.28")
    assert sig.shares == D("5000")
    assert sig.tx_hash == "0xaa3a9a592411a6a8295f2ea8153ccdd1555eeed9279666eb996be756212a12a6"
    assert sig.market_title == "2026 Balance of Power: R Senate, D House"
    assert sig.outcome == "Yes"


def test_fetch_whale_trades_data_api_v2_envelope(monkeypatch):
    import copytrade.tracker as tracker_module

    whale = WhaleTarget(address="0x3a8aa345d5db7ec5138298c8c4f4540259be7699", name="TheReturnOfDarthMaul")
    tracker = CopyTradeTracker(whales=[whale])

    captured_url = []

    class MockResponse:
        status_code, reason_phrase, headers = 200, "OK", {}

        def __init__(self, payload):
            self._payload = payload

        def json(self):
            return self._payload

    class MockClient:  # the shared keep-alive pool behind _http_json
        def get(self, url, timeout=None):
            return mock_get(url)

    def mock_get(url):
        captured_url.append(url)
        v2_payload = {
            "data": [
                {
                    "proxy_wallet": "0x3a8aa345d5db7ec5138298c8c4f4540259be7699",
                    "side": "BUY",
                    "token_id": "tok_v2_123",
                    "condition_id": "0xcond123",
                    "size": 100.0,
                    "price": 0.35,
                    "timestamp": 1792425600,
                    "title": "Will AI pass Turing Test?",
                    "outcome": "Yes",
                    "transaction_hash": "0xtx123",
                }
            ],
            "pagination": {
                "limit": 10,
                "offset": 0,
                "has_more": False,
                "next_cursor": None,
            },
        }
        return MockResponse(v2_payload)

    monkeypatch.setattr(tracker_module, "_http_client", lambda: MockClient())

    signals = tracker.fetch_whale_trades_data_api(whale, limit=5)
    assert len(signals) == 1
    assert captured_url[0] == "https://data-api.polymarket.com/v2/trades?user=0x3a8aa345d5db7ec5138298c8c4f4540259be7699&limit=5"
    assert signals[0].token_id == "tok_v2_123"
    assert signals[0].side == "BUY"
    assert signals[0].shares == D("100")
    assert signals[0].price == D("0.35")
    assert signals[0].tx_hash == "0xtx123"


def test_slippage_gate_plus_evaluation():
    whale_price = D("0.30")
    tick = D("0.01")
    max_slippage_ticks = 2  # max acceptable = 0.30 + 0.02 = 0.32

    # Exactly at whale price -> PASS
    ok, bound, reason = evaluate_slippage_gate(whale_price, D("0.30"), tick, max_slippage_ticks)
    assert ok is True
    assert bound == D("0.30")

    # Lower ask (better entry) -> PASS
    ok, bound, reason = evaluate_slippage_gate(whale_price, D("0.28"), tick, max_slippage_ticks)
    assert ok is True
    assert bound == D("0.28")

    # Within tolerance (+2 ticks) -> PASS
    ok, bound, reason = evaluate_slippage_gate(whale_price, D("0.32"), tick, max_slippage_ticks)
    assert ok is True
    assert bound == D("0.32")

    # Above tolerance (+3 ticks) -> FAIL
    ok, bound, reason = evaluate_slippage_gate(whale_price, D("0.33"), tick, max_slippage_ticks)
    assert ok is False
    assert bound == D("0")
    assert "exceeds max acceptable" in reason

    # Invalid non-finite or out-of-range prices -> FAIL closed
    ok, _, _ = evaluate_slippage_gate(D("0"), D("0.30"), tick)
    assert ok is False
    ok, _, _ = evaluate_slippage_gate(D("0.30"), D("1.00"), tick)
    assert ok is False


def test_evaluate_slippage_gate_spread_and_falling_knife_volatility_protections():
    whale_price = D("0.57")
    tick = D("0.01")

    # Calm market: ask 0.58, bid 0.56 (spread 2 ticks <= 3 max, bid drift 1 tick <= 2 max) -> PASS
    ok, bound, reason = evaluate_slippage_gate(
        whale_price=whale_price,
        current_ask=D("0.58"),
        tick_size=tick,
        max_slippage_ticks=2,
        current_bid=D("0.56"),
        max_spread_ticks=3,
        max_downside_drift_ticks=2,
    )
    assert ok is True
    assert bound == D("0.58")

    # Whiplash spread: ask 0.58, bid 0.50 (spread 8 ticks > 3 max) -> FAIL
    ok, bound, reason = evaluate_slippage_gate(
        whale_price=whale_price,
        current_ask=D("0.58"),
        tick_size=tick,
        max_slippage_ticks=2,
        current_bid=D("0.50"),
        max_spread_ticks=3,
        max_downside_drift_ticks=10,
    )
    assert ok is False
    assert "Whiplash spread" in reason

    # Falling knife: ask 0.57, bid 0.45 (bid 12 ticks below whale 0.57 > 2 max) -> FAIL
    ok, bound, reason = evaluate_slippage_gate(
        whale_price=whale_price,
        current_ask=D("0.57"),
        tick_size=tick,
        max_slippage_ticks=2,
        current_bid=D("0.45"),
        max_spread_ticks=15,
        max_downside_drift_ticks=2,
    )
    assert ok is False
    assert "Falling knife" in reason

    # Zero bid liquidity -> FAIL
    ok, _, reason = evaluate_slippage_gate(
        whale_price=whale_price,
        current_ask=D("0.57"),
        tick_size=tick,
        current_bid=D("0.00"),
    )
    assert ok is False
    assert "zero liquidity" in reason



def test_order_sizing_satisfies_min_5_shares_and_max_5_usd():
    # Scenario 1: Standard price 0.25, bankroll $50
    # Fixed entrance of exactly 5 shares costs $1.25. Never scales to 20 shares.
    budget, shares, reason = calculate_copy_order_size(
        price_bound=D("0.25"),
        min_order_size=D("1"),
        available_bankroll=D("50.00"),
        max_spend=D("5.00"),
        fixed_shares=D("5.00"),
    )
    assert shares == D("5.00")
    assert budget == D("1.25")
    assert budget <= D("5.00")

    # Scenario 2: High price 0.80, bankroll $10
    # Exactly 5 shares cost $4.00 <= $5.00 spend.
    budget, shares, reason = calculate_copy_order_size(
        price_bound=D("0.80"),
        min_order_size=D("5"),
        available_bankroll=D("10.00"),
        max_spend=D("5.00"),
    )
    assert shares == D("5.00")
    assert budget == D("4.00")
    assert budget <= D("5.00")

    # Scenario 3: Bankroll too small to afford 5 shares ($0.80 * 5 = $4.00 > $3.00)
    budget, shares, reason = calculate_copy_order_size(
        price_bound=D("0.80"),
        min_order_size=D("5"),
        available_bankroll=D("3.00"),
        max_spend=D("5.00"),
    )
    assert budget == D("0")
    assert shares == D("0")
    assert "exceeds available bankroll" in reason

    # Scenario 4: Venue enforces min_size = 10, exceeds fixed copy size 5 -> rejected
    budget, shares, reason = calculate_copy_order_size(
        price_bound=D("0.60"),
        min_order_size=D("10"),
        available_bankroll=D("50.00"),
        max_spend=D("5.00"),
    )
    assert budget == D("0")
    assert shares == D("0")
    assert "exceeds fixed copy size" in reason


def test_fixed_round_up_raises_to_one_dollar_when_five_shares_are_cheap():
    # 5 shares at 0.10 = $0.50, below the $1 floor → 10 shares / $1.00
    budget, shares, reason = calculate_copy_order_size(
        price_bound=D("0.10"),
        min_order_size=D("5"),
        available_bankroll=D("100.00"),
        max_spend=D("5.00"),
        fixed_shares=D("5.00"),
        min_usd=D("1.00"),
        min_order_mode="round_up",
    )
    assert shares == D("10.00")
    assert budget == D("1.00")
    assert "rounded up to min" in reason

    # Already at/above $1: 5 shares at 0.50 = $2.50, unchanged
    budget, shares, reason = calculate_copy_order_size(
        price_bound=D("0.50"),
        min_order_size=D("5"),
        available_bankroll=D("100.00"),
        max_spend=D("5.00"),
        fixed_shares=D("5.00"),
        min_usd=D("1.00"),
        min_order_mode="round_up",
    )
    assert shares == D("5.00") and budget == D("2.50")
    assert "rounded up" not in reason


def test_fixed_round_up_skips_when_cash_cannot_pay_the_minimum():
    budget, shares, reason = calculate_copy_order_size(
        price_bound=D("0.10"),
        min_order_size=D("5"),
        available_bankroll=D("0.75"),
        max_spend=D("5.00"),
        fixed_shares=D("5.00"),
        min_usd=D("1.00"),
        min_order_mode="round_up",
    )
    assert budget == D("0") and shares == D("0")
    assert "exceeds available bankroll" in reason


def test_fixed_skip_mode_keeps_exactly_five_shares_below_one_dollar():
    # Historical fixed path: no $1 floor unless round_up is on
    budget, shares, reason = calculate_copy_order_size(
        price_bound=D("0.10"),
        min_order_size=D("5"),
        available_bankroll=D("100.00"),
        max_spend=D("5.00"),
        fixed_shares=D("5.00"),
        min_usd=D("1.00"),
        min_order_mode="skip",
    )
    assert shares == D("5.00") and budget == D("0.50")


def test_bankroll_50_50_split(tmp_path):
    conn = store.connect(tmp_path / "split.sqlite")
    conn.execute("INSERT OR REPLACE INTO runtime_state VALUES ('collateral_balance', '200.00')")

    copy_cash = get_available_copy_bankroll(conn, allocation_pct=D("0.50"))
    assert copy_cash == D("100.00")


def test_capital_split_80_20_counts_open_positions_per_sleeve(tmp_path):
    import queries
    conn = store.connect(tmp_path / "split80.sqlite")
    # $500 capital: $300 cash, $150 in copy positions, $50 in a router position (one partly sold)
    conn.execute("INSERT OR REPLACE INTO runtime_state VALUES ('collateral_balance', '300.00')")
    fills = [("b1", "tok_copy1", "100", "1.00"), ("b2", "tok_copy2", "100", "0.50"), ("b3", "tok_router", "200", "0.50")]
    for fid, tok, shares, price in fills:
        conn.execute("INSERT INTO buy_fills VALUES (?, ?, 'YES', ?, ?, NULL, NULL, '2026-11-13T20:00:00+00:00')", (fid, tok, shares, price))
    conn.execute("INSERT INTO sell_fills (sell_fill_id, buy_fill_id, token_id, shares, execution_price, executed_at) "
                 "VALUES ('s1', 'b3', 'tok_router', '100', '0.60', '2026-11-13T20:30:00+00:00')")
    for tok in ("tok_copy1", "tok_copy2"):
        store.set_state(conn, f"copytrade:position:{tok}", json.dumps({"whale": "W"}))
    conn.commit()

    assert get_available_copy_bankroll(conn, allocation_pct=D("0.80")) == D("250.00")  # 0.8*500 - 150
    assert queries.sleeve_headroom(conn, D("300"), D("0.20"), copy_sleeve=False) == D("50")  # 0.2*500 - 50
    # A sleeve over its share gets nothing; neither sleeve can exceed the cash itself.
    assert queries.sleeve_headroom(conn, D("300"), D("0.05"), copy_sleeve=False) == D("0")
    assert queries.sleeve_headroom(conn, D("300"), D("1.00"), copy_sleeve=True) == D("300")
    # 100% copy / 0% router: all free cash is for copy; the router cannot open anything new.
    assert get_available_copy_bankroll(conn, allocation_pct=D("1.00")) == D("300.00")
    assert queries.sleeve_headroom(conn, D("300"), D("0"), copy_sleeve=False) == D("0")
    store.set_state(conn, "collateral_balance", D("300.00"))  # store's Decimal encoding
    assert queries.collateral_cash(conn) == D("300.00")

    # When copy_trading_enabled is true, engine.tick autonomous branch also gets 50%
    store.set_state(conn, "copy_trading_enabled", True)
    assert store.get_state(conn, "copy_trading_enabled") is True

def test_copy_bankroll_counts_resting_gtd_notional(tmp_path):
    """A resting copy limit reduces copy headroom by its notional, even before it fills."""
    import queries
    from datetime import datetime, timedelta, timezone
    from engine import Trade
    conn = store.connect(tmp_path / "resting_split.sqlite")
    conn.execute("INSERT OR REPLACE INTO runtime_state VALUES ('collateral_balance', '300.00')")
    conn.commit()
    assert get_available_copy_bankroll(conn, allocation_pct=D("0.80")) == D("240.00")
    store.save_attempt(conn, Trade(
        token_id="tok_rest", direction="BUY", order_type="GTD", shares=D("5"), price_bound=D("0.40"),
        budget=D("2.00"), phase="pending", order_id="shadow-ord-1",
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=45), screening_result="pass",
    ))
    # 5 x 0.40 = 2.00 reserved. Cash is not yet net of it (live-style collateral), so
    # capital = 302, copy headroom = 0.8*302 - 2 = 239.60.
    assert queries.attempt_buy_notional(store.load_attempts(conn)[0]) == D("2.00")
    assert get_available_copy_bankroll(conn, allocation_pct=D("0.80")) == D("239.60")
    assert queries.sleeve_headroom(conn, D("300"), D("0.20"), copy_sleeve=False) == D("60.40")



def test_autonomous_tp_sl_calculation():
    entry = D("0.40")
    tick = D("0.01")
    sl, tp = calculate_copy_exits(entry, tick, tp_ratio=D("0.25"), sl_ratio=D("0.15"))
    # TP = floor(0.40 * 1.25) = 0.50
    # SL = floor(0.40 * 0.85) = 0.34
    assert tp == D("0.50")
    assert sl == D("0.34")
    assert D("0") < sl < entry < tp < D("1")


def test_two_way_exit_whale_exits_first_triggers_immediate_follower_sell(tmp_path, monkeypatch):
    """If the target whale sells before autonomous TP/SL is hit, bot immediately follows whale out."""
    conn = store.connect(tmp_path / "whale_exit.sqlite")
    now = datetime(2026, 10, 10, 12, 0, 0, tzinfo=UTC)

    # Setup an active copy-trade position
    buy_trade = engine.Trade(
        token_id="tok_whale",
        question="Market Question",
        option="Yes",
        direction="BUY",
        order_id="order_buy_1",
        phase="confirmed",
        sl_price=D("0.25"),
        tp_price=D("0.45"),
        fills=[{
            "trade_id": "f1",
            "shares": D("10"),
            "execution_price": D("0.35"),
            "executed_at": now,
        }],
    )
    store.save_fills(conn, buy_trade)
    assert queries.holdings(conn, "tok_whale")[0]["shares"] == D("10")

    # Current market bid is 0.36 (between SL 0.25 and TP 0.45, neither target hit)
    fake_client = object()
    import venue
    monkeypatch.setattr(venue, "quote", lambda c, t: dict(bid=D("0.36"), ask=D("0.37"), tick=D("0.01"), min_size=D("1")))
    submitted_orders = []
    monkeypatch.setattr(venue, "submit", lambda c, **args: (submitted_orders.append(args), dict(ok=True, order_id="exit_order", trade_ids=["exit_fill"]))[1])
    monkeypatch.setattr(venue, "attempt_result", lambda c, o, ids: dict(
        terminal=True,
        trades=[dict(
            trade_id="exit_fill",
            order_id=o,
            token_id="tok_whale",
            side="SELL",
            status="CONFIRMED",
            shares="10",
            execution_price="0.36",
            executed_at=now,
        )]
    ))

    # Whale sells!
    whale_sell_signal = Signal(
        whale_address="0x3a8aa345d5db7ec5138298c8c4f4540259be7699",
        whale_name="TheReturnOfDarthMaul",
        side="SELL",
        token_id="tok_whale",
        price=D("0.36"),
        shares=D("100"),
        tx_hash="0xwhale_sell_tx",
        timestamp=now,
    )

    exit_trade = handle_whale_exit(conn, fake_client, whale_sell_signal, now)
    assert exit_trade is not None
    assert exit_trade.direction == "SELL"
    assert exit_trade.phase == "recorded"
    assert queries.holdings(conn, "tok_whale") == []


def test_two_way_exit_autonomous_tp_triggers_first(tmp_path, monkeypatch):
    """If market bid rises to TP price before whale sells, autonomous TP exit executes."""
    conn = store.connect(tmp_path / "tp_exit.sqlite")
    now = datetime(2026, 10, 10, 12, 0, 0, tzinfo=UTC)

    buy_trade = engine.Trade(
        token_id="tok_tp",
        question="Market Question",
        option="Yes",
        direction="BUY",
        order_id="order_buy_2",
        phase="confirmed",
        sl_price=D("0.25"),
        tp_price=D("0.45"),
        fills=[{
            "trade_id": "f2",
            "shares": D("10"),
            "execution_price": D("0.35"),
            "executed_at": now,
        }],
    )
    store.save_fills(conn, buy_trade)

    # Market bid hits 0.46 >= TP 0.45
    fake_client = object()
    import venue
    monkeypatch.setattr(venue, "quote", lambda c, t: dict(bid=D("0.46"), ask=D("0.47"), tick=D("0.01"), min_size=D("1")))
    monkeypatch.setattr(venue, "submit", lambda c, **args: dict(ok=True, order_id="tp_order", trade_ids=["tp_fill"]))
    monkeypatch.setattr(venue, "attempt_result", lambda c, o, ids: dict(
        terminal=True,
        trades=[dict(
            trade_id="tp_fill",
            order_id=o,
            token_id="tok_tp",
            side="SELL",
            status="CONFIRMED",
            shares="10",
            execution_price="0.46",
            executed_at=now,
        )]
    ))

    # Engine tick executes exit
    attempts = engine.tick(conn, fake_client, lambda m: [0.5, 0.5], [], D("5"), D("100"), now)
    assert any(t.direction == "SELL" and t.token_id == "tok_tp" for t in attempts)
    assert queries.holdings(conn, "tok_tp") == []


def test_execute_copy_buy_flow_with_slippage_gate_and_sizing(tmp_path, monkeypatch):
    conn = store.connect(tmp_path / "copy_buy.sqlite")
    now = datetime(2026, 10, 10, 12, 0, 0, tzinfo=UTC)
    conn.execute("INSERT OR REPLACE INTO runtime_state VALUES ('collateral_balance', '100.00')")

    whale_buy_signal = Signal(
        whale_address="0x3a8aa345d5db7ec5138298c8c4f4540259be7699",
        whale_name="TheReturnOfDarthMaul",
        side="BUY",
        token_id="tok_new",
        price=D("0.30"),
        shares=D("500"),
        tx_hash="0xbuy_tx",
        market_title="US Midterms 2026",
        outcome="Yes",
    )

    fake_client = object()
    import venue
    # Ask 0.31 (slippage 1 tick <= 2 max allowed)
    monkeypatch.setattr(venue, "quote", lambda c, t: dict(bid=D("0.30"), ask=D("0.31"), tick=D("0.01"), min_size=D("5")))
    monkeypatch.setattr(venue, "submit", lambda c, **args: dict(ok=True, order_id="ord_copy_buy", trade_ids=["f_copy"]))
    monkeypatch.setattr(venue, "attempt_result", lambda c, o, ids: dict(
        terminal=True,
        trades=[dict(
            trade_id="f_copy",
            order_id=o,
            token_id="tok_new",
            side="BUY",
            status="CONFIRMED",
            shares="5",
            execution_price="0.31",
            executed_at=now,
        )]
    ))

    config = {
        "allocation_pct": 0.50,
        "shares_per_trade": 5.0,
        "max_spend_per_trade": 5.0,
        "min_shares": 5.0,
        "max_slippage_ticks": 2,
        "take_profit_ratio": 0.25,
        "stop_loss_ratio": 0.15,
    }

    trade = execute_copy_buy(conn, fake_client, whale_buy_signal, config, now)
    assert trade is not None
    assert trade.phase == "recorded"
    assert trade.shares == D("5")
    assert trade.budget == D("1.55")  # 5 * 0.31
    assert queries.holdings(conn, "tok_new")[0]["shares"] == D("5")

    # Stored copytrade metadata exists
    pos_meta = store.get_state(conn, "copytrade:position:tok_new")
    assert pos_meta is not None
    assert "TheReturnOfDarthMaul" in pos_meta


def test_process_copy_signals_batch(tmp_path, monkeypatch):
    conn = store.connect(tmp_path / "batch.sqlite")
    now = datetime(2026, 10, 10, 12, 0, 0, tzinfo=UTC)
    conn.execute("INSERT OR REPLACE INTO runtime_state VALUES ('collateral_balance', '100.00')")

    signals = [
        Signal(
            whale_address="0x3a8aa345d5db7ec5138298c8c4f4540259be7699",
            whale_name="TheReturnOfDarthMaul",
            side="BUY",
            token_id="tok_batch_1",
            price=D("0.25"),
            shares=D("100"),
            tx_hash="0xb1",
        ),
        Signal(
            whale_address="0x2a69660046d7acc4ab204d7cc5ba78b0776cd2f7",
            whale_name="UpTheBlues",
            side="SELL",
            token_id="tok_non_held",
            price=D("0.40"),
            shares=D("50"),
            tx_hash="0xb2",
        ),
    ]

    fake_client = object()
    import venue
    monkeypatch.setattr(venue, "quote", lambda c, t: dict(bid=D("0.24"), ask=D("0.25"), tick=D("0.01"), min_size=D("5")))
    monkeypatch.setattr(venue, "submit", lambda c, **args: dict(ok=True, order_id="ord_batch", trade_ids=["f_batch"]))
    monkeypatch.setattr(venue, "attempt_result", lambda c, o, ids: dict(
        terminal=True,
        trades=[dict(
            trade_id="f_batch",
            order_id=o,
            token_id="tok_batch_1",
            side="BUY",
            status="CONFIRMED",
            shares="5",
            execution_price="0.25",
            executed_at=now,
        )]
    ))

    config = {
        "allocation_pct": 0.50,
        "shares_per_trade": 5.0,
        "max_spend_per_trade": 5.0,
        "min_shares": 5.0,
        "max_slippage_ticks": 2,
    }

    trades = process_copy_signals(conn, fake_client, signals, config, now)
    assert len(trades) == 1
    assert trades[0].token_id == "tok_batch_1"
    assert trades[0].direction == "BUY"
    assert trades[0].shares == D("5")


def test_detector_lifecycle_fails_over_and_reports_down_until_blocks_advance():
    tracker = CopyTradeTracker(whales=[WhaleTarget(address=FIXTURE_WHALE, name="W")])
    tracker._rpc = lambda method, params: (_ for _ in ()).throw(OSError("429 Too Many Requests"))
    tracker.start_detector({"block_poll_seconds": 0.05, "rpc_endpoints": ["https://a.example", "https://b.example"]})
    time.sleep(0.2)
    assert tracker._detector_thread.is_alive() and not tracker.detector_healthy
    assert tracker.detector_errors >= 1 and tracker._endpoint_index >= 1  # failed over
    tracker.stop_detector()
    assert not tracker._detector_thread.is_alive()
    assert "DOWN" in tracker.detector_status()


def test_copy_buy_respects_cooldown_and_burst_deduplication(tmp_path, monkeypatch):
    from datetime import timedelta
    conn = store.connect(tmp_path / "cooldown.sqlite")
    now = datetime(2026, 10, 10, 12, 0, 0, tzinfo=UTC)
    conn.execute("INSERT OR REPLACE INTO runtime_state VALUES ('collateral_balance', '100.00')")

    whale_buy_signal = Signal(
        whale_address="0x3a8aa345d5db7ec5138298c8c4f4540259be7699",
        whale_name="TheReturnOfDarthMaul",
        side="BUY",
        token_id="tok_cool_copy",
        price=D("0.30"),
        shares=D("500"),
        tx_hash="0xbuy_tx",
        market_title="US Midterms 2026",
        outcome="Yes",
    )
    fake_client = object()
    import venue
    monkeypatch.setattr(venue, "quote", lambda c, t: dict(bid=D("0.30"), ask=D("0.31"), tick=D("0.01"), min_size=D("5")))

    config = {
        "allocation_pct": 0.50,
        "shares_per_trade": 5.0,
        "max_spend_per_trade": 5.0,
        "min_shares": 5.0,
        "max_slippage_ticks": 2,
    }

    # Case 1: Active cooldown blocks copy buy
    store.set_cooldown(conn, whale_buy_signal.token_id, now + timedelta(hours=12))
    assert execute_copy_buy(conn, fake_client, whale_buy_signal, config, now) is None

    # Clear cooldown
    store.clear_cooldown(conn, whale_buy_signal.token_id)

    # Case 2: Recent burst buy blocks duplicate within 300s
    store.set_state(conn, f"copytrade:last_buy:{whale_buy_signal.token_id}", (now - timedelta(seconds=60)).isoformat())
    assert execute_copy_buy(conn, fake_client, whale_buy_signal, config, now) is None

    # Case 3: Beyond 300s allows buy
    store.set_state(conn, f"copytrade:last_buy:{whale_buy_signal.token_id}", (now - timedelta(seconds=301)).isoformat())
    monkeypatch.setattr(venue, "submit", lambda c, **args: dict(ok=True, order_id="ord_cb", trade_ids=["f_cb"]))
    monkeypatch.setattr(venue, "attempt_result", lambda c, o, ids: dict(
        terminal=True,
        trades=[dict(
            trade_id="f_cb",
            order_id=o,
            token_id=whale_buy_signal.token_id,
            side="BUY",
            status="CONFIRMED",
            shares="5",
            execution_price="0.31",
            executed_at=now,
        )]
    ))
    trade = execute_copy_buy(conn, fake_client, whale_buy_signal, config, now)
    assert trade is not None
    assert trade.phase == "recorded"



def _stats(**kw):
    base = dict(settled=150, wins=80, win_rate=0.53, settled_pnl=50000.0, roi=0.10, net_pnl=100000.0,
                top3_share=0.30, entries_7d=50, active_days=28, high_price_usd_share=0.05,
                last_active=0.0, truncated=False)
    base.update(kw)
    return base


def _hist(**kw):
    base = dict(months_covered=15, active_months=10, active_last_month=True, mean_monthly=0.10,
                median_monthly=0.08, positive_month_share=0.8, worst_month=-0.1, history_pnl=50000.0,
                history_bets=900, truncated=False, months=[])
    base.update(kw)
    return base


def test_select_copy_targets_unions_top_pnl_and_top_consistent_after_filters_and_gate():
    from copytrade.models import WhaleTarget
    from copytrade.tracker import select_copy_targets, describe_targets

    names = ["BigPnl", "MidPnl", "Steady", "PennyFarmer", "Lucky", "Dormant", "Loser", "Thin", "FewBets",
             "NewWallet", "OneHitMonth", "Quiet"]
    addr = {n: f"0x{i:040x}" for i, n in enumerate(names)}
    stats = {
        addr["BigPnl"]: _stats(net_pnl=900000.0, roi=0.05),
        addr["MidPnl"]: _stats(net_pnl=500000.0, roi=0.04),
        addr["Steady"]: _stats(net_pnl=20000.0, roi=0.40),
        addr["PennyFarmer"]: _stats(net_pnl=800000.0, roi=0.50, high_price_usd_share=0.95),
        addr["Lucky"]: _stats(net_pnl=700000.0, roi=0.60, top3_share=2.4),
        addr["Dormant"]: _stats(net_pnl=600000.0, entries_7d=0),
        addr["Loser"]: _stats(net_pnl=-5.0, roi=0.20),
        addr["Thin"]: _stats(net_pnl=400000.0, roi=0.01),
        addr["FewBets"]: _stats(net_pnl=300000.0, roi=0.30, settled=40),
        addr["NewWallet"]: _stats(net_pnl=950000.0),     # 30d rules pass, too little history
        addr["OneHitMonth"]: _stats(net_pnl=940000.0),   # great mean, losing median
        addr["Quiet"]: _stats(net_pnl=930000.0),         # inactive last month
    }
    hist = {
        addr["BigPnl"]: _hist(median_monthly=0.02),
        addr["MidPnl"]: _hist(median_monthly=0.05, mean_monthly=0.06),
        addr["Steady"]: _hist(median_monthly=0.12, mean_monthly=0.11),
        addr["NewWallet"]: _hist(active_months=2),
        addr["OneHitMonth"]: _hist(mean_monthly=0.9, median_monthly=-0.02, positive_month_share=0.3),
        addr["Quiet"]: _hist(active_last_month=False),
    }
    boards = []

    def fake_http(url):
        boards.append(url)
        if "time_period=week" in url and "sort_by=VOLUME" in url:
            raise OSError("one board down")  # other boards still count
        rows = [{"user_id": addr[n], "pnl": 1, "user_name": n} for n in names]
        return {"data": rows if "month" in url else rows[:3]}

    calls, asked = [], []

    def fake_stats(address, max_pages=None):
        calls.append(max_pages)
        return stats[address]

    def fake_history(addresses):
        asked.extend(addresses)
        return {a.lower(): hist.get(a) for a in addresses}

    report = {}
    picked = select_copy_targets(seed_whales=[WhaleTarget("0xseed", "Seed")],
                                 config={"top_n_pnl": 2, "top_n_consistent": 2},
                                 http_json=fake_http, stats_fn=fake_stats, report=report, history_fn=fake_history)
    by_name = {w.name: w for w in picked}
    assert list(by_name) == ["BigPnl", "MidPnl", "Steady"]
    assert by_name["BigPnl"].source == "pnl" and by_name["MidPnl"].source == "pnl+consistent"
    assert by_name["Steady"].source == "consistent" and by_name["Steady"].median_monthly == 0.12
    assert by_name["Steady"].active_months == 10 and by_name["BigPnl"].entries_7d == 50
    # Only wallets passing the 30-day rules get their history fetched.
    assert sorted(asked) == sorted(addr[n] for n in ["BigPnl", "MidPnl", "Steady", "NewWallet", "OneHitMonth", "Quiet"])
    assert report == {"candidates": 12, "active": 11, "passed_30d": 6, "qualified": 3,
                      "style_excluded": {"two_sided": 0, "buys_per_week": 0, "maker_share": 0},
                      "style_excluded_wallets": []}
    assert any("time_period=all" in u for u in boards) and any("limit=200" in u for u in boards)
    assert set(calls) == {1}  # untruncated quick pass is reused, no second fetch
    from copytrade.tracker import leaderboard, qualification_failures
    assert qualification_failures({**stats[addr["NewWallet"]], "history": hist[addr["NewWallet"]]}) == ["active_months"]
    assert set(qualification_failures({**stats[addr["OneHitMonth"]], "history": hist[addr["OneHitMonth"]]})) == {
        "median_month", "positive_months"}
    assert qualification_failures({**stats[addr["Quiet"]], "history": hist[addr["Quiet"]]}) == ["active_last_month"]
    assert qualification_failures({**stats[addr["BigPnl"]], "history": None}) == ["no_history"]
    unnamed = leaderboard("PNL", http_json=lambda u: {"data": [{"user_id": "0x" + "ab" * 20, "pnl": 1,
                                                              "user_name": "0x" + "ab" * 20 + "-1789545517033"}]})
    assert unnamed[0]["name"] == "0xabab…abab"
    assert "top P&L 2, top consistent 2" in describe_targets(picked) and "med=12.0%" in describe_targets(picked)


def test_history_store_monthly_returns_incremental_and_capped(tmp_path):
    from copytrade import history
    from copytrade.tracker import SELECTION_DEFAULTS

    cfg = {**SELECTION_DEFAULTS, "history_months": 4, "workers": 1}
    now = datetime(2026, 11, 10, 12, 0, tzinfo=UTC).timestamp()
    day = 86400
    pos = lambda i, pnl, last, cost=20.0, **kw: {"condition_id": f"c{i}", "token_id": f"t{i}", "first_entry_at": last - day,
                                                "last_event_at": last, "avg_price": 0.5, "total_size": cost / 0.5,
                                                "realized_pnl": pnl, **kw}
    # Month 0: 5 bets, +10 on $100; month 1: 5 bets incl. an unredeemed open loser; month 2: 2 bets (inactive).
    closed = [pos(i, 2.0, now - (i + 1) * day) for i in range(5)]
    closed += [pos(10 + i, 4.0, now - (31 + i) * day) for i in range(4)]
    closed += [pos(20 + i, 50.0, now - (62 + i) * day) for i in range(2)]
    opened = [pos(30, 0, now - 35 * day, total_pnl=-20.0, current_price=0.0, end_date="2026-10-05"),
              pos(31, 0, now - 2 * day, total_pnl=3.0, current_price=0.6, end_date="2026-12-01")]
    reads = []

    def fake_since(address, status, cutoff, max_pages, http_json):
        reads.append((status, round((now - cutoff) / day)))
        items = closed if status == "CLOSED" else opened
        return [x for x in items if x["last_event_at"] >= cutoff], False

    db = tmp_path / "hist.sqlite"
    out = history.update_wallets(db, ["0xAbC"], cfg, now, fake_since, None)["0xabc"]
    assert out["months_covered"] == 4 and out["active_months"] == 2 and out["active_last_month"]
    assert abs(out["months"][0][1] - 10 / 100) < 1e-9
    assert abs(out["months"][1][1] - (16 - 20) / 100) < 1e-9   # open loser at 0 counts as settled
    assert out["months"][2][1] is None and out["positive_month_share"] == 0.5
    assert abs(out["history_pnl"] - (10 + 16 - 20 + 100)) < 1e-9 and out["history_bets"] == 12
    assert reads == [("CLOSED", 120), ("OPEN", 120)]
    # Second refresh: only the closed tail since the watermark (minus overlap) is read; the open
    # winner closing replaces its open row instead of being counted twice.
    closed.append(pos(31, 3.0, now + day * 0.5))
    opened.pop()
    out2 = history.update_wallets(db, ["0xabc"], cfg, now + day, fake_since, None)["0xabc"]
    assert reads[2] == ("CLOSED", 2) and reads[3] == ("OPEN", 119)  # watermark (now-1d) minus 24h overlap
    conn = history.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM positions WHERE status='OPEN' AND condition_id='c31'").fetchone()[0] == 0
    assert out2["history_bets"] == 13
    # A capped read (high-frequency wallet) only counts the windows it fully covers.
    history.store_fetch(conn, "0xhft", [pos(40 + i, 1.0, now - i * day) for i in range(40)], [], True, False,
                        now, now - 4 * 30 * day)
    hft = history.monthly_stats(conn, "0xhft", cfg, now)
    assert hft["truncated"] and hft["months_covered"] == 1 and hft["active_months"] == 1


def test_select_copy_targets_seeds_only_when_boards_fail_not_when_few_qualify():
    from copytrade.models import WhaleTarget
    from copytrade.tracker import select_copy_targets

    def broken(url):
        raise OSError("down")

    seed = WhaleTarget("0xseed", "Seed")
    assert select_copy_targets(seed_whales=[seed], http_json=broken) == [seed]
    board = lambda url: {"data": [{"user_id": "0x" + "a" * 40, "pnl": 1, "user_name": "Farmer"}]}
    farmer = lambda a, max_pages=None: _stats(high_price_usd_share=0.99)
    assert select_copy_targets(seed_whales=[seed], http_json=board, stats_fn=farmer) == []


def test_position_stats_counts_unredeemed_losers_and_activity():
    from copytrade.tracker import position_stats, qualification_failures

    now = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    t = lambda days: int(now.timestamp() - days * 86400)
    closed = [  # redeemed winners only, as the API shows them
        {"realized_pnl": "50", "avg_price": "0.5", "total_size": "100", "first_entry_at": t(2), "last_event_at": t(1)},
        {"realized_pnl": "30", "avg_price": "0.95", "total_size": "100", "first_entry_at": t(10), "last_event_at": t(9)},
        {"realized_pnl": "0", "avg_price": "0.5", "total_size": "10", "first_entry_at": t(3), "last_event_at": t(3)},
        {"realized_pnl": "999", "avg_price": "0.5", "total_size": "10", "first_entry_at": t(60), "last_event_at": t(40)},
    ]
    opened = [
        {"total_pnl": "-40", "current_price": "0", "avg_price": "0.4", "total_size": "100", "first_entry_at": t(5), "last_event_at": t(4)},
        {"total_pnl": "5", "current_price": "0.55", "avg_price": "0.5", "total_size": "20", "first_entry_at": t(1), "last_event_at": t(1)},
    ]
    urls = []

    def fake_http(url):
        urls.append(url)
        return {"data": closed if "status=CLOSED" in url else opened, "pagination": {"next_cursor": None}}

    s = position_stats("0xabc", http_json=fake_http, now=now)
    assert all("sort_by=TIMESTAMP" in u for u in urls)
    assert s["settled"] == 3 and s["wins"] == 2            # unredeemed open loser counts
    assert abs(s["win_rate"] - 2 / 3) < 1e-9
    assert abs(s["roi"] - (50 + 30 - 40) / (50 + 95 + 40)) < 1e-9
    assert s["net_pnl"] == 45.0 and s["entries_7d"] == 4
    assert abs(s["top3_share"] - (50 + 30 + 5) / 45) < 1e-9
    assert abs(s["high_price_usd_share"] - 95 / (50 + 95 + 5 + 40 + 10)) < 1e-9
    assert {"settled_bets", "top3_share", "active_days"} <= set(qualification_failures(s))


def test_get_json_backs_off_on_429(monkeypatch):
    import urllib.error
    from copytrade import tracker

    monkeypatch.setattr(tracker.time, "sleep", lambda s: None)
    hits = []

    def flaky(url):
        hits.append(url)
        if len(hits) < 3:
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
        return {"ok": True}

    assert tracker._get_json("u", flaky) == {"ok": True} and len(hits) == 3


def test_copy_buy_follows_whales_at_any_price(tmp_path, monkeypatch):
    """No entry price band on the copy lane: cheap tickets are copied like any other BUY."""
    import venue
    conn = store.connect(tmp_path / "anyprice.sqlite")
    now = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
    conn.execute("INSERT OR REPLACE INTO runtime_state VALUES ('collateral_balance', '100.00')")
    p = D("0.03")
    monkeypatch.setattr(venue, "quote", lambda c, t: dict(bid=D("0.029"), ask=p, tick=D("0.001"), min_size=D("5")))
    monkeypatch.setattr(venue, "submit", lambda c, **args: dict(ok=True, order_id="ord_c", trade_ids=["f_c"]))
    monkeypatch.setattr(venue, "attempt_result", lambda c, o, ids: dict(terminal=True, trades=[dict(
        trade_id="f_c", order_id=o, token_id="tok_cheap", side="BUY", status="CONFIRMED",
        shares="5", execution_price="0.03", executed_at=now)]))
    sig = Signal(whale_address="addr-test", whale_name="W", side="BUY", token_id="tok_cheap", price=p,
                 shares=D("100"), tx_hash="tx-cheap", market_title="M", outcome="Yes")
    config = {"allocation_pct": 0.5, "shares_per_trade": 5.0, "max_spend_per_trade": 5.0, "min_shares": 5.0,
              "max_slippage_ticks": 2, "skip_live_events": False}
    trade = execute_copy_buy(conn, None, sig, config, now)
    assert trade is not None and trade.phase == "recorded"


def test_selection_cache_roundtrip_and_instant_startup(tmp_path, monkeypatch):
    from copytrade import tracker as T

    cache = tmp_path / "whales.json"
    whale = WhaleTarget("0x" + "ab" * 20, "Sharp", source="pnl+roi", win_rate=0.55, pnl=D("1234.5"),
                        resolved=200, roi=0.12, entries_7d=40, top3_share=0.3, high_price_share=0.0)
    picked_at = time.time() - 60
    whale = T.carry_tracked_since([whale], [], picked_at)[0]
    cfg = {"cache_path": str(cache)}
    T.save_selection_cache(cache, [whale], {"candidates": 10, "qualified": 1}, picked_at, T.selection_fingerprint(cfg))
    assert T.load_selection_cache(cache)["whales"] == [whale] and whale.tracked_since == picked_at
    assert not list(tmp_path.glob(".*tmp"))

    monkeypatch.setattr(T, "select_copy_targets", lambda **kw: (_ for _ in ()).throw(AssertionError("no recompute")))
    tracker = CopyTradeTracker(whales=[])
    assert tracker.refresh_whales([], cfg) is False  # fresh cache: no refresh
    assert [w.name for w in tracker.whales] == ["Sharp"]


def test_selection_rules_change_invalidates_cache_and_forces_refresh(tmp_path, monkeypatch):
    from copytrade import tracker as T

    cache = tmp_path / "whales.json"
    old = WhaleTarget("0x" + "01" * 20, "Old", source="pnl", roi=0.1, win_rate=0.5, pnl=D("1"), top3_share=0.2, high_price_share=0.0)
    new = WhaleTarget("0x" + "02" * 20, "New", source="roi", roi=0.2, win_rate=0.6, pnl=D("2"), top3_share=0.2, high_price_share=0.0)
    before = {"cache_path": str(cache), "min_roi": 0.03}
    after = {**before, "min_roi": 0.04, "workers": 2}  # workers alone never invalidates
    assert T.selection_fingerprint(before) != T.selection_fingerprint(after)
    assert T.selection_fingerprint(after) == T.selection_fingerprint({**after, "workers": 9, "refresh_hours": 1})
    T.save_selection_cache(cache, [old], {"candidates": 5, "qualified": 1}, time.time() - 60, T.selection_fingerprint(before))
    seen = []

    def fake_select(seed_whales=None, config=None, report=None, **kw):
        seen.append([w.name for w in tracker.whales])  # mismatched cache must not be tracked meanwhile
        report.update(candidates=9, active=5, qualified=1)
        return [new]

    monkeypatch.setattr(T, "select_copy_targets", fake_select)
    tracker = CopyTradeTracker(whales=[])
    assert tracker.refresh_whales([], after, blocking=True) is True
    assert seen == [[]] and [w.name for w in tracker.whales] == ["New"]
    assert T.load_selection_cache(cache)["config_fp"] == T.selection_fingerprint(after)
    assert tracker.refresh_whales([], after, blocking=True) is False  # same rules, fresh: no recompute


def test_selection_mode_change_does_not_track_stale_cache(tmp_path, monkeypatch):
    """A leftover cache from another selection_mode is ignored; bootstrap is used until recompute."""
    from copytrade import tracker as T

    stale = tmp_path / "whale_selection.shadow.json"
    shared = tmp_path / "whale_selection.json"
    old = WhaleTarget("0x" + "01" * 20, "StaleIndex", source="r_index", roi=0.1, win_rate=0.5, pnl=D("1"), top3_share=0.2, high_price_share=0.0)
    boot = WhaleTarget("0x" + "03" * 20, "Bootstrap", source="pnl", roi=0.1, win_rate=0.5, pnl=D("1"), top3_share=0.2, high_price_share=0.0)
    new = WhaleTarget("0x" + "02" * 20, "FreshR", source="r_index", roi=0.2, win_rate=0.6, pnl=D("2"), top3_share=0.2, high_price_share=0.0)
    before = {"cache_path": str(stale), "selection_mode": "rules"}
    after = {"cache_path": str(stale), "bootstrap_cache_path": str(shared), "selection_mode": "r_index"}
    T.save_selection_cache(stale, [old], {"candidates": 5, "qualified": 1, "selection_mode": "rules"},
                           time.time() - 60, T.selection_fingerprint(before))
    T.save_selection_cache(shared, [boot], {"candidates": 3, "qualified": 1}, time.time() - 60, "x")
    seen = []

    def fake_select(seed_whales=None, config=None, report=None, **kw):
        seen.append([w.name for w in tracker.whales])
        report.update(candidates=9, active=5, qualified=1, selection_mode="r_index")
        return [new]

    monkeypatch.setattr(T, "select_copy_targets", fake_select)
    tracker = CopyTradeTracker(whales=[])
    assert tracker.refresh_whales([], after, blocking=True) is True
    assert seen == [["Bootstrap"]] and [w.name for w in tracker.whales] == ["FreshR"]


def test_stale_cache_is_used_then_one_process_refreshes(tmp_path, monkeypatch):
    import fcntl
    from copytrade import tracker as T

    cache = tmp_path / "whales.json"
    old = WhaleTarget("0x" + "01" * 20, "Old", source="pnl", roi=0.1, win_rate=0.5, pnl=D("1"), top3_share=0.2, high_price_share=0.0)
    new = WhaleTarget("0x" + "02" * 20, "New", source="roi", roi=0.2, win_rate=0.6, pnl=D("2"), top3_share=0.2, high_price_share=0.0)
    runs = []

    def fake_select(seed_whales=None, config=None, report=None, **kw):
        runs.append(1)
        report.update(candidates=9, active=5, qualified=1)
        return [new]

    monkeypatch.setattr(T, "select_copy_targets", fake_select)
    cfg = {"cache_path": str(cache)}
    # Same rules, just older than refresh_hours: keep this set while one process recomputes.
    T.save_selection_cache(cache, [old], {"candidates": 5, "qualified": 1}, time.time() - 7 * 3600,
                           T.selection_fingerprint(cfg))

    # Sibling holds the lease: this process keeps the stale set and does not compute.
    with open(str(cache) + ".lock", "a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        busy = CopyTradeTracker(whales=[])
        busy.refresh_whales([], cfg, blocking=True)
        assert [w.name for w in busy.whales] == ["Old"] and runs == []
        fcntl.flock(held, fcntl.LOCK_UN)

    leader = CopyTradeTracker(whales=[])
    assert leader.refresh_whales([], cfg, blocking=True) is True
    assert [w.name for w in leader.whales] == ["New"] and runs == [1]
    # The sibling adopts the leader's result on its next loop call without computing.
    busy._last_attempt = 0
    busy.refresh_whales([], cfg, blocking=True)
    assert [w.name for w in busy.whales] == ["New"] and runs == [1]


def _sports_market(game_start, closed=False, live=False, token_id="tok_live"):
    return N(
        question="Bills vs. Vikings",
        state=N(active=True, closed=closed, accepting_orders=True, live=live, start_date=None),
        sports=N(sports_market_type="moneyline", game_id="g1", game_start_time=game_start),
        events=(),
        outcomes=N(yes=N(token_id=token_id, label="Bills"), no=N(token_id=token_id + "n", label="Vikings")),
    )


def _client_with_market(market, token_id="tok_live"):
    def list_markets(**kw):
        tokens = kw.get("clob_token_ids") or []
        items = [market] if (not tokens or token_id in tokens) else []
        return N(iter_items=lambda: iter(items))
    return N(list_markets=list_markets)


def test_copy_exits_do_not_widen_already_wide_stops():
    entry, tick = D("0.40"), D("0.01")
    sl, tp = calculate_copy_exits(entry, tick, tp_ratio=D("0.25"), sl_ratio=D("0.15"), bid=D("0.39"), ask=D("0.40"))
    # Unclamped SL is 0.34, already well below bid - 2 ticks (0.37)
    assert sl == D("0.34")
    assert tp == D("0.50")


def test_event_has_started_uses_game_start_and_live_flags():
    now = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    past = now - timedelta(minutes=5)
    future = now + timedelta(hours=3)
    assert event_has_started(_sports_market(past), now) is True
    assert event_has_started(_sports_market(future), now) is False
    assert event_has_started(_sports_market(future, live=True), now) is True
    assert event_has_started(_sports_market(future, closed=True), now) is True
    # Non-sport / no start time stays eligible
    politics = N(question="Election?", state=N(active=True, closed=False, live=False), sports=N(), events=())
    assert event_has_started(politics, now) is False
    assert event_has_started(None, now) is False


def test_copy_buy_skips_live_events_but_flag_can_disable(tmp_path, monkeypatch):
    conn = store.connect(tmp_path / "live_skip.sqlite")
    now = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
    conn.execute("INSERT OR REPLACE INTO runtime_state VALUES ('collateral_balance', '100.00')")
    signal = Signal(
        whale_address="addr-test",
        whale_name="TestWhale",
        side="BUY",
        token_id="tok_live",
        price=D("0.30"),
        shares=D("500"),
        tx_hash="tx-live",
        market_title="Bills vs. Vikings",
        outcome="Bills",
    )
    import venue
    monkeypatch.setattr(venue, "quote", lambda c, t: dict(bid=D("0.30"), ask=D("0.31"), tick=D("0.01"), min_size=D("5")))
    monkeypatch.setattr(venue, "submit", lambda c, **args: dict(ok=True, order_id="ord_live", trade_ids=["f_live"]))
    monkeypatch.setattr(venue, "attempt_result", lambda c, o, ids: dict(
        terminal=True,
        trades=[dict(
            trade_id="f_live", order_id=o, token_id="tok_live", side="BUY",
            status="CONFIRMED", shares="5", execution_price="0.31", executed_at=now,
        )]
    ))
    started = _sports_market(now - timedelta(minutes=10), token_id="tok_live")
    client = _client_with_market(started)
    config = {
        "allocation_pct": 0.50,
        "shares_per_trade": 5.0,
        "max_spend_per_trade": 5.0,
        "min_shares": 5.0,
        "max_slippage_ticks": 2,
        "skip_live_events": True,
    }
    assert execute_copy_buy(conn, client, signal, config, now) is None
    assert queries.holdings(conn, "tok_live") == []

    config["skip_live_events"] = False
    trade = execute_copy_buy(conn, client, signal, config, now)
    assert trade is not None and trade.phase == "recorded"


def test_copy_buy_allows_upcoming_games(tmp_path, monkeypatch):
    conn = store.connect(tmp_path / "upcoming.sqlite")
    now = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
    conn.execute("INSERT OR REPLACE INTO runtime_state VALUES ('collateral_balance', '100.00')")
    signal = Signal(
        whale_address="addr-test",
        whale_name="TestWhale",
        side="BUY",
        token_id="tok_future",
        price=D("0.30"),
        shares=D("500"),
        tx_hash="tx-future",
        market_title="Bills vs. Vikings",
        outcome="Bills",
    )
    import venue
    monkeypatch.setattr(venue, "quote", lambda c, t: dict(bid=D("0.30"), ask=D("0.31"), tick=D("0.01"), min_size=D("5")))
    monkeypatch.setattr(venue, "submit", lambda c, **args: dict(ok=True, order_id="ord_fut", trade_ids=["f_fut"]))
    monkeypatch.setattr(venue, "attempt_result", lambda c, o, ids: dict(
        terminal=True,
        trades=[dict(
            trade_id="f_fut", order_id=o, token_id="tok_future", side="BUY",
            status="CONFIRMED", shares="5", execution_price="0.31", executed_at=now,
        )]
    ))
    upcoming = _sports_market(now + timedelta(hours=4), token_id="tok_future")
    client = _client_with_market(upcoming, token_id="tok_future")
    config = {
        "allocation_pct": 0.50,
        "shares_per_trade": 5.0,
        "max_spend_per_trade": 5.0,
        "min_shares": 5.0,
        "max_slippage_ticks": 2,
        "skip_live_events": True,
    }
    trade = execute_copy_buy(conn, client, signal, config, now)
    assert trade is not None and trade.phase == "recorded"
    assert queries.holdings(conn, "tok_future")[0]["shares"] == D("5")


def test_whale_exit_still_mirrors_sell_on_a_live_game(tmp_path, monkeypatch):
    conn = store.connect(tmp_path / "live_exit.sqlite")
    now = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
    buy_trade = engine.Trade(
        token_id="tok_live",
        question="Bills vs. Vikings",
        option="Bills",
        direction="BUY",
        order_id="order_buy_live",
        phase="confirmed",
        sl_price=D("0.25"),
        tp_price=D("0.45"),
        fills=[{
            "trade_id": "f1",
            "shares": D("10"),
            "execution_price": D("0.35"),
            "executed_at": now,
        }],
    )
    store.save_fills(conn, buy_trade)
    import venue
    monkeypatch.setattr(venue, "quote", lambda c, t: dict(bid=D("0.36"), ask=D("0.37"), tick=D("0.01"), min_size=D("1")))
    submitted = []
    monkeypatch.setattr(venue, "submit", lambda c, **args: (submitted.append(args), dict(ok=True, order_id="exit_live", trade_ids=["exit_fill"]))[1])
    monkeypatch.setattr(venue, "attempt_result", lambda c, o, ids: dict(
        terminal=True,
        trades=[dict(
            trade_id="exit_fill", order_id=o, token_id="tok_live", side="SELL",
            status="CONFIRMED", shares="10", execution_price="0.36", executed_at=now,
        )]
    ))
    started = _sports_market(now - timedelta(minutes=20), token_id="tok_live")
    client = _client_with_market(started)
    sell = Signal(
        whale_address="addr-test",
        whale_name="TestWhale",
        side="SELL",
        token_id="tok_live",
        price=D("0.36"),
        shares=D("10"),
        tx_hash="tx-exit-live",
        market_title="Bills vs. Vikings",
        outcome="Bills",
    )
    trades = process_copy_signals(conn, client, [sell], {"skip_live_events": True}, now)
    assert len(trades) == 1
    assert trades[0].direction == "SELL"
    assert submitted and submitted[0]["side"] == "SELL"
    assert queries.holdings(conn, "tok_live") == []


def _fill_venue(monkeypatch, token, side, price, submitted=None):
    import venue
    monkeypatch.setattr(venue, "submit", lambda c, **args: ((submitted.append(args) if submitted is not None else None),
                                                          dict(ok=True, order_id=f"o_{token}_{side}", trade_ids=[f"f_{token}_{side}"]))[1])
    monkeypatch.setattr(venue, "attempt_result", lambda c, o, ids: dict(terminal=True, trades=[dict(
        trade_id=ids[0], order_id=o, token_id=o.split("_")[1], side=o.split("_")[2], status="CONFIRMED",
        shares="5", execution_price=str(price), executed_at=datetime(2026, 11, 10, 12, 0, tzinfo=UTC))]))


MIRROR = {"mode": "mirror", "allocation_pct": 0.5, "shares_per_trade": 5.0, "max_spend_per_trade": 5.0, "min_shares": 5.0}


def test_mirror_buy_follows_at_any_price_without_gates_exits_or_cooldown(tmp_path, monkeypatch):
    import venue
    conn = store.connect(tmp_path / "mirror.sqlite")
    now = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
    conn.execute("INSERT OR REPLACE INTO runtime_state VALUES ('collateral_balance', '100.00')")
    store.set_cooldown(conn, "tok", now + timedelta(hours=6))  # a whale re-entry after our exit
    # Wide spread, ask far above the whale price and at 0.99: all rejected in guarded mode.
    monkeypatch.setattr(venue, "quote", lambda c, t: dict(bid=D("0.80"), ask=D("0.99"), tick=D("0.01"), min_size=D("5")))
    _fill_venue(monkeypatch, "tok", "BUY", "0.99")
    sig = Signal(whale_address="0xWhale", whale_name="W", side="BUY", token_id="tok", price=D("0.70"),
                 shares=D("100"), tx_hash="tx-m", market_title="Bills vs. Vikings", outcome="Bills")
    sig.last_price = D("0.98")  # the whale walked the book up to 0.98
    trade = execute_copy_buy(conn, None, sig, MIRROR, now)
    assert trade is not None and trade.phase == "recorded"
    # limit = whale's last level + 1 tick (capped at 0.99), sent as a GTD limit BUY
    assert trade.sl_price is None and trade.tp_price is None and trade.price_bound == D("0.99")
    assert trade.order_type == "GTD" and trade.expires_at is not None
    assert "Mirror limit @ 0.99" in trade.reason
    from copytrade.executor import copy_position
    assert copy_position(conn, "tok")["mode"] == "mirror"
    assert queries.holdings(conn, "tok")[0]["shares"] == D("5")
    # Guarded mode still applies the gates to the same signal.
    assert execute_copy_buy(conn, None, Signal(whale_address="0xWhale", whale_name="W", side="BUY", token_id="tok2",
                            price=D("0.70"), shares=D("1"), tx_hash="tx-g"), {**MIRROR, "mode": "guarded"}, now) is None


def test_engine_skips_tp_sl_for_mirror_copy_positions_only(tmp_path, monkeypatch):
    import venue
    conn = store.connect(tmp_path / "mirror_engine.sqlite")
    now = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
    buy = engine.Trade(token_id="tok", question="Q", option="Yes", direction="BUY", order_id="b", phase="confirmed",
                       sl_price=D("0.30"), tp_price=D("0.60"),
                       fills=[{"trade_id": "fb", "shares": D("5"), "execution_price": D("0.40"), "executed_at": now}])
    store.save_fills(conn, buy)
    store.set_state(conn, "copytrade:position:tok", json.dumps({"whale_address": "0xw", "whale_name": "W"}))
    monkeypatch.setattr(venue, "quote", lambda c, t: dict(bid=D("0.10"), ask=D("0.11"), tick=D("0.01"), min_size=D("1")))
    submitted = []
    _fill_venue(monkeypatch, "tok", "SELL", "0.10", submitted)
    client = N()
    store.set_state(conn, "copy_trading_mode", "mirror")
    engine.tick(conn, client, lambda t: None, [], D("5"), D("0"), now)
    assert submitted == [] and queries.holdings(conn, "tok")  # SL breached but mirror holds
    store.set_state(conn, "copy_trading_mode", "guarded")
    engine.tick(conn, client, lambda t: None, [], D("5"), D("0"), now)
    assert submitted and submitted[0]["side"] == "SELL"


def test_reconcile_closes_when_whale_exits_or_is_untracked(tmp_path, monkeypatch):
    import venue
    from copytrade.executor import reconcile_copy_positions, copy_position
    conn = store.connect(tmp_path / "reconcile.sqlite")
    now = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
    whales = [WhaleTarget("0xAAA", "Kept"), WhaleTarget("0xBBB", "Sold")]
    owners = {"t_keep": "0xaaa", "t_sold": "0xbbb", "t_unknown": "0xbbb", "t_gone": "0xccc"}
    for tok, whale in owners.items():
        store.save_fills(conn, engine.Trade(token_id=tok, question="Q", option="Yes", direction="BUY", order_id=f"b_{tok}",
                         phase="confirmed", fills=[{"trade_id": f"fb_{tok}", "shares": D("5"),
                                                    "execution_price": D("0.40"), "executed_at": now}]))
        store.set_state(conn, f"copytrade:position:{tok}", json.dumps({"whale_address": whale, "whale_name": whale}))
    store.set_state(conn, "copytrade:position:t_old", json.dumps({"whale_address": "0xaaa"}))  # no longer held
    monkeypatch.setattr(venue, "quote", lambda c, t: dict(bid=D("0.45"), ask=D("0.46"), tick=D("0.01"), min_size=D("1")))
    submitted = []
    import venue as v
    monkeypatch.setattr(v, "submit", lambda c, **args: (submitted.append(args["token_id"]),
                                                       dict(ok=True, order_id=f"o_{args['token_id']}", trade_ids=[f"x_{args['token_id']}"]))[1])
    monkeypatch.setattr(v, "attempt_result", lambda c, o, ids: dict(terminal=True, trades=[dict(
        trade_id=ids[0], order_id=o, token_id=o[2:], side="SELL", status="CONFIRMED", shares="5",
        execution_price="0.45", executed_at=now)]))
    markets = lambda **kw: N(iter_items=lambda: iter([N(condition_id=f"cid_{kw['clob_token_ids'][0]}")]))
    client = N(list_markets=markets)
    answers = {"t_keep": True, "t_sold": False, "t_unknown": None}
    calls = []
    holds = lambda w, t, cid: (calls.append((w, t, cid)), answers[t])[1]
    closed = reconcile_copy_positions(conn, client, whales, {"close_when_whale_untracked": True}, now, holds_fn=holds)
    assert sorted(t.token_id for t in closed) == ["t_gone", "t_sold"]
    assert sorted(submitted) == ["t_gone", "t_sold"]
    assert ("0xaaa", "t_keep", "cid_t_keep") in calls and all(t != "t_gone" for _, t, _ in calls)
    assert copy_position(conn, "t_keep")["condition_id"] == "cid_t_keep"  # cached for the next pass
    assert copy_position(conn, "t_old") is None  # stale metadata cleaned
    assert queries.holdings(conn, "t_keep") and queries.holdings(conn, "t_unknown")
    # Before any whale set is loaded nothing is closed for being "untracked".
    assert reconcile_copy_positions(conn, client, [], {}, now, holds_fn=lambda *a: True) == []


def test_reconcile_keeps_copies_of_dropped_whales_when_untracked_close_is_off(tmp_path, monkeypatch):
    """close_when_whale_untracked=false: a list refresh that drops a wallet sells nothing by itself. Its copies stay
    held and follow the normal mirror rules: closed only once that wallet no longer holds the token (or at resolution)."""
    import venue as v
    from copytrade.executor import reconcile_copy_positions
    conn = store.connect(tmp_path / "keep.sqlite")
    now = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    owners = {"t_still_held": "0xccc", "t_whale_sold": "0xccc", "t_unknown": "0xccc"}   # 0xccc dropped from the list
    for tok, whale in owners.items():
        store.save_fills(conn, engine.Trade(token_id=tok, question="Q", option="Yes", direction="BUY", order_id=f"b_{tok}",
                         phase="confirmed", fills=[{"trade_id": f"fb_{tok}", "shares": D("5"),
                                                    "execution_price": D("0.40"), "executed_at": now}]))
        store.set_state(conn, f"copytrade:position:{tok}", json.dumps({"whale_address": whale, "whale_name": "Dropped",
                                                                         "condition_id": f"cid_{tok}"}))
    monkeypatch.setattr(v, "quote", lambda c, t: dict(bid=D("0.45"), ask=D("0.46"), tick=D("0.01"), min_size=D("1")))
    submitted = []
    monkeypatch.setattr(v, "submit", lambda c, **args: (submitted.append(args["token_id"]),
                                                       dict(ok=True, order_id=f"o_{args['token_id']}", trade_ids=[f"x_{args['token_id']}"]))[1])
    monkeypatch.setattr(v, "attempt_result", lambda c, o, ids: dict(terminal=True, trades=[dict(
        trade_id=ids[0], order_id=o, token_id=o[2:], side="SELL", status="CONFIRMED", shares="5",
        execution_price="0.45", executed_at=now)]))
    answers = {"t_still_held": True, "t_whale_sold": False, "t_unknown": None}
    whales = [WhaleTarget("0xAAA", "StillTracked")]
    closed = reconcile_copy_positions(conn, N(), whales, {"close_when_whale_untracked": False}, now,
                                      holds_fn=lambda w, t, cid: answers[t])
    assert [t.token_id for t in closed] == ["t_whale_sold"] and submitted == ["t_whale_sold"]
    assert "no longer holds" in closed[0].reason
    assert queries.holdings(conn, "t_still_held") and queries.holdings(conn, "t_unknown")


def test_whale_holds_token_reads_open_size():
    from copytrade.tracker import whale_holds_token
    urls = []
    payload = {"data": [{"token_id": "1", "status": "OPEN", "current_size": "12"}, {"token_id": "2", "status": "CLOSED", "current_size": "0"}]}
    fake = lambda u: (urls.append(u), payload)[1]
    assert whale_holds_token("0xw", "1", "cid", fake) is True and "condition_id=cid" in urls[0]
    assert whale_holds_token("0xw", "2", "cid", fake) is False
    assert whale_holds_token("0xw", "1", None, fake) is None
    assert whale_holds_token("0xw", "1", "cid", lambda u: (_ for _ in ()).throw(OSError("x"))) is None


def test_whale_exit_waits_when_book_is_dead_instead_of_sticking_uncertain(tmp_path, monkeypatch):
    import venue
    conn = store.connect(tmp_path / "dead_book.sqlite")
    now = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
    store.save_fills(conn, engine.Trade(token_id="tok_dead", question="Q", option="Yes", direction="BUY", order_id="b",
                     phase="confirmed", fills=[{"trade_id": "fb", "shares": D("5"), "execution_price": D("0.40"), "executed_at": now}]))
    submitted = []
    monkeypatch.setattr(venue, "submit", lambda c, **a: (submitted.append(a), dict(ok=True, order_id="x", trade_ids=[]))[1])
    sell = Signal(whale_address="0xw", whale_name="W", side="SELL", token_id="tok_dead", price=D("0.5"),
                  shares=D("5"), tx_hash="tx-dead")
    monkeypatch.setattr(venue, "quote", lambda c, t: (_ for _ in ()).throw(ValueError("No orderbook exists")))
    assert handle_whale_exit(conn, None, sell, now) is None
    monkeypatch.setattr(venue, "quote", lambda c, t: dict(bid=D("0"), ask=D("0.001"), tick=D("0.001"), min_size=D("5")))
    assert handle_whale_exit(conn, None, sell, now) is None
    assert submitted == [] and store.load_attempts(conn) == []
    assert not store.is_force_closed(conn, "tok_dead") and queries.holdings(conn, "tok_dead")


def test_buy_gate_entry_time_and_max_age_on_both_detector_paths():
    now = time.time()
    entered = now - 3600
    whale = WhaleTarget(address=FIXTURE_WHALE, name="W", tracked_since=entered)
    tracker = CopyTradeTracker(whales=[whale])
    at = lambda ts: datetime.fromtimestamp(ts, tz=UTC)
    chain = lambda tx, ts, side="BUY": Signal(whale_address=FIXTURE_WHALE.upper(), whale_name="W", side=side,
                                              token_id="tok", price=D("0.5"), shares=D("10"), tx_hash=tx,
                                              timestamp=at(ts), source="chain")
    tracker._chain_signals = [chain("0xpre", entered - 1), chain("0xfresh", now - 2),
                              chain("0xstale", now - 120), chain("0xexit", entered - 99, "SELL")]
    item = lambda tx, ts: {"transaction_hash": tx, "side": "BUY", "token_id": "tok2", "price": 0.4, "size": 5, "timestamp": ts}
    tracker.fetch_whale_trades_data_api = lambda w, limit=5: [
        tracker.parse_data_api_trade(item("0xapi_pre", entered - 60), w),
        tracker.parse_data_api_trade(item("0xapi_down", now - 1800), w),   # made while the service was down
        tracker.parse_data_api_trade(item("0xapi_fresh", now - 30), w)]
    got = tracker.poll_new_signals(max_signal_age=60)
    assert sorted(s.tx_hash for s in got) == ["0xapi_fresh", "0xexit", "0xfresh"]   # SELLs are never gated
    assert tracker.pre_entry_skipped == 2 and tracker.stale_skipped == 2
    tracker.seen_signal_ids.update(s.signal_id for s in got)
    assert tracker.poll_new_signals(max_signal_age=60) == []
    assert tracker.pre_entry_skipped == 2 and tracker.stale_skipped == 2           # each counted once
    # Without a max age, every BUY at/after the entry time is copied, the pre-entry one still is not.
    fresh = CopyTradeTracker(whales=[whale])
    fresh._chain_signals = [chain("0xold_post", entered + 1), chain("0xold_pre", entered - 1)]
    assert [s.tx_hash for s in fresh.poll_new_signals(include_data_api=False, max_signal_age=0)] == ["0xold_post"]


def test_tracked_since_is_kept_while_tracked_and_reset_on_reentry(tmp_path, monkeypatch):
    from copytrade import tracker as T

    a, b, c = (WhaleTarget("0x" + h * 20, n, source="pnl", roi=0.1, win_rate=0.5, pnl=D("1"), top3_share=0.2,
                           high_price_share=0.0) for h, n in (("0a", "A"), ("0b", "B"), ("0c", "C")))
    cache = tmp_path / "whales.json"
    legacy = time.time() - 7 * 3600
    T.save_selection_cache(cache, [a, b], {"candidates": 2, "qualified": 2}, legacy)
    loaded = T.load_selection_cache(cache)["whales"]
    assert [w.tracked_since for w in loaded] == [legacy, legacy]   # pre-existing cache: its selection time
    picks = iter([[a, c], [a, b]])

    def fake_select(seed_whales=None, config=None, report=None, **kw):
        report.update(candidates=3, active=3, qualified=2)
        return list(next(picks))

    monkeypatch.setattr(T, "select_copy_targets", fake_select)
    cfg = {"cache_path": str(cache)}
    leader = CopyTradeTracker(whales=[])
    leader.refresh_whales([], cfg, blocking=True)
    first = {w.name: w.tracked_since for w in T.load_selection_cache(cache)["whales"]}
    assert first["A"] == legacy and first["C"] > legacy and "B" not in first
    leader._selected_at = leader._last_attempt = 0   # force the next refresh
    leader._cache_mtime = None
    T.save_selection_cache(cache, T.load_selection_cache(cache)["whales"], {"qualified": 2}, legacy)  # stale again
    leader.refresh_whales([], cfg, blocking=True)
    second = {w.name: w.tracked_since for w in T.load_selection_cache(cache)["whales"]}
    assert second["A"] == legacy and "C" not in second
    assert second["B"] > legacy   # B left and came back: a new entry time
    assert {w.name: w.tracked_since for w in leader.whales} == second


def _resolved_market(token_id, price):
    outcome = N(token_id=token_id, price=D(price))
    other = N(token_id="other", price=D("1") - D(price))
    return N(state=N(closed=True), outcomes=N(yes=outcome, no=other))


class _ResolvedMarkets:
    """Public list_markets stub: the token's market only shows up with closed=True."""
    def __init__(self, token_id, price):
        self.market = _resolved_market(token_id, price)
        self.calls = []

    def list_markets(self, **kwargs):
        self.calls.append(kwargs)
        return [self.market] if kwargs.get("closed") else []


def _held(conn, token, now, shares="5", price="0.40"):
    store.save_fills(conn, engine.Trade(token_id=token, question="Q", option="Yes", direction="BUY", order_id="b-" + token,
                     phase="confirmed", fills=[{"trade_id": "fb-" + token, "shares": D(shares),
                                                "execution_price": D(price), "executed_at": now}]))
    store.set_state(conn, f"copytrade:position:{token}", json.dumps({"whale": "W"}))


def test_resolved_market_settles_shadow_at_payout_win_and_loss(tmp_path, monkeypatch, capsys):
    import venue
    from shadow import ShadowClient
    conn = store.connect(tmp_path / "settle.sqlite")
    now = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(venue, "submit", lambda c, **a: (_ for _ in ()).throw(AssertionError("no venue order")))
    monkeypatch.setattr(venue, "quote", lambda c, t: (_ for _ in ()).throw(ValueError("No orderbook exists")))
    for token, payout, cash_after in (("tok_win", "1", D("105")), ("tok_lose", "0", D("105"))):
        _held(conn, token, now)
        client = ShadowClient(_ResolvedMarkets(token, payout), connection=conn, starting_cash=D("100"))
        client.cash = D("100") if token == "tok_win" else D("105")
        sell = Signal(whale_address="0xw", whale_name="W", side="SELL", token_id=token, price=D("0.5"),
                      shares=D("5"), tx_hash="tx-" + token)
        trade = handle_whale_exit(conn, client, sell, now)
        assert trade is not None and trade.phase == "recorded" and trade.direction == "SELL"
        assert "Market resolved: settled at " + payout in trade.reason
        assert queries.holdings(conn, token) == []
        fill = conn.execute("SELECT sell_fill_id, shares, execution_price FROM sell_fills WHERE token_id=?",
                            (token,)).fetchone()
        assert fill[0].startswith("settle:") and D(fill[1]) == D("5") and D(fill[2]) == D(payout)
        assert client.cash == cash_after
        assert store.get_state(conn, f"copytrade:position:{token}") is None
    assert "Settled resolved tok_win" in capsys.readouterr().out


class _LiveResolved(_ResolvedMarkets):
    """Live client stub: resolved market, venue positions and an SDK-like redeem_positions."""
    def __init__(self, token_id, price, venue_size="5", fail=0):
        super().__init__(token_id, price)
        self.market.condition_id = "0xcond"
        self.token_id, self.venue_size, self.fail, self.redeems = token_id, D(venue_size), fail, []

    def list_positions(self, **kwargs):
        return [N(token_id=self.token_id, current_size=self.venue_size)] if self.venue_size > 0 else []

    def redeem_positions(self, **kwargs):
        self.redeems.append(kwargs)
        if self.fail:
            self.fail -= 1
            raise RuntimeError("relayer unavailable")
        self.venue_size = D("0")
        return N(wait=lambda: N(transaction_hash="0xabcdef0123456789", transaction_id="t1"))


def _live_sell(token):
    return Signal(whale_address="0xw", whale_name="W", side="SELL", token_id=token, price=D("0.5"),
                  shares=D("5"), tx_hash="tx-" + token)


def _no_venue_orders(monkeypatch, submitted):
    import venue
    monkeypatch.setattr(venue, "submit", lambda c, **a: (submitted.append(a), {})[1])
    monkeypatch.setattr(venue, "quote", lambda c, t: (_ for _ in ()).throw(ValueError("No orderbook exists")))


def test_live_resolved_winner_is_redeemed_once_and_closed(tmp_path, monkeypatch, capsys):
    conn = store.connect(tmp_path / "live_win.sqlite")
    now = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
    _held(conn, "tok_live", now)
    submitted = []
    _no_venue_orders(monkeypatch, submitted)
    live = _LiveResolved("tok_live", "1")
    trade = handle_whale_exit(conn, live, _live_sell("tok_live"), now)
    assert trade is not None and trade.phase == "recorded" and "settled at 1" in trade.reason
    assert live.redeems == [{"condition_id": "0xcond", "metadata": "Redeem tok_live"}]
    assert queries.holdings(conn, "tok_live") == [] and submitted == []
    fill = conn.execute("SELECT sell_fill_id, execution_price FROM sell_fills WHERE token_id='tok_live'").fetchone()
    assert fill[0].startswith("settle:") and D(fill[1]) == D("1")
    assert store.get_state(conn, "redeem_pending:tok_live") is None
    assert store.get_state(conn, "copytrade:position:tok_live") is None
    assert handle_whale_exit(conn, live, _live_sell("tok_live"), now) is None  # nothing held: no second redeem
    assert len(live.redeems) == 1
    out = capsys.readouterr().out
    assert "Redeemed tok_live" in out and "tx 0xabcdef01" in out and "0xabcdef0123456789" not in out


def test_live_resolved_loser_closes_without_transaction(tmp_path, monkeypatch):
    conn = store.connect(tmp_path / "live_lose.sqlite")
    now = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
    _held(conn, "tok_lose", now)
    # A stale flag from the old code (double-encoded JSON) must not block the close.
    store.set_state(conn, "redeem_pending:tok_lose", json.dumps(json.dumps({"payout": "0", "shares": "5"})))
    _no_venue_orders(monkeypatch, [])
    live = _LiveResolved("tok_lose", "0")
    trade = handle_whale_exit(conn, live, _live_sell("tok_lose"), now)
    assert trade is not None and "settled at 0" in trade.reason
    assert live.redeems == [] and queries.holdings(conn, "tok_lose") == []
    assert store.get_state(conn, "redeem_pending:tok_lose") is None


def test_live_resolved_already_redeemed_on_venue_closes_without_transaction(tmp_path, monkeypatch):
    conn = store.connect(tmp_path / "live_done.sqlite")
    now = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
    _held(conn, "tok_done", now)
    _no_venue_orders(monkeypatch, [])
    live = _LiveResolved("tok_done", "1", venue_size="0")
    trade = handle_whale_exit(conn, live, _live_sell("tok_done"), now)
    assert trade is not None and live.redeems == [] and queries.holdings(conn, "tok_done") == []


def test_live_redeem_failure_backs_off_then_succeeds(tmp_path, monkeypatch, capsys):
    from copytrade.executor import REDEEM_BACKOFF_S
    conn = store.connect(tmp_path / "live_retry.sqlite")
    now = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
    _held(conn, "tok_r", now)
    _no_venue_orders(monkeypatch, [])
    live = _LiveResolved("tok_r", "1", fail=1)
    assert handle_whale_exit(conn, live, _live_sell("tok_r"), now) is None
    state = json.loads(store.get_state(conn, "redeem_pending:tok_r"))
    assert state["attempts"] == 1 and "relayer unavailable" in state["error"] and queries.holdings(conn, "tok_r")
    assert handle_whale_exit(conn, live, _live_sell("tok_r"), now + timedelta(seconds=10)) is None
    assert len(live.redeems) == 1  # still inside the backoff window
    later = now + timedelta(seconds=REDEEM_BACKOFF_S[0] + 1)
    trade = handle_whale_exit(conn, live, _live_sell("tok_r"), later)
    assert trade is not None and len(live.redeems) == 2 and queries.holdings(conn, "tok_r") == []
    assert "failed (attempt 1, retry in 60s)" in capsys.readouterr().out


def test_live_recorded_tx_is_never_redeemed_again(tmp_path, monkeypatch):
    conn = store.connect(tmp_path / "live_tx.sqlite")
    now = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
    _held(conn, "tok_tx", now)
    store.set_state(conn, "redeem_pending:tok_tx", json.dumps({"tx": "0xdone", "payout": "1"}))
    _no_venue_orders(monkeypatch, [])
    live = _LiveResolved("tok_tx", "1")
    assert handle_whale_exit(conn, live, _live_sell("tok_tx"), now) is not None
    assert live.redeems == [] and queries.holdings(conn, "tok_tx") == []


def test_unresolved_no_bid_exit_prints_reason_once(tmp_path, monkeypatch, capsys):
    import venue
    from copytrade.executor import exit_notes
    conn = store.connect(tmp_path / "nobid.sqlite")
    now = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
    _held(conn, "tok_nobid", now)
    monkeypatch.setattr(venue, "quote", lambda c, t: dict(bid=D("0"), ask=D("0.50"), tick=D("0.01"), min_size=D("5")))
    open_market = N(list_markets=lambda **k: [] if k.get("closed") else [_resolved_market("tok_nobid", "0.45")])
    sell = Signal(whale_address="0xw", whale_name="W", side="SELL", token_id="tok_nobid", price=D("0.5"),
                  shares=D("5"), tx_hash="tx-nobid")
    for _ in range(3):
        assert handle_whale_exit(conn, open_market, sell, now) is None
    assert capsys.readouterr().out.count("Exit of tok_nobid (W) waiting: no bid") == 1
    assert exit_notes()["tok_nobid"] == "no bid"


def test_shadow_portfolio_values_bookless_position_at_payout(tmp_path):
    from shadow import ShadowClient
    conn = store.connect(tmp_path / "pv.sqlite")
    now = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
    _held(conn, "tok_won", now, shares="10", price="0.40")
    markets = _ResolvedMarkets("tok_won", "1")
    markets.get_order_book = lambda **k: (_ for _ in ()).throw(ValueError("No orderbook exists"))
    client = ShadowClient(markets, connection=conn, starting_cash=D("100"))
    client.cash = D("96")
    pv = client.get_portfolio_value()
    assert pv.holdings_value == D("10.00") and pv.value == D("106.00")
    markets.market = _resolved_market("tok_won", "0")
    assert client.get_portfolio_value().holdings_value == D("0.00")


def test_reconcile_settles_resolved_copy_even_while_whale_still_holds(tmp_path, monkeypatch):
    import venue
    from shadow import ShadowClient
    from copytrade.executor import reconcile_copy_positions
    conn = store.connect(tmp_path / "rec_settle.sqlite")
    now = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
    _held(conn, "tok_res", now)
    store.set_state(conn, "copytrade:position:tok_res", json.dumps({"whale": "W", "whale_address": "0xw",
                                                                    "whale_name": "W", "condition_id": "c"}))
    monkeypatch.setattr(venue, "quote", lambda c, t: (_ for _ in ()).throw(ValueError("No orderbook exists")))
    client = ShadowClient(_ResolvedMarkets("tok_res", "1"), connection=conn, starting_cash=D("100"))
    client.cash = D("100")
    exits = reconcile_copy_positions(conn, client, [WhaleTarget(address="0xw", name="W")], {}, now,
                                     holds_fn=lambda *a: True)
    assert len(exits) == 1 and "Market resolved" in exits[0].reason
    assert queries.holdings(conn, "tok_res") == [] and client.cash == D("105")


def test_style_stats_two_sided_ratio_and_buys_per_week_with_backfill_and_migration(tmp_path):
    import sqlite3
    from copytrade import history
    from copytrade.tracker import SELECTION_DEFAULTS
    cfg = {**SELECTION_DEFAULTS, "history_months": 2, "workers": 1, "style_window_days": 28}
    now = datetime(2026, 11, 10, tzinfo=UTC).timestamp()
    day = 86400
    row = lambda cond, tok, at, event=None, neg=False: {"condition_id": cond, "token_id": tok, "first_entry_at": at,
                                                        "last_event_at": at, "avg_price": 0.5, "total_size": 10,
                                                        "realized_pnl": 1.0, "event_id": event, "negative_risk": neg}
    closed = [row("c1", "c1-yes", now - day), row("c1", "c1-no", now - 2 * day),          # both sides: two-sided
              row("c2", "c2-yes", now - 3 * day, "ev-game"), row("c3", "c3-no", now - 3 * day, "ev-game"),  # same game, not neg-risk
              row("n1", "n1-yes", now - 4 * day, "ev-elect", True), row("n2", "n2-yes", now - 5 * day, "ev-elect", True),
              row("c9", "c9-yes", now - 40 * day)]                                            # outside the window
    # A store written before event info existed: old schema, no style_floor.
    db = tmp_path / "old.sqlite"
    old = sqlite3.connect(db)
    old.executescript(history.SCHEMA.replace(", event_id TEXT, negative_risk INTEGER", "").replace(", style_floor REAL", "")
                      .split("CREATE TABLE IF NOT EXISTS fill_roles")[0])
    old.execute("INSERT INTO wallets VALUES ('0xw', ?, ?, ?, ?, 0)", (now - day, now - 60 * day, now - 60 * day, now - day))
    old.commit(); old.close()
    reads = []

    def fake_since(address, status, cutoff, max_pages, http_json):
        reads.append((status, round((now - cutoff) / day)))
        return ([x for x in closed if x["last_event_at"] >= cutoff] if status == "CLOSED" else []), False
    out = history.update_wallets(db, ["0xW"], cfg, now, fake_since, None)["0xw"]
    assert reads[0] == ("CLOSED", 28)  # incremental wallet, but the style window is re-read once
    # groups in window: c1 (2 tokens), c2, c3, event ev-elect (2 outcomes) -> 2 of 4 two-sided
    assert out["style_markets"] == 4 and abs(out["two_sided_ratio"] - 0.5) < 1e-9
    assert abs(out["buys_per_week"] - 6 * 7 / 28) < 1e-9
    history.update_wallets(db, ["0xw"], cfg, now + day, fake_since, None)
    assert reads[2] == ("CLOSED", 2)  # backfilled: back to watermark - overlap only
    cols = {r[1] for r in history.connect(db).execute("PRAGMA table_info(positions)")}
    assert {"event_id", "negative_risk"} <= cols


def test_fill_roles_maker_taker_share_incremental_scan(tmp_path):
    from copytrade import history
    from copytrade.tracker import SELECTION_DEFAULTS, fill_role_rows, ORDER_FILLED_TOPIC, address_topic, EXCHANGE_CONTRACTS
    ex = EXCHANGE_CONTRACTS[0]
    word = lambda n: f"{n:064x}"
    def log(maker, taker, usdc, block, idx, buy=True):
        data = "0x" + word(0 if buy else 1) + word(7) + (word(usdc) + word(usdc * 2) if buy else word(usdc * 2) + word(usdc))
        return {"address": ex, "topics": [ORDER_FILLED_TOPIC, "0x" + "0" * 64, address_topic(maker), address_topic(taker)],
                "data": data, "blockNumber": hex(block), "transactionHash": f"0x{block}{idx}", "logIndex": hex(idx)}
    w = "0x" + "a" * 40
    other = "0x" + "b" * 40
    logs = [log(w, ex, 30_000_000, 100, 0),            # its own taker order: counterparty is the exchange
            log(w, other, 10_000_000, 100, 1),         # resting order hit by someone: maker
            log(w, other, 10_000_000, 100, 1),         # duplicate log ignored
            log(other, w, 99_000_000, 101, 2)]         # someone else's order (w took it): not w's fill
    rows = fill_role_rows(logs, {w})
    assert rows == [(w, 100, 10.0, 30.0, 1, 1)]
    cfg = {**SELECTION_DEFAULTS, "maker_scan_days": 1, "maker_min_fills": 2}
    calls = []

    def scan(ws, a, b):
        calls.append((tuple(ws), a, b))
        return [(w, b, 6.0, 2.0, 3, 1)]
    db = tmp_path / "h.sqlite"
    keep = int(86400 / history.POLYGON_BLOCK_SECONDS)
    out = history.update_fill_roles(db, [w.upper().replace("0X", "0x")], cfg, 100_000, scan)
    assert calls == [((w,), 100_000 - keep, 100_000)] and abs(out[w]["maker_share"] - 0.75) < 1e-9
    out = history.update_fill_roles(db, [w], cfg, 100_500, scan)
    assert calls[1] == ((w,), 100_001, 100_500) and abs(out[w]["maker_share"] - 0.75) < 1e-9
    assert history.maker_share(history.connect(db), "0x" + "c" * 40, cfg)["maker_share"] is None  # unknown


def test_style_rules_exclude_market_makers_and_report_them():
    from copytrade.models import WhaleTarget
    from copytrade.tracker import qualification_failures, select_copy_targets
    base = {"settled": 200, "wins": 120, "win_rate": 0.6, "settled_pnl": 900.0, "roi": 0.10, "net_pnl": 900.0,
            "top3_share": 0.2, "entries_7d": 60, "active_days": 25, "high_price_usd_share": 0.05, "truncated": False}
    good_h = {"active_months": 10, "active_last_month": True, "history_pnl": 5000.0, "median_monthly": 0.05,
              "mean_monthly": 0.05, "positive_month_share": 0.8, "two_sided_ratio": 0.05, "buys_per_week": 80,
              "maker_share": None}
    assert qualification_failures({**base, "history": good_h}) == []  # unknown maker share never excludes
    cfg = {"max_two_sided_ratio": 0.3, "max_buys_per_week": 300, "max_maker_share": 0.5}
    assert qualification_failures({**base, "history": {**good_h, "two_sided_ratio": 0.4, "buys_per_week": 900,
                                                       "maker_share": 0.9}}, cfg) == ["two_sided", "buys_per_week", "maker_share"]
    wallets = {"0x" + c * 40: n for c, n in (("1", "Directional"), ("2", "MarketMaker"))}

    def fake_http(url, timeout=None):
        return {"data": [{"user_id": a, "user_name": n, "pnl": "1000"} for a, n in wallets.items()]}
    hist = {a: dict(good_h) for a in wallets}
    hist["0x" + "2" * 40].update(two_sided_ratio=0.45, buys_per_week=2500)
    report = {}
    picked = select_copy_targets(config={**cfg, "leaderboard_periods": ["month"], "leaderboard_sorts": ["PNL"]},
                                 http_json=fake_http, stats_fn=lambda a, max_pages=None: dict(base), report=report,
                                 history_fn=lambda addrs: {a.lower(): hist[a.lower()] for a in addrs},
                                 maker_fn=lambda addrs: {a.lower(): {"maker_share": 0.2} for a in addrs})
    assert [w.name for w in picked] == ["Directional"]
    assert picked[0].maker_share == 0.2 and picked[0].two_sided_ratio == 0.05 and picked[0].buys_per_week == 80
    assert report["style_excluded"] == {"two_sided": 1, "buys_per_week": 1, "maker_share": 0}
    ex = report["style_excluded_wallets"][0]
    assert ex["name"] == "MarketMaker" and ex["wallet"] == "0x2222…2222" and ex["failed"] == ["two_sided", "buys_per_week"]
    assert WhaleTarget("0x1", "x").maker_share is None  # caches written before these fields still load


def _group_market(cond, yes, no, neg=False, event="ev1"):
    return N(condition_id=cond, state=N(neg_risk=neg, closed=False), events=(N(id=event),),
             outcomes=N(yes=N(token_id=yes, price=D("0.5")), no=N(token_id=no, price=D("0.5"))))


class _GroupClient:
    def __init__(self, markets):
        self.markets = markets

    def list_markets(self, clob_token_ids=(), **kwargs):
        return [m for m in self.markets if clob_token_ids[0] in (m.outcomes.yes.token_id, m.outcomes.no.token_id)]


def test_two_sided_guard_skips_both_legs_of_a_batch_and_counts(tmp_path, monkeypatch, capsys):
    import venue
    from copytrade import executor
    conn = store.connect(tmp_path / "guard.sqlite")
    now = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)
    client = _GroupClient([_group_market("c1", "yes1", "no1"), _group_market("c2", "yes2", "no2")])
    submitted = []
    monkeypatch.setattr(venue, "quote", lambda c, t: dict(bid=D("0.49"), ask=D("0.50"), tick=D("0.01"), min_size=D("5")))
    monkeypatch.setattr(executor, "submit", lambda trade, *a, **k: (submitted.append(trade.token_id), setattr(trade, "phase", "blocked")))
    buy = lambda tok, tx: Signal(whale_address="0xW", whale_name="W", side="BUY", token_id=tok, price=D("0.5"),
                                 shares=D("10"), tx_hash=tx, timestamp=now)
    cfg = {"mode": "mirror", "skip_live_events": False}
    process_copy_signals(conn, client, [buy("yes1", "t1"), buy("no1", "t1"), buy("yes2", "t2")], cfg, now,
                         tracked_since={"0xw": now.timestamp() - 60})
    assert submitted == ["yes2"]  # neither leg of c1 is copied; the one-sided market is
    assert executor.GUARD_SKIPS["two_sided"] == 2
    out = capsys.readouterr().out
    assert out.count("two-sided, wallet also bought another outcome of this market") == 2
    row = conn.execute("SELECT reason FROM candidates WHERE token_id='no1'").fetchone()
    assert "Rejected: two-sided" in row[0]


def test_two_sided_guard_uses_holdings_since_and_neg_risk_events():
    from copytrade import executor
    now = time.time()
    client = _GroupClient([_group_market("c1", "yes1", "no1"),
                           _group_market("e-a", "a-yes", "a-no", neg=True, event="elect"),
                           _group_market("e-b", "b-yes", "b-no", neg=True, event="elect")])
    sig = lambda tok: Signal(whale_address="0xW", whale_name="W", side="BUY", token_id=tok, price=D("0.5"),
                             shares=D("10"), tx_hash="t", timestamp=datetime.fromtimestamp(now, tz=UTC))
    asked = []

    def positions(address, condition_id=None, event_id=None, status="OPEN"):
        asked.append((condition_id, event_id, status))
        if status == "OPEN":
            return [{"token_id": "no1", "current_size": 12}] if condition_id == "c1" else []
        return [{"token_id": "a-yes", "last_event_at": now - 10}] if event_id == "elect" else []
    assert "holds another outcome of this market" in executor.two_sided_conflict(client, sig("yes1"), now - 3600, positions)
    # neg-risk: grouped by event; a closed position traded after tracked_since conflicts, before it does not
    assert "since tracked" in executor.two_sided_conflict(client, sig("b-yes"), now - 3600, positions)
    assert executor.two_sided_conflict(client, sig("b-yes"), now - 5, positions) is None
    assert ("c1", None, "OPEN") in asked and (None, "elect", "CLOSED") in asked
    # unknown market or unknown positions: never blocks
    assert executor.two_sided_conflict(_GroupClient([]), sig("zzz"), now, positions) is None
    assert executor.two_sided_conflict(client, sig("yes1"), now, lambda *a, **k: None) is None


def test_mirror_buy_skipped_at_or_above_max_copy_price(tmp_path, monkeypatch):
    import venue
    from copytrade.executor import GUARD_SKIPS
    conn = store.connect(tmp_path / "maxprice.sqlite")
    now = datetime(2026, 11, 13, 0, 0, 0, tzinfo=UTC)
    conn.execute("INSERT OR REPLACE INTO runtime_state VALUES ('collateral_balance', '100.00')")
    monkeypatch.setattr(venue, "quote", lambda c, t: dict(bid=D("0.98"), ask=D("0.99"), tick=D("0.01"), min_size=D("5")))
    _fill_venue(monkeypatch, "tok", "BUY", "0.98")
    cfg = {**MIRROR, "max_copy_price": 0.99}
    sig = Signal(whale_address="0xWhale", whale_name="W", side="BUY", token_id="tok", price=D("0.98"),
                 shares=D("100"), tx_hash="tx-x")
    assert execute_copy_buy(conn, None, sig, cfg, now) is None  # limit 0.98 + 1 tick = 0.99
    assert GUARD_SKIPS["max_price"] == 1
    row = conn.execute("SELECT reason FROM candidates WHERE token_id = 'tok'").fetchone()
    assert "max_copy_price" in row[0]
    sig2 = Signal(whale_address="0xWhale", whale_name="W", side="BUY", token_id="tok", price=D("0.97"),
                  shares=D("100"), tx_hash="tx-y")
    trade = execute_copy_buy(conn, None, sig2, cfg, now)  # limit 0.98 < 0.99: copied
    assert trade is not None and trade.price_bound == D("0.98")
