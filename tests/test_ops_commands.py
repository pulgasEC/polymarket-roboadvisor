"""Tests for ops commands ingress, processing, and engine operator controls."""

from datetime import datetime, timezone
from decimal import Decimal

import engine
from ops.commands import ingest_remote_command, process_operator_commands
import store

D = Decimal
UTC = timezone.utc


def test_ingest_remote_command_validation(tmp_path):
    db_path = tmp_path / "test.sqlite"

    # Valid pause
    res = ingest_remote_command(db_path, "cmd-1", "pause", {})
    assert res["status"] == "ACCEPTED"

    # Invalid action
    res = ingest_remote_command(db_path, "cmd-2", "invalid_action", {})
    assert res["status"] == "REJECTED"

    # forceClose without slug
    res = ingest_remote_command(db_path, "cmd-3", "forceClose", {})
    assert res["status"] == "REJECTED"

    # forceClose with slug
    res = ingest_remote_command(db_path, "cmd-4", "forceClose", {"market_slug": "tok-1"})
    assert res["status"] == "ACCEPTED"


def test_process_operator_commands_pauses_and_resumes(tmp_path):
    db_path = tmp_path / "test.sqlite"
    conn = store.connect(db_path)

    # Initially not paused
    assert store.is_paused(conn) is False

    # Ingest pause
    ingest_remote_command(db_path, "cmd-pause", "pause", {})
    processed = process_operator_commands(db_path, connection=conn)
    assert processed == ["cmd-pause"]
    assert store.is_paused(conn) is True

    # Ingest resume
    ingest_remote_command(db_path, "cmd-resume", "resume", {})
    processed = process_operator_commands(db_path, connection=conn)
    assert processed == ["cmd-resume"]
    assert store.is_paused(conn) is False
    conn.close()


def test_engine_submit_blocks_when_paused(tmp_path):
    db_path = tmp_path / "test.sqlite"
    conn = store.connect(db_path)
    store.set_state(conn, "weekly_loss_limit", D("100"))

    trade = engine.Trade(
        token_id="tok-buy",
        direction="BUY",
        budget=D("10"),
        price_bound=D("0.50"),
        sl_price=D("0.20"),
        tp_price=D("0.80"),
        screening_result="pass",
    )

    # When paused
    store.set_paused(conn, True)
    engine.submit(trade, client=None, connection=conn)
    assert trade.phase == "blocked"
    assert "paused" in trade.reason.lower()

    # When unpaused
    store.set_paused(conn, False)
    trade.phase = "new"
    submitted_calls = []

    def mock_submit(client, **kwargs):
        submitted_calls.append(kwargs)
        return {"ok": True, "order_id": "ord-1", "trade_ids": ["tr-1"]}

    engine.submit(trade, client=None, connection=conn, submit_order=mock_submit)
    assert trade.phase == "pending"
    assert len(submitted_calls) == 1
    conn.close()


def test_force_close_triggers_exit_in_engine_tick(tmp_path):
    db_path = tmp_path / "test.sqlite"
    conn = store.connect(db_path)
    now = datetime(2026, 10, 6, 12, 0, 0, tzinfo=UTC)

    # Buy and confirm a position
    buy_trade = engine.Trade(
        token_id="tok-held",
        direction="BUY",
        budget=D("10"),
        price_bound=D("0.50"),
        sl_price=D("0.20"),
        tp_price=D("0.80"),
        screening_result="pass",
        order_id="ord-buy",
        phase="confirmed",
        fills=[
            {
                "trade_id": "fill-1",
                "shares": D("20"),
                "execution_price": D("0.50"),
                "executed_at": now,
            }
        ],
    )
    store.save_fills(conn, buy_trade)

    # Set force close for this token
    store.set_state(conn, "force_close:tok-held", "true")

    markets = [
        {
            "question": "Test Market",
            "outcomes": [
                {
                    "token_id": "tok-held",
                    "option": "YES",
                    "ask": D("0.55"),
                    "bid": D("0.52"),  # Bid is between SL (0.20) and TP (0.80), normal SL/TP would NOT trigger
                    "tick": D("0.01"),
                    "min_size": D("1"),
                }
            ],
        }
    ]

    mock_orders = []

    def mock_venue_submit(client, **kwargs):
        mock_orders.append(kwargs)
        return {"ok": True, "order_id": "exit-1", "trade_ids": ["exit-fill-1"]}


    class FakeClient:
        pass

    attempts = engine.tick(
        connection=conn,
        client=FakeClient(),
        scorer=lambda m: [0.5],
        markets=markets,
        amount_per_buy=D("10"),
        weekly_loss_limit=D("100"),
        now=now,
    )

    # Force close should have triggered a SELL attempt
    sell_attempts = [a for a in attempts if a.direction == "SELL" and a.token_id == "tok-held"]
    assert len(sell_attempts) == 1
    assert sell_attempts[0].direction == "SELL"
    # force_close stays armed until a sell is confirmed/recorded
    assert store.is_force_closed(conn, "tok-held") is True
    conn.close()


