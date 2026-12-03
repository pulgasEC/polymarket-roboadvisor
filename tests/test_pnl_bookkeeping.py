"""P&L window, remaining-cost marks, on-chain price recovery, and bookkeeping repair."""
from datetime import datetime, timezone, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import engine
import queries
import store
from ops.snapshot import build_snapshot_v2
from scripts.repair_bookkeeping import match_prices, repair, effective_price

UTC = timezone.utc
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
DEPOSIT = datetime(2026, 12, 1, 7, 59, 26, tzinfo=UTC)


def _insert_buy(conn, fill_id, token, option, shares, price, when, sl=None, tp=None):
    conn.execute(
        "INSERT INTO buy_fills VALUES (?,?,?,?,?,?,?,?)",
        (fill_id, token, option, str(shares), str(price), sl, tp, when.isoformat()),
    )


def _insert_sell(conn, fill_id, buy_id, token, shares, price, when):
    conn.execute(
        "INSERT INTO sell_fills VALUES (?,?,?,?,?,?)",
        (fill_id, buy_id, token, str(shares), str(price), when.isoformat()),
    )


def test_realized_pnl_ignores_fills_before_the_bankroll_start(tmp_path):
    conn = store.connect(tmp_path / "pnl.sqlite")
    old = datetime(2026, 10, 10, 12, 0, tzinfo=UTC)
    _insert_buy(conn, "old-b", "old", "Yes", "5", "0.40", old)
    _insert_sell(conn, "old-s", "old-b", "old", "5", "0.80", old + timedelta(hours=1))
    _insert_buy(conn, "new-b", "new", "Yes", "5", "0.50", DEPOSIT + timedelta(minutes=5))
    _insert_sell(conn, "new-s", "new-b", "new", "5", "0.20", DEPOSIT + timedelta(hours=2))
    conn.commit()
    assert queries.realized_pnl(conn) == D("0.5")  # +2.00 old, -1.50 new
    assert queries.realized_pnl(conn, since=DEPOSIT) == D("-1.50")


def test_realized_pnl_compares_mixed_timezone_offsets(tmp_path):
    conn = store.connect(tmp_path / "tz.sqlite")
    # 07:30 UTC stored as 08:30+01, which is before 07:59 UTC
    early = "2026-12-01T08:30:00+01:00"
    late = "2026-12-01T08:10:00+00:00"
    conn.execute(
        "INSERT INTO buy_fills VALUES (?,?,?,?,?,?,?,?)",
        ("b1", "t", "Yes", "5", "0.40", None, None, early),
    )
    conn.execute(
        "INSERT INTO sell_fills VALUES (?,?,?,?,?,?)",
        ("s1", "b1", "t", "5", "0.10", early),
    )
    conn.execute(
        "INSERT INTO buy_fills VALUES (?,?,?,?,?,?,?,?)",
        ("b2", "u", "Yes", "5", "0.40", None, None, late),
    )
    conn.execute(
        "INSERT INTO sell_fills VALUES (?,?,?,?,?,?)",
        ("s2", "b2", "u", "5", "0.80", late),
    )
    conn.commit()
    assert queries.realized_pnl(conn, since=DEPOSIT) == D("2.00")


def test_snapshot_realized_uses_pnl_since_and_remaining_cost(tmp_path):
    db = tmp_path / "snap.sqlite"
    conn = store.connect(db)
    old = datetime(2026, 11, 1, tzinfo=UTC)
    _insert_buy(conn, "old-b", "old", "Yes", "5", "0.40", old)
    _insert_sell(conn, "old-s", "old-b", "old", "5", "0.90", old + timedelta(hours=1))
    # FIFO: 2 @ 0.40 + 3 @ 0.50, sell 3, remaining 2 @ 0.50
    _insert_buy(conn, "lot-a", "tok", "Yes", "2", "0.40", DEPOSIT + timedelta(minutes=1))
    _insert_buy(conn, "lot-b", "tok", "Yes", "3", "0.50", DEPOSIT + timedelta(minutes=2))
    _insert_sell(conn, "s-a", "lot-a", "tok", "2", "0.60", DEPOSIT + timedelta(minutes=3))
    _insert_sell(conn, "s-b", "lot-b", "tok", "1", "0.60", DEPOSIT + timedelta(minutes=3))
    conn.execute("INSERT OR REPLACE INTO runtime_state VALUES ('pnl_since', ?)", (DEPOSIT.isoformat(),))
    conn.execute("INSERT OR REPLACE INTO runtime_state VALUES ('collateral_balance', '10')")
    conn.execute("INSERT INTO candidates VALUES (?,?,?,?,?)", ("tok", "pass", "Live market", "Yes", ""))
    conn.commit()
    conn.close()

    snapshot = build_snapshot_v2(db, now=NOW)
    # Remaining 2 @ 0.50 = $1.00 stake, marked at cost (no book) -> upnl 0
    # Realized this bankroll: sold 2*(0.60-0.40)+1*(0.60-0.50)=0.40+0.10=0.50
    # Old +2.50 is excluded
    assert snapshot["pnl_summary"]["realized_pnl"] == D("0.50")
    assert len(snapshot["open_positions"]) == 1
    assert snapshot["open_positions"][0]["stake"] == D("1.00")
    assert snapshot["pnl_summary"]["unrealized_pnl"] == D("0.00")
    assert snapshot["pnl_summary"]["total_pnl"] == D("0.50")


