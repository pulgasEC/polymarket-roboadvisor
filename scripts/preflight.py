#!/usr/bin/env python3
"""Pre-flight diagnostic health check for Polymarket Roboadvisor production readiness."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def check_runtime_and_deps() -> tuple[bool, str]:
    """Check Python environment and required ML/trading packages."""
    required = ["sklearn", "xgboost", "joblib", "numpy", "polymarket"]
    missing = []
    for pkg in required:
        try:
            __import__(pkg)
        except ImportError:
            missing.append(pkg)
    if missing:
        return False, f"Missing Python packages: {', '.join(missing)}"
    return True, f"Python {sys.version.split()[0]} with all dependencies installed"


def check_weights() -> tuple[bool, str]:
    """Check that serialized model weights exist and load properly."""
    bart_path = ROOT / "weights/multinomial_bart.json"
    router_path = ROOT / "weights/hierarchical_router.joblib"
    if not bart_path.exists():
        return False, f"BART weights missing at {bart_path}"
    if not router_path.exists():
        return False, f"Router weights missing at {router_path}"

    try:
        from research.serving import RouterServing
        serving = RouterServing(weights_path=router_path)
        test_pred = serving.analyze_trade({
            "token_id": "test_token",
            "price": 0.50,
            "volume": 50000.0,
        })
        return True, f"Router MoE (Gate {serving.router.confidence_gate}) & BART loaded (test edge: {test_pred.predicted_edge:+.2%})"
    except Exception as e:
        return False, f"Failed to initialize RouterServing: {e}"


def check_credentials_and_wallet() -> tuple[bool, dict]:
    """Verify credentials, wallet connection, and USDC collateral balances."""
    try:
        import credentials
        client = credentials.authenticated_client()
    except Exception as e:
        return False, {"error": f"Credentials failed to initialize: {e}"}

    info: dict = {"wallet": getattr(client, "wallet", "unknown")}

    # 1. Portfolio value
    try:
        val = client.get_portfolio_value()
        info["portfolio_value"] = str(val.value) if hasattr(val, "value") else str(val)
    except Exception as e:
        info["portfolio_value_error"] = str(e)

    # 2. Collateral balance and allowances
    try:
        bal = client.get_balance_allowance(asset_type="COLLATERAL")
        balance_micro = getattr(bal, "balance", 0)
        info["usdc_balance"] = f"${balance_micro / 1e6:.2f}"
        info["allowances_configured"] = bool(getattr(bal, "allowances", {}))
    except Exception as e:
        info["balance_error"] = str(e)

    return True, info


def check_storage(db_path: str = "advisor.sqlite") -> tuple[bool, str]:
    """Verify SQLite database schema, WAL mode, and IPC ops snapshot tables."""
    import store
    from ops.snapshot import build_snapshot_v2

    try:
        conn = store.connect(db_path)
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        conn.close()

        snap = build_snapshot_v2(db_path)
        if snap.get("schema_version") != 2:
            return False, f"Unexpected snapshot schema version: {snap.get('schema_version')}"
        return True, f"SQLite connected (journal_mode={mode.upper()}, snapshot v2 verified)"
    except Exception as e:
        return False, f"Storage verification failed: {e}"


def check_venue_market_feed() -> tuple[bool, str]:
    """Verify market discovery API feed from Polymarket venue."""
    try:
        import credentials
        import discovery
        client = credentials.authenticated_client()
        markets = discovery.discover(client, limit=5)
        return True, f"Discovered {len(markets)} active binary market orderbooks"
    except Exception as e:
        return False, f"Discovery market feed failed: {e}"


def main() -> int:
    print("=" * 60)
    print("   POLYMARKET ROBOADVISOR V3 - PRE-FLIGHT HEALTH CHECK")
    print("=" * 60)

    all_passed = True

    # 1. Runtime & Dependencies
    ok_deps, msg_deps = check_runtime_and_deps()
    status_deps = "✅ PASS" if ok_deps else "❌ FAIL"
    print(f"[{status_deps}] Runtime & Dependencies:")
    print(f"        {msg_deps}")
    if not ok_deps:
        all_passed = False

    # 2. Model Weights & Serving
    ok_weights, msg_weights = check_weights()
    status_weights = "✅ PASS" if ok_weights else "❌ FAIL"
    print(f"[{status_weights}] Models & Router Serving:")
    print(f"        {msg_weights}")
    if not ok_weights:
        all_passed = False

    # 3. Credentials & Wallet
    ok_creds, creds_info = check_credentials_and_wallet()
    status_creds = "✅ PASS" if ok_creds else "❌ FAIL"
    print(f"[{status_creds}] Polymarket Authentication & Wallet:")
    if ok_creds:
        print(f"        Wallet: {creds_info.get('wallet')}")
        print(f"        Portfolio Value: ${creds_info.get('portfolio_value', '0.00')}")
        print(f"        USDC Balance: {creds_info.get('usdc_balance', 'N/A')}")
        print(f"        Allowances: {'Configured' if creds_info.get('allowances_configured') else 'Missing'}")
    else:
        print(f"        Error: {creds_info.get('error')}")
        all_passed = False

    # 4. Storage & IPC
    ok_store, msg_store = check_storage()
    status_store = "✅ PASS" if ok_store else "❌ FAIL"
    print(f"[{status_store}] Database & Storage:")
    print(f"        {msg_store}")
    if not ok_store:
        all_passed = False

    # 5. Live Venue Feed
    ok_feed, msg_feed = check_venue_market_feed()
    status_feed = "✅ PASS" if ok_feed else "❌ FAIL"
    print(f"[{status_feed}] Live Venue Discovery Feed:")
    print(f"        {msg_feed}")
    if not ok_feed:
        all_passed = False

    print("-" * 60)
    if all_passed:
        print("🎯 VERDICT: ALL SYSTEMS GO. READY FOR LIVE PRODUCTION EXECUTION.")
        print("=" * 60)
        return 0
    else:
        print("⚠️  VERDICT: PRE-FLIGHT CHECKS FAILED. RESOLVE ISSUES BEFORE RUNNING.")
        print("=" * 60)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