def test_force_close_resolves_slug_and_question_matching(tmp_path):
    db_path = tmp_path / "test.sqlite"
    conn = store.connect(db_path)
    now = datetime(2026, 10, 6, 12, 0, 0, tzinfo=UTC)

    with conn:
        conn.execute(
            "INSERT INTO candidates VALUES (?, ?, ?, ?, ?)",
            ("tok-juve", "pass", "Will Juventus win Serie A?", "No", "Good value"),
        )
        conn.execute(
            "INSERT INTO buy_fills VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("fill-j", "tok-juve", "No", "2.25", "0.88", "0.70", "0.95", now.isoformat()),
        )

    # Ingest command with human slug "juventus"
    ingest_remote_command(db_path, "cmd-fc-1", "forceClose", {"slug": "Juventus"})
    process_operator_commands(db_path, connection=conn)

    assert store.is_force_closed(conn, "tok-juve") is True
    assert store.is_force_closed(conn, "Juventus") is True
    conn.close()


def test_force_close_small_lot_below_min_size(tmp_path):
    db_path = tmp_path / "test.sqlite"
    conn = store.connect(db_path)
    now = datetime(2026, 10, 6, 12, 0, 0, tzinfo=UTC)

    buy_trade = engine.Trade(
        token_id="tok-fractional",
        direction="BUY",
        budget=D("2.5"),
        price_bound=D("0.88"),
        sl_price=D("0.70"),
        tp_price=D("0.95"),
        screening_result="pass",
        order_id="ord-buy-frac",
        phase="confirmed",
        fills=[
            {
                "trade_id": "fill-frac",
                "shares": D("2.50"),
                "execution_price": D("0.88"),
                "executed_at": now,
            }
        ],
    )
    store.save_fills(conn, buy_trade)
    store.set_state(conn, "force_close:tok-fractional", "true")

    markets = [
        {
            "question": "GA-13 Election",
            "outcomes": [
                {
                    "token_id": "tok-fractional",
                    "option": "No",
                    "ask": D("0.96"),
                    "bid": D("0.95"),
                    "tick": D("0.01"),
                    "min_size": D("5"),  # min_size is 5, but held shares is only 2.5
                }
            ],
        }
    ]

    class FakeClient:
        pass

    attempts = engine.tick(
        connection=conn,
        client=FakeClient(),
        scorer=lambda m: [0.9],
        markets=markets,
        amount_per_buy=D("10"),
        weekly_loss_limit=D("100"),
        now=now,
    )

    sell_attempts = [a for a in attempts if a.direction == "SELL" and a.token_id == "tok-fractional"]
    assert len(sell_attempts) == 1
    assert sell_attempts[0].shares == D("2.50")
    conn.close()


def test_force_close_held_position_not_in_discovery_markets(tmp_path):
    db_path = tmp_path / "test.sqlite"
    conn = store.connect(db_path)
    now = datetime(2026, 10, 6, 12, 0, 0, tzinfo=UTC)

    # Position in DB
    with conn:
        conn.execute(
            "INSERT INTO candidates VALUES (?, ?, ?, ?, ?)",
            ("tok-missing", "pass", "Missing Market Title", "No", ""),
        )
        conn.execute(
            "INSERT INTO buy_fills VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("fill-m", "tok-missing", "No", "3.0", "0.50", "0.20", "0.80", now.isoformat()),
        )

    store.set_state(conn, "force_close:tok-missing", "true")

    class FakeBook:
        bids = [type("Level", (), {"price": D("0.60"), "size": D("10")})()]
        tick_size = D("0.01")
        min_order_size = D("1")

    class FakeClient:
        def get_order_book(self, token_id):
            return FakeBook()

    # tick called with empty markets list (e.g. discovery missed the market)
    attempts = engine.tick(
        connection=conn,
        client=FakeClient(),
        scorer=lambda m: [0.5],
        markets=[],
        amount_per_buy=D("10"),
        weekly_loss_limit=D("100"),
        now=now,
    )

    sell_attempts = [a for a in attempts if a.direction == "SELL" and a.token_id == "tok-missing"]
    assert len(sell_attempts) == 1
    assert sell_attempts[0].shares == D("3.0")
    assert sell_attempts[0].price_bound == D("0.60")
    conn.close()


def test_sync_onchain_positions_imports_venue_lots(tmp_path):
    db_path = tmp_path / "test.sqlite"
    conn = store.connect(db_path)
    import queries

    class Position:
        token_id = "tok-chain-1"
        current_size = D("4.5")
        avg_price = D("0.75")
        outcome = "No"
        title = "On-Chain Election Market"
        status = "OPEN"

    class ClientWithPositions:
        def list_positions(self):
            return [Position()]

    engine.sync_onchain_positions(conn, ClientWithPositions())

    holdings = queries.holdings(conn)
    assert len(holdings) == 1
    assert holdings[0]["token_id"] == "tok-chain-1"
    assert holdings[0]["shares"] == D("4.5")
    assert holdings[0]["average_purchase_price"] == D("0.75")
    conn.close()


def test_sync_onchain_positions_uses_actual_venue_sell_trade_price(tmp_path):
    db_path = tmp_path / "test_exit.sqlite"
    conn = store.connect(db_path)

    # Existing buy lot in SQLite
    conn.execute(
        "INSERT INTO buy_fills VALUES ('buy-1', 'tok-exit-1', 'Yes', '10.0', '0.05', '0.04', '0.10', '2026-10-01T00:00:00+00:00')"
    )

    class Trade:
        asset_id = "tok-exit-1"
        side = "SELL"
        price = D("0.07")

    class ClientWithSoldPosition:
        def list_positions(self):
            return []

        def list_account_trades(self):
            return [Trade()]

    engine.sync_onchain_positions(conn, ClientWithSoldPosition())

    rows = conn.execute("SELECT shares, execution_price FROM sell_fills WHERE token_id = 'tok-exit-1'").fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "10.0"
    assert rows[0][1] == "0.07"
    conn.close()