def test_snapshot_marks_open_lots_at_the_venue_price(tmp_path):
    db = tmp_path / "mark.sqlite"
    conn = store.connect(db)
    _insert_buy(conn, "b", "tok", "Yes", "10", "0.40", DEPOSIT)
    conn.execute("INSERT INTO candidates VALUES (?,?,?,?,?)", ("tok", "pass", "Marked market", "Yes", ""))
    conn.execute("INSERT OR REPLACE INTO runtime_state VALUES ('pnl_since', ?)", (DEPOSIT.isoformat(),))
    conn.commit()
    conn.close()

    class Pos:
        token_id = "tok"
        current_size = D("10")
        current_price = D("0.25")
        current_value = D("2.50")
        status = "OPEN"

    class Client:
        def list_positions(self):
            return [Pos()]

        def get_portfolio_value(self, **kwargs):
            return SimpleNamespace(holdings_value=D("2.50"), value=D("2.50"))

        def get_balance_allowance(self, asset_type="COLLATERAL", **kwargs):
            return SimpleNamespace(balance="1500000")  # $1.50

    snapshot = build_snapshot_v2(db, client=Client(), now=NOW)
    pos = snapshot["open_positions"][0]
    assert pos["stake"] == D("4.00")
    assert pos["current_price"] == D("0.250")
    assert pos["unrealized_pnl"] == D("-1.50")
    assert snapshot["pnl_summary"]["unrealized_pnl"] == D("-1.50")
    assert snapshot["pnl_summary"]["realized_pnl"] == D("0.00")


def test_snapshot_total_pnl_is_equity_minus_the_live_deposit(tmp_path):
    db = tmp_path / "live.sqlite"
    conn = store.connect(db)
    conn.execute("INSERT OR REPLACE INTO runtime_state VALUES ('bankroll_principal', '100.64')")
    conn.execute("INSERT OR REPLACE INTO runtime_state VALUES ('pnl_since', ?)", (DEPOSIT.isoformat(),))
    conn.commit()
    conn.close()

    class Wallet:
        def get_portfolio_value(self, **kwargs):
            return SimpleNamespace(holdings_value=D("86.06"), value=D("86.06"))

        def get_balance_allowance(self, asset_type="COLLATERAL", **kwargs):
            return SimpleNamespace(balance="140000")  # $0.14

    snapshot = build_snapshot_v2(db, client=Wallet(), now=NOW)
    assert snapshot["wallet_summary"]["equity"] == D("86.20")
    assert snapshot["pnl_summary"]["total_pnl"] == D("-14.44")
    assert snapshot["pnl_summary"]["realized_pnl"] + snapshot["pnl_summary"]["unrealized_pnl"] == snapshot["pnl_summary"]["total_pnl"]


def test_sync_uses_buy_vwap_when_the_venue_omits_avg_price(tmp_path):
    conn = store.connect(tmp_path / "vwap.sqlite")

    class Position:
        token_id = "tok-new"
        current_size = D("5")
        outcome = "Bulls"
        title = "Knicks vs Bulls"
        status = "OPEN"
        # no avg_price

    class Trade:
        asset_id = "tok-new"
        side = "BUY"
        size = D("5")
        price = D("0.27")

    class Client:
        def list_positions(self):
            return [Position()]

        def list_account_trades(self):
            return [Trade()]

    engine.sync_onchain_positions(conn, Client())
    holdings = queries.holdings(conn)
    assert len(holdings) == 1
    assert holdings[0]["average_purchase_price"] == D("0.27")


def test_sync_does_not_invent_a_half_dollar_price(tmp_path):
    conn = store.connect(tmp_path / "noprice.sqlite")

    class Position:
        token_id = "tok-unknown"
        current_size = D("5")
        outcome = "Yes"
        title = "Unknown"
        status = "OPEN"

    class Client:
        def list_positions(self):
            return [Position()]

    engine.sync_onchain_positions(conn, Client())
    assert queries.holdings(conn) == []


def test_sync_records_a_resolved_position_at_settlement_without_a_sell_trade(tmp_path):
    conn = store.connect(tmp_path / "settle.sqlite")
    _insert_buy(conn, "buy-1", "tok-dead", "Yes", "10", "0.40", DEPOSIT)
    conn.commit()

    class Position:
        token_id = "tok-dead"
        current_size = D("10")
        current_price = D("0")
        status = "REDEEMABLE"
        outcome = "Yes"
        title = "Resolved market"

    class Client:
        def list_positions(self):
            return [Position()]

        def list_account_trades(self):
            return []

    engine.sync_onchain_positions(conn, Client())
    rows = list(conn.execute("SELECT shares, execution_price FROM sell_fills WHERE token_id='tok-dead'"))
    assert len(rows) == 1
    assert rows[0][0] == "10"
    assert rows[0][1] == "0"
    assert queries.holdings(conn, "tok-dead") == []
    assert queries.realized_pnl(conn, since=DEPOSIT) == D("-4.00")


