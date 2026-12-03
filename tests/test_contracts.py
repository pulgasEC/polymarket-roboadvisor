"""Frozen boundary and accounting properties for the central data contract.

The SHA below is deliberately reviewed and updated only alongside an intentional
contract change. Runtime checks then compare the contract to SQLite, Trade, and
the Python import graph so editing the dictionary alone cannot bless drift.
"""
import ast
import hashlib
import json
from dataclasses import MISSING, fields
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

import queries
import store
from engine import Trade


ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = ROOT / "contracts.json"
# Update only after reviewing the corresponding intentional contract change.
FROZEN_CONTRACT_SHA256 = "d4cd73c121d6a4b5c053d4f1b306e58551b841fbcae6df39385eb7f1a7d0b417"


def _contract():
    raw = CONTRACT_PATH.read_bytes()
    assert FROZEN_CONTRACT_SHA256 != "PENDING", "Pin the reviewed contracts.json digest"
    assert hashlib.sha256(raw).hexdigest() == FROZEN_CONTRACT_SHA256, (
        "contracts.json changed; review the data contract and explicitly update its frozen digest"
    )
    return json.loads(raw)


def _sqlite_schema(conn):
    actual = {}
    for (table,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ):
        # contracts.json intentionally omits SQLite's ordinal cid, which is an
        # implementation detail rather than part of the persisted data shape.
        columns = [list(row)[1:] for row in conn.execute(f"PRAGMA table_info('{table}')")]
        foreign_keys = [list(row) for row in conn.execute(f"PRAGMA foreign_key_list('{table}')")]
        actual[table] = {"columns": columns, "foreign_keys": foreign_keys}
    return actual


def _assert_exact_contract(expected, actual, boundary):
    assert actual == expected, f"{boundary} drifted: expected {expected!r}, got {actual!r}"


def _field_default(field):
    if field.default is not MISSING:
        value = field.default
        return str(value) if isinstance(value, Decimal) else value
    if field.default_factory is not MISSING:
        return "<factory>"
    return "<required>"


def _local_imports(source):
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    return imported


def _assert_module_boundary(module, allowed, all_modules):
    actual_local = _local_imports((ROOT / f"{module}.py").read_text()) & all_modules
    _assert_exact_contract(set(allowed), actual_local, f"{module} imports")


def test_contract_file_digest_and_live_sqlite_schema_are_frozen():
    contract = _contract()
    conn = store.connect(":memory:")
    try:
        _assert_exact_contract(contract["tables"], _sqlite_schema(conn), "SQLite schema")
    finally:
        conn.close()


def test_trade_fields_annotations_and_defaults_match_central_contract():
    contract = _contract()["trade"]
    actual_fields = fields(Trade)
    _assert_exact_contract(
        contract["fields"], {field.name: str(field.type) for field in actual_fields}, "Trade fields"
    )
    defaults = {field.name: _field_default(field) for field in actual_fields}
    _assert_exact_contract(
        contract["defaults"], {name: defaults[name] for name in contract["defaults"]}, "Trade defaults"
    )
    assert defaults["screening_result"] == "fail"
    assert defaults["direction"] == "BUY"
    assert defaults["phase"] == "new"


def test_python_local_imports_stay_inside_declared_module_boundaries():
    boundaries = _contract()["boundaries"]
    local_modules = set(boundaries)
    production_modules = {path.stem for path in ROOT.glob("*.py")}
    _assert_exact_contract(local_modules, production_modules, "production module registry")
    for module, allowed in boundaries.items():
        _assert_module_boundary(module, allowed, local_modules)


def _import_roots(source):
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    return imported


def test_vendor_sdk_and_sqlite_import_ownership_is_explicit():
    boundaries = _contract()["boundaries"]
    sdk_owners = {"credentials", "discovery", "venue", "shadow"}
    for module in boundaries:
        imported = _import_roots((ROOT / f"{module}.py").read_text())
        if "polymarket" in imported:
            assert module in sdk_owners, f"{module} imports the vendor SDK outside its allowed owners"
        if "sqlite3" in imported:
            assert module == "store", f"{module} imports sqlite3 outside the storage boundary"


def _confirmed_trade(direction, order, token, shares, price, when):
    return SimpleNamespace(
        token_id=token,
        option="Yes",
        direction=direction,
        sl_price=Decimal(".2"),
        tp_price=Decimal(".8"),
        attempt_id=order,
        order_id=order,
        phase="confirmed",
        fills=[
            {
                "trade_id": "fill-1",
                "shares": Decimal(shares),
                "execution_price": Decimal(price),
                "executed_at": when,
            }
        ],
    )


