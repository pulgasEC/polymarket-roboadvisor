"""Tests for ops snapshot builder and CloudKit contract validation."""

from datetime import datetime, timezone
from decimal import Decimal

from ops.snapshot import (
    build_snapshot_v2,
    get_latest_snapshot_v2,
    save_snapshot_v2,
    serialize_snapshot,
)
from scripts.contract_data import validate
import store

UTC = timezone.utc


def test_build_snapshot_v2_strictly_satisfies_contract_shape(tmp_path):
    db_path = tmp_path / "test.sqlite"
    conn = store.connect(db_path)
    now = datetime(2026, 10, 6, 12, 0, 0, tzinfo=UTC)

    # Insert sample candidate and fill
    with conn:
        conn.execute(
            "INSERT INTO candidates VALUES (?, ?, ?, ?, ?)",
            ("tok-1", "pass", "Will BTC reach 100k?", "YES", "High confidence"),
        )
        conn.execute(
            "INSERT INTO buy_fills VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("fill-1", "tok-1", "YES", "10", "0.55", "0.20", "0.80", now.isoformat()),
        )
    conn.close()

    snapshot = build_snapshot_v2(db_path, now=now)

    # Validate against central contract shape
    validate("cloudkit_control_snapshot", snapshot)

    assert snapshot["schema_version"] == 2
    assert snapshot["execution"]["mode"] == "live"
    assert snapshot["execution"]["paused"] is False
    assert snapshot["runtime"]["health"] == "healthy"
    assert snapshot["runtime"]["loadout_complete"] is True
    assert snapshot["wallet_summary"]["equity"] == Decimal("5.50")
    assert len(snapshot["open_positions"]) == 1
    assert snapshot["open_positions"][0]["market_slug"] == "tok-1"
    assert len(snapshot["recent_fills"]) == 1
    assert snapshot["recent_fills"][0]["market_slug"] == "tok-1"
    assert len(snapshot["recent_decisions"]) == 1


def test_save_and_get_latest_snapshot_v2(tmp_path):
    db_path = tmp_path / "test.sqlite"
    now = datetime(2026, 10, 6, 12, 0, 0, tzinfo=UTC)
    snapshot = build_snapshot_v2(db_path, now=now)

    # Save snapshot
    save_snapshot_v2(db_path, snapshot)

    # Read back snapshot
    loaded = get_latest_snapshot_v2(db_path)
    assert loaded is not None
    assert loaded["schema_version"] == 2
    assert loaded["execution"]["mode"] == "live"
    assert loaded["runtime"]["headline"] == "Running"
    assert loaded["wallet_summary"]["equity"] == 0.0


def test_serialize_snapshot_json(tmp_path):
    db_path = tmp_path / "test.sqlite"
    now = datetime(2026, 10, 6, 12, 0, 0, tzinfo=UTC)
    snapshot = build_snapshot_v2(db_path, now=now)

    raw_json = serialize_snapshot(snapshot)
    assert "schema_version" in raw_json
    assert "2026-10-06T12:00:00+00:00" in raw_json


def test_snapshot_uses_stored_collateral_not_a_thousand_placeholder(tmp_path):
    import store
    from decimal import Decimal as D
    db_path = tmp_path / "live.sqlite"
    conn = store.connect(db_path)
    conn.execute("INSERT OR REPLACE INTO runtime_state VALUES ('collateral_balance', ?)", ("5.34",))
    conn.commit()
    conn.close()
    snapshot = build_snapshot_v2(db_path, now=datetime(2026, 10, 6, 12, 0, 0, tzinfo=UTC))
    assert snapshot["wallet_summary"]["equity"] == Decimal("5.34")
    assert snapshot["wallet_summary"]["equity"] != 1000.0


class _Wallet:
    """Live-style client: `value` is positions only, balance in micro-USDC."""

    def __init__(self, positions_value, cash):
        self._positions_value = positions_value
        self._cash = cash

    def get_portfolio_value(self, **kwargs):
        from types import SimpleNamespace
        return SimpleNamespace(value=self._positions_value)

    def get_balance_allowance(self, asset_type="COLLATERAL", **kwargs):
        from types import SimpleNamespace
        return SimpleNamespace(balance=str(int(Decimal(self._cash) * 1000000)))