def test_repair_script_sets_the_window_and_fee_inclusive_prices(tmp_path):
    db = tmp_path / "repair.sqlite"
    conn = store.connect(db)
    _insert_buy(conn, "onchain:stars", "tok-stars", "Stars", "5", "0.50", DEPOSIT)
    _insert_buy(conn, "albot-1", "tok-albot", "Radu Albot", "5", "0.58", DEPOSIT)
    _insert_sell(conn, "albot-s", "albot-1", "tok-albot", "5", "0.74", DEPOSIT + timedelta(hours=1))
    conn.commit()

    trades = [
        dict(token_id="tok-stars", side="BUY", type="TRADE", shares="5", usdc="3.1589", timestamp=DEPOSIT.isoformat()),
        dict(token_id="tok-albot", side="BUY", type="TRADE", shares="5", usdc="2.9609", timestamp=DEPOSIT.isoformat()),
        dict(token_id="tok-albot", side="SELL", type="TRADE", shares="5", usdc="3.6519", timestamp=(DEPOSIT + timedelta(hours=1)).isoformat()),
    ]
    report = repair(conn, trades, principal="100.64", pnl_since=DEPOSIT, apply=True)
    conn.commit()
    assert len(report["updates"]) == 3
    assert queries.bankroll_principal(conn) == D("100.64")
    assert queries.pnl_since(conn) == DEPOSIT
    stars = queries.holdings(conn, "tok-stars")[0]
    assert stars["average_purchase_price"] == effective_price("3.1589", "5")
    # Albot realized uses fee-inclusive buy and sell
    expected = D("5") * (effective_price("3.6519", "5") - effective_price("2.9609", "5"))
    assert queries.realized_pnl(conn, since=DEPOSIT) == expected


def test_repair_leaves_redeem_prices_and_is_dry_run_by_default(tmp_path):
    conn = store.connect(tmp_path / "dry.sqlite")
    _insert_buy(conn, "b", "tok", "Yes", "5", "0.33", DEPOSIT)
    _insert_sell(conn, "s", "b", "tok", "5", "0", DEPOSIT + timedelta(hours=1))
    conn.commit()
    trades = [
        dict(token_id="tok", side="BUY", type="TRADE", shares="5", usdc="1.70527", timestamp=DEPOSIT.isoformat()),
        dict(token_id="tok", side="SELL", type="REDEEM", shares="5", usdc="0", timestamp=(DEPOSIT + timedelta(hours=1)).isoformat()),
    ]
    report = repair(conn, trades, principal="100.64", pnl_since=DEPOSIT, apply=False)
    assert report["apply"] is False
    assert queries.bankroll_principal(conn) is None
    px = conn.execute("SELECT execution_price FROM buy_fills").fetchone()[0]
    assert px == "0.33"
    # apply updates the buy, leaves the 0 redeem
    report = repair(conn, trades, principal="100.64", pnl_since=DEPOSIT, apply=True)
    conn.commit()
    buy_px = conn.execute("SELECT execution_price FROM buy_fills").fetchone()[0]
    sell_px = conn.execute("SELECT execution_price FROM sell_fills").fetchone()[0]
    assert buy_px == str(effective_price("1.70527", "5"))
    assert sell_px == "0"
    assert match_prices  # imported and used indirectly


def test_repair_splits_one_venue_sell_across_fill_lots(tmp_path):
    conn = store.connect(tmp_path / "split.sqlite")
    for i in range(4):
        _insert_buy(conn, f"b{i}", "tok-albot", "Radu Albot", "5", "0.58", DEPOSIT + timedelta(minutes=i))
        _insert_sell(conn, f"s{i}", f"b{i}", "tok-albot", "5", "0.74", DEPOSIT + timedelta(hours=1))
    conn.commit()
    trades = [
        dict(token_id="tok-albot", side="BUY", type="TRADE", shares="5", usdc="2.9609", timestamp=DEPOSIT.isoformat()),
        dict(token_id="tok-albot", side="BUY", type="TRADE", shares="5", usdc="2.9609", timestamp=(DEPOSIT + timedelta(minutes=1)).isoformat()),
        dict(token_id="tok-albot", side="BUY", type="TRADE", shares="5", usdc="2.9609", timestamp=(DEPOSIT + timedelta(minutes=2)).isoformat()),
        dict(token_id="tok-albot", side="BUY", type="TRADE", shares="5", usdc="2.9609", timestamp=(DEPOSIT + timedelta(minutes=3)).isoformat()),
        dict(token_id="tok-albot", side="SELL", type="TRADE", shares="20", usdc="14.6076", timestamp=(DEPOSIT + timedelta(hours=1)).isoformat()),
    ]
    repair(conn, trades, principal="100.64", pnl_since=DEPOSIT, apply=True)
    conn.commit()
    # 14.6076 - 11.8436 = 2.7640
    assert queries.realized_pnl(conn, since=DEPOSIT).quantize(D("0.0001")) == D("2.7640")