@pytest.mark.parametrize(
    "first,second,total_sold",
    [
        (first, second, sold)
        for first in range(1, 4)
        for second in range(1, 4)
        for sold in range(first + second + 1)
    ],
)
def test_fifo_accounting_conserves_shares_and_preserves_purchase_facts(
    tmp_path, first, second, total_sold
):
    """Small exhaustive integer grid exercises each FIFO split/whole-lot case."""
    conn = store.connect(tmp_path / "grid.sqlite")
    t0 = datetime(2026, 10, 1, tzinfo=timezone.utc)
    buy_a = _confirmed_trade("BUY", "buy-a", "token", first, ".25", t0)
    buy_b = _confirmed_trade("BUY", "buy-b", "token", second, ".50", t0 + timedelta(seconds=1))
    store.save_fills(conn, buy_a)
    buy_a.phase = "confirmed"
    store.save_fills(conn, buy_a)
    store.save_fills(conn, buy_b)

    if total_sold:
        sale = _confirmed_trade("SELL", "sell", "token", total_sold, ".75", t0 + timedelta(seconds=2))
        store.save_fills(conn, sale)
        # Replaying the same confirmed sale must be idempotent.
        sale.phase = "confirmed"
        store.save_fills(conn, sale)

    lots = queries.purchase_lots(conn, "token")
    sold_first = min(first, total_sold)
    sold_second = total_sold - sold_first
    assert [lot["remaining"] for lot in lots] == [Decimal(first - sold_first), Decimal(second - sold_second)]
    assert sum((lot["remaining"] for lot in lots), Decimal(0)) == Decimal(first + second - total_sold)
    assert [lot["shares"] for lot in lots] == [Decimal(first), Decimal(second)]
    remaining_total = Decimal(first + second - total_sold)
    if remaining_total:
        assert queries.holdings(conn, "token")[0]["shares"] == remaining_total
    else:
        assert queries.holdings(conn, "token") == []
    expected_cost = Decimal(first) * Decimal(".25") + Decimal(second) * Decimal(".50")
    expected_proceeds = Decimal(total_sold) * Decimal(".75")
    assert queries.cash_pnl(conn, t0, t0 + timedelta(seconds=3)) == expected_proceeds - expected_cost
    conn.close()


def test_added_sqlite_column_and_table_fail_against_frozen_contract():
    expected = _contract()["tables"]
    conn = store.connect(":memory:")
    try:
        conn.execute("ALTER TABLE candidates ADD COLUMN unreviewed TEXT")
        with pytest.raises(AssertionError, match="SQLite schema drifted"):
            _assert_exact_contract(expected, _sqlite_schema(conn), "SQLite schema")
        conn.execute("CREATE TABLE unreviewed (id TEXT)")
        with pytest.raises(AssertionError, match="SQLite schema drifted"):
            _assert_exact_contract(expected, _sqlite_schema(conn), "SQLite schema")
    finally:
        conn.close()


def test_added_trade_field_and_local_import_fail_against_frozen_contract():
    contract = _contract()
    actual_fields = {field.name: str(field.type) for field in fields(Trade)}
    with pytest.raises(AssertionError, match="Trade fields drifted"):
        _assert_exact_contract(contract["trade"]["fields"], {**actual_fields, "unreviewed": "<class 'str'>"}, "Trade fields")
    all_modules = set(contract["boundaries"])
    with pytest.raises(AssertionError, match="main imports drifted"):
        _assert_exact_contract(
            set(contract["boundaries"]["main"]),
            _local_imports("import venue") & all_modules,
            "main imports",
        )


def test_cloudkit_relay_contract_is_frozen_and_valid():
    contract = _contract()
    relay = contract["cloudkit_relay"]
    assert relay["container_identifier"] == "iCloud.com.andresmanrique.polymarketbot"
    assert relay["environment"] == "Development"
    assert relay["payload_schema_version"] == 2
    assert relay["subscription_id"] == "control-snapshot-changes"
    assert set(relay["actions"]) == {
        "pause", "resume", "tick", "watchAdd", "watchRemove", "forceClose", "requestRca"
    }
    assert relay["records"]["ControlSnapshot"]["record_type"] == "ControlSnapshot"
    assert relay["records"]["ControlSnapshot"]["record_name"] == "latest"
    assert relay["records"]["RemoteCommand"]["record_type"] == "RemoteCommand"
    assert "ops_snapshot" in relay["ipc_tables"]
    assert "ops_commands" in relay["ipc_tables"]

    shapes = contract["shapes"]
    required_shapes = [
        "cloudkit_snapshot_record",
        "cloudkit_remote_command",
        "cloudkit_execution",
        "cloudkit_heartbeat",
        "cloudkit_runtime",
        "cloudkit_wallet_summary",
        "cloudkit_pnl_summary",
        "cloudkit_position_summary",
        "cloudkit_fill_summary",
        "cloudkit_decision_summary",
        "cloudkit_market_summary",
        "cloudkit_activity_entry",
        "cloudkit_equity_point",
        "cloudkit_control_snapshot",
        "cloudkit_ops_snapshot",
        "cloudkit_ops_command",
    ]
    for shape in required_shapes:
        assert shape in shapes, f"Missing CloudKit relay shape: {shape}"