def test_live_snapshot_equity_is_collateral_plus_positions_value(tmp_path):
    snapshot = build_snapshot_v2(tmp_path / "live.sqlite", client=_Wallet("0.06", "0.44"),
                                 now=datetime(2026, 11, 12, 13, 0, tzinfo=UTC))
    assert snapshot["execution"]["mode"] == "live"
    assert snapshot["wallet_summary"]["collateral_balance"] == Decimal("0.44")
    assert snapshot["wallet_summary"]["equity"] == Decimal("0.50")


def test_shadow_snapshot_counts_cash_once_and_reports_shadow_mode(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from shadow import ShadowClient
    db_path = tmp_path / "shadow.sqlite"
    store.connect(db_path).close()
    client = ShadowClient(market_client=None, starting_cash=Decimal("289.44"))
    monkeypatch.setattr(client, "get_portfolio_value", lambda **kw: SimpleNamespace(
        value=Decimal("433.44"), cash=Decimal("289.44"), holdings_value=Decimal("144.00")))
    snapshot = build_snapshot_v2(db_path, client=client, now=datetime(2026, 11, 12, 13, 0, tzinfo=UTC))
    assert snapshot["execution"]["mode"] == "shadow"
    assert snapshot["wallet_summary"]["collateral_balance"] == Decimal("289.44")
    assert snapshot["wallet_summary"]["equity"] == Decimal("433.44")


def test_snapshot_reuses_the_cycle_portfolio_value_instead_of_quoting_holdings_again(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from shadow import ShadowClient
    db_path = tmp_path / "shadow.sqlite"
    store.connect(db_path).close()
    client = ShadowClient(market_client=None, starting_cash=Decimal("289.44"))
    calls = []
    monkeypatch.setattr(client, "get_portfolio_value", lambda **kw: calls.append(1))
    port = SimpleNamespace(value=Decimal("433.44"), cash=Decimal("289.44"), holdings_value=Decimal("144.00"))
    snapshot = build_snapshot_v2(db_path, client=client, now=datetime(2026, 11, 12, 13, 0, tzinfo=UTC), portfolio=port)
    assert calls == []
    assert snapshot["wallet_summary"]["equity"] == Decimal("433.44")


def test_shadow_snapshot_with_no_holdings_is_just_cash(tmp_path):
    db_path = tmp_path / "shadow.sqlite"
    store.connect(db_path).close()
    from shadow import ShadowClient
    client = ShadowClient(market_client=None, starting_cash=Decimal("500"))
    snapshot = build_snapshot_v2(db_path, client=client, now=datetime(2026, 11, 12, 13, 0, tzinfo=UTC))
    assert snapshot["wallet_summary"]["equity"] == Decimal("500.00")


def test_snapshot_age_and_ops_fallback_only_when_stale(tmp_path):
    from ops.__main__ import snapshot_due
    from ops.snapshot import snapshot_age_seconds
    db_path = tmp_path / "live.sqlite"
    store.connect(db_path).close()
    assert snapshot_age_seconds(db_path) is None
    assert snapshot_due(str(db_path), 180) is True
    fresh = datetime.now(UTC)
    save_snapshot_v2(db_path, build_snapshot_v2(db_path, now=fresh))
    assert 0 <= snapshot_age_seconds(db_path) < 60
    assert snapshot_due(str(db_path), 180) is False
    assert snapshot_due(str(db_path), 0) is True
    old = datetime(2026, 1, 1, tzinfo=UTC)
    save_snapshot_v2(db_path, build_snapshot_v2(db_path, now=old))
    assert snapshot_due(str(db_path), 180) is True


def test_ops_logging_quiets_http_clients_and_rotates(tmp_path):
    import logging
    from ops.__main__ import configure_logging, LOG_MAX_BYTES
    log_file = tmp_path / "ops.log"
    configure_logging(str(log_file))
    try:
        assert logging.getLogger("httpx").getEffectiveLevel() == logging.WARNING
        handler = logging.getLogger().handlers[0]
        assert isinstance(handler, logging.handlers.RotatingFileHandler)
        assert handler.maxBytes == LOG_MAX_BYTES
    finally:
        for h in logging.getLogger().handlers:
            h.close()
        logging.getLogger().handlers.clear()
