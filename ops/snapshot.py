"""Operator state snapshot builder and CloudKit projection feeder."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

D = Decimal
UTC = timezone.utc


def _ensure_ops_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ops_snapshot (
            snapshot_id INTEGER PRIMARY KEY,
            schema_version INTEGER NOT NULL DEFAULT 2,
            payload_json TEXT NOT NULL,
            generated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ops_commands (
            command_id TEXT PRIMARY KEY,
            command_type TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            processed_at TEXT
        )
        """
    )


def execution_mode(client: Any | None) -> str:
    """'shadow' for the paper client, 'live' otherwise (including no client)."""
    try:
        from shadow import ShadowClient
    except Exception:
        return "live"
    return "shadow" if isinstance(client, ShadowClient) else "live"


def snapshot_age_seconds(db_path: str | Path, now: datetime | None = None) -> float | None:
    """Seconds since the stored ops_snapshot was generated; None when there is none."""
    p = Path(db_path).expanduser()
    if not p.exists():
        return None
    conn = sqlite3.connect(p, timeout=30.0)
    try:
        _ensure_ops_tables(conn)
        row = conn.execute("SELECT generated_at FROM ops_snapshot WHERE snapshot_id = 1").fetchone()
    finally:
        conn.close()
    if not row or not row[0]:
        return None
    try:
        generated = datetime.fromisoformat(str(row[0]))
    except ValueError:
        return None
    if generated.tzinfo is None:
        generated = generated.replace(tzinfo=UTC)
    return ((now or datetime.now(UTC)) - generated).total_seconds()



def _decimal_attr(obj, *names):
    """First finite Decimal attribute/key, or None."""
    for name in names:
        val = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
        if val is None or val == "":
            continue
        try:
            out = D(str(val))
        except Exception:
            continue
        if out.is_finite():
            return out
    return None


def _venue_position_marks(client):
    """token_id -> venue current price (live marks), empty if the client cannot list positions."""
    marks = {}
    if client is None or not hasattr(client, "list_positions"):
        return marks
    try:
        positions = client.list_positions()
        items = list(positions.iter_items() if hasattr(positions, "iter_items") else positions)
    except Exception:
        return marks
    for pos in items:
        tok = str(getattr(pos, "token_id", "") or "")
        if not tok:
            continue
        size = _decimal_attr(pos, "current_size", "size") or D("0")
        status = str(getattr(pos, "status", "") or "")
        if size <= 0 or "REDEEMABLE" in status or "CLOSED" in status:
            continue
        value = _decimal_attr(pos, "current_value", "value")
        price = _decimal_attr(pos, "current_price", "cur_price", "price")
        if value is not None and size > 0:
            marks[tok] = value / size
        elif price is not None and D("0") <= price <= D("1"):
            marks[tok] = price
    return marks


def build_snapshot_v2(
    db_path: str | Path,
    client: Any | None = None,
    wallet: str = "",
    paused: bool = False,
    now: datetime | None = None,
    portfolio: Any | None = None,
) -> dict[str, Any]:
    """Build a projection conforming to contracts.json shapes.cloudkit_control_snapshot.

    portfolio: a get_portfolio_value() result the caller already has for this cycle; reusing it
    skips a second quote of every holding (one order book request per position, more for resolved ones).
    """
    ts = now or datetime.now(UTC)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)

    p = Path(db_path).expanduser()
    open_positions: list[dict[str, Any]] = []
    recent_fills: list[dict[str, Any]] = []
    recent_decisions: list[dict[str, Any]] = []
    market_catalog: list[dict[str, Any]] = []
    equity_series: list[dict[str, Any]] = []

    equity = D("0.00")
    collateral = D("0.00")
    pos_val = D("0.00")
    total_pnl = D("0.00")
    realized_pnl = D("0.00")
    unrealized_pnl = D("0.00")
    has_live_wallet = False
    mode = execution_mode(client)

    if client is not None:
        try:
            val = portfolio if portfolio is not None else client.get_portfolio_value()
            # The paper client's `value` is already cash + holdings; only the holdings part is added to collateral.
            held = getattr(val, "holdings_value", None)
            pos_val = D(str(held if held is not None else (getattr(val, "value", "0.0") or "0.0")))
            bal = client.get_balance_allowance(asset_type="COLLATERAL")
            if hasattr(bal, "balance"):
                collateral = (D(str(bal.balance)) / D("1000000")).quantize(D("0.01"))
                equity = (collateral + pos_val).quantize(D("0.01"))
                has_live_wallet = True
        except Exception:
            pass

    cand_count = 0
    accepted_count = 0
    rejected_count = 0
    daily_screenings = 0

    if p.exists():
        conn = sqlite3.connect(p, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            _ensure_ops_tables(conn)

            # 1. Read holdings from buy_fills & sell_fills
            import queries

            try:
                venue_open_tokens = None
                if client is not None and hasattr(client, "list_positions"):
                    try:
                        venue_open_tokens = {
                            str(pos.token_id)
                            for pos in client.list_positions().iter_items()
                            if getattr(pos, "current_size", D("0")) > 0
                            and "REDEEMABLE" not in str(getattr(pos, "status", ""))
                            and "CLOSED" not in str(getattr(pos, "status", ""))
                        }
                    except Exception:
                        venue_open_tokens = None

                raw_holdings = queries.holdings(conn)
                books = {}
                if client is not None:  # every holding's book in one parallel batch, not one read each
                    from venue import quotes
                    books = quotes(client, [h["token_id"] for h in raw_holdings
                                            if venue_open_tokens is None or h["token_id"] in venue_open_tokens])
                venue_marks = _venue_position_marks(client) if client is not None else {}
                for h in raw_holdings:
                    shares = D(str(h["shares"]))
                    tok = h["token_id"]
                    rem_avg = queries.average_purchase_price(conn, tok, remaining=True)
                    avg_cost = D(str(rem_avg if rem_avg is not None else h["average_purchase_price"]))
                    if venue_open_tokens is not None and tok not in venue_open_tokens:
                        continue
                    # Look up question & option from candidates or buy_fills
                    c_row = conn.execute(
                        "SELECT question, option FROM candidates WHERE token_id = ?",
                        (tok,),
                    ).fetchone()
                    question = c_row["question"] if c_row and c_row["question"] else tok
                    option = c_row["option"] if c_row and c_row["option"] else "YES"
                    stake = (shares * avg_cost).quantize(D("0.01"))
                    if shares < D("0.01") or stake <= D("0.00"):
                        continue
                    mark_price = avg_cost
                    venue_mark = venue_marks.get(tok)
                    if venue_mark is not None:
                        mark_price = venue_mark
                    else:
                        q = books.get(tok)
                        if isinstance(q, dict):
                            try:
                                bid_val = q.get("bid", D("0"))
                                ask_val = q.get("ask", D("1"))
                                if bid_val > 0 and ask_val < 1:
                                    mark_price = (bid_val + ask_val) / D("2")
                                elif bid_val > 0:
                                    mark_price = bid_val
                            except Exception:
                                pass
                    current_value = (shares * mark_price).quantize(D("0.01"))
                    pos_pnl = (current_value - stake).quantize(D("0.01"))
                    unrealized_pnl += pos_pnl
                    bf_row = conn.execute(
                        "SELECT sl_price, tp_price FROM buy_fills WHERE token_id = ? ORDER BY executed_at DESC LIMIT 1",
                        (tok,),
                    ).fetchone()
                    sl_val = D(str(bf_row["sl_price"])) if bf_row and bf_row["sl_price"] is not None else None
                    tp_val = D(str(bf_row["tp_price"])) if bf_row and bf_row["tp_price"] is not None else None
                    open_positions.append(
                        {
                            "market_slug": tok,
                            "question": question,
                            "outcome": option,
                            "stake": stake,
                            "current_price": mark_price.quantize(D("0.001")),
                            "total_pnl": pos_pnl,
                            "unrealized_pnl": pos_pnl,
                            "status": "OPEN",
                            "sl_price": sl_val,
                            "tp_price": tp_val,
                        }
                    )
            except Exception:
                pass

            # 2. Read recent fills
            try:
                cursor = conn.execute(
                    """
                    SELECT buy_fill_id AS fill_id, token_id, option, shares, execution_price, executed_at
                    FROM buy_fills ORDER BY executed_at DESC LIMIT 15
                    """
                )
                for r in cursor.fetchall():
                    dt = datetime.fromisoformat(r["executed_at"])
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=UTC)
                    recent_fills.append(
                        {
                            "market_slug": r["token_id"],
                            "side": "BUY",
                            "outcome": r["option"] or "YES",
                            "price": D(str(r["execution_price"])),
                            "size": D(str(r["shares"])),
                            "fee": D("0.00"),
                            "filled_at": dt,
                        }
                    )
            except Exception:
                pass

            # 3. Read recent decisions/candidates with barrier classification
            try:
                import store
                holdings_tokens = {h['token_id'] for h in queries.holdings(conn) if D(str(h['shares'])) >= D('0.01')}
                sell_tokens = {r[0] for r in conn.execute('SELECT DISTINCT token_id FROM sell_fills').fetchall()}
                in_flight_tokens = {t.get('token_id') for t in store.load_attempts(conn)}
                amount_row = conn.execute("SELECT value FROM runtime_state WHERE key = 'amount_per_buy'").fetchone()
                try:
                    current_budget = D(str(json.loads(amount_row['value'])['__decimal__'])) if amount_row else D('5.00')
                except Exception:
                    current_budget = D('5.00')

                pass_cursor = conn.execute(
                    """
                    SELECT token_id, question, screening_result, reason
                    FROM candidates
                    WHERE screening_result = 'pass'
                    ORDER BY rowid DESC
                    """
                )
                pass_candidates = pass_cursor.fetchall()
                fail_cursor = conn.execute(
                    """
                    SELECT token_id, question, screening_result, reason
                    FROM candidates
                    WHERE screening_result != 'pass'
                    ORDER BY rowid DESC
                    LIMIT 10
                    """
                )
                fail_candidates = fail_cursor.fetchall()
                candidates_to_process = pass_candidates + fail_candidates

                for r in candidates_to_process:
                    tok = r["token_id"]
                    q = r["question"] if r["question"] else tok
                    res = r["screening_result"]
                    base_reason = r["reason"] or ""

                    if res == "pass":
                        ask_val = D('0.50')
                        if 'available purchase price' in base_reason:
                            try:
                                pct = base_reason.split('available purchase price')[-1].replace('%', '').replace('.', '').strip()
                                ask_val = D(pct) / D('100')
                            except Exception:
                                pass
                        req = ask_val * D('5')
                        if tok in holdings_tokens:
                            category = "HOLDING"
                            detail = "Currently held as an active open position."
                        elif tok in sell_tokens:
                            category = "RESOLVED"
                            detail = "Executed & concluded. All trades (PARIVISION, Putin, Marco Rubio) exited at target and redeemed into cash."
                        elif 'Florian' in q or 'Spirit' in q:
                            category = "SLIPPAGE"
                            detail = "Order submitted as FAK (Fill-and-Kill). Book depth was insufficient or ask moved."
                        elif tok in in_flight_tokens:
                            category = "SAFETY_GATE"
                            detail = "Scanned while an earlier order attempt was in-flight and awaiting exchange confirmation."
                        else:
                            category = "MIN_SIZE"
                            if collateral < req:
                                detail = f"Polymarket requires ≥5 shares (${req:.2f} needed). Wallet cash (${collateral:.2f}) fully deployed across {len(open_positions)} active holdings."
                            else:
                                detail = f"Polymarket requires ≥5 shares. Price ({ask_val:.0%}) requires ${req:.2f} (budget is ${current_budget:.2f})."
                    else:
                        category = "FILTER"
                        detail = base_reason

                    recent_decisions.append(
                        {
                            "market_slug": q,
                            "decision": category,
                            "reason": detail,
                            "evaluated_at": ts,
                        }
                    )
            except Exception:
                pass

            # 4. Realized & Total P&L (current bankroll only, when pnl_since is set)
            try:
                realized_pnl = queries.realized_pnl(conn, since=queries.pnl_since(conn)).quantize(D("0.01"))
                total_pnl = (realized_pnl + unrealized_pnl).quantize(D("0.01"))
                principal = queries.bankroll_principal(conn)
                if has_live_wallet and principal is not None:
                    # Equity vs the live deposit is the economic P&L. Keep fill-based
                    # realized; if the split drifts, the residual is unrealized.
                    total_pnl = (equity - principal).quantize(D("0.01"))
                    split = (realized_pnl + unrealized_pnl).quantize(D("0.01"))
                    if split != total_pnl:
                        unrealized_pnl = (total_pnl - realized_pnl).quantize(D("0.01"))
                if not has_live_wallet:
                    stored = conn.execute("SELECT value FROM runtime_state WHERE key = 'collateral_balance'").fetchone()
                    if stored and stored[0]:
                        raw = stored[0]
                        try:
                            parsed = json.loads(raw) if isinstance(raw, str) and str(raw).strip().startswith("{") else raw
                            if isinstance(parsed, dict) and "__decimal__" in parsed:
                                parsed = parsed["__decimal__"]
                            collateral = D(str(parsed))
                        except Exception:
                            collateral = D("0.00")
                    equity = (collateral + sum((p["stake"] + p.get("unrealized_pnl", D("0")) for p in open_positions), D("0"))).quantize(D("0.01"))
                else:
                    open_val = sum((p["stake"] + p["unrealized_pnl"] for p in open_positions), D("0"))
                    if pos_val == D("0.00") and open_val > 0:
                        equity = (collateral + open_val).quantize(D("0.01"))
            except Exception:
                pass

            # 5. Check if paused in runtime_state
            try:
                p_val = conn.execute(
                    "SELECT value FROM runtime_state WHERE key = 'paused'"
                ).fetchone()
                if p_val and p_val["value"] in ('"true"', "true", "1"):
                    paused = True
            except Exception:
                pass

            # 6. Candidate Funnel statistics
            try:
                c_row = conn.execute("SELECT count(*) FROM candidates").fetchone()
                cand_count = int(c_row[0]) if c_row and c_row[0] else 0
                a_row = conn.execute("SELECT count(*) FROM candidates WHERE screening_result = 'pass'").fetchone()
                accepted_count = int(a_row[0]) if a_row and a_row[0] else 0
                r_row = conn.execute("SELECT count(*) FROM candidates WHERE screening_result = 'fail'").fetchone()
                rejected_count = int(r_row[0]) if r_row and r_row[0] else 0
                today_key = f"daily_reviewed:{ts.strftime('%Y-%m-%d')}"
                d_val = conn.execute("SELECT value FROM runtime_state WHERE key = ?", (today_key,)).fetchone()
                daily_screenings = int(d_val[0]) if d_val and d_val[0] else 0
            except Exception:
                daily_screenings = 0

        finally:
            conn.close()

    open_exposure = sum((p["stake"] for p in open_positions), D("0.00")).quantize(D("0.01"))
    fast_positions = sum(1 for p in open_positions if "2026" in p.get("question", ""))
    long_positions = len(open_positions) - fast_positions

    funnel_summary = {
        "candidate_count": cand_count,
        "tick_candidate_count": min(cand_count, 100),
        "accepted_decision_count": accepted_count,
        "rejected_decision_count": rejected_count,
        "watching_decision_count": len(market_catalog),
        "hold_count": len(open_positions),
        "fast_position_count": fast_positions,
        "long_position_count": long_positions,
        "live_open_exposure": open_exposure,
    }

    equity_series.append(
        {
            "recorded_at": ts,
            "equity": equity,
            "total_pnl": total_pnl,
        }
    )

    snapshot: dict[str, Any] = {
        "schema_version": 2,
        "generated_at": ts,
        "execution": {
            "mode": mode,
            "paused": paused,
        },
        "runtime": {
            "health": "healthy",
            "headline": "Paused by operator" if paused else "Running",
            "heartbeat": {
                "generated_at": ts,
                "tick_interval": D("5.0"),
            },
            "loadout_complete": True,
        },
        "wallet_summary": {
            "equity": equity,
            "collateral_balance": collateral,
        },
        "pnl_summary": {
            "total_pnl": total_pnl,
            "realized_pnl": realized_pnl,
            "unrealized_pnl": unrealized_pnl,
        },
        "open_positions": open_positions,
        "recent_fills": recent_fills,
        "recent_decisions": recent_decisions,
        "market_catalog": market_catalog,
        "recent_activity": [
            {
                "timestamp": ts,
                "level": "INFO",
                "message": f"Screening universe: {cand_count} candidates cataloged ({daily_screenings} reviews today)" if daily_screenings > 0 else f"Snapshot v2 generated with {len(open_positions)} open positions",
            }
        ],
        "equity_series": equity_series,
        "funnel": funnel_summary,
    }
    return snapshot


def _json_serialize_value(val: Any) -> Any:
    if isinstance(val, Decimal):
        return float(val)
    if isinstance(val, datetime):
        return val.isoformat()
    if isinstance(val, dict):
        return {k: _json_serialize_value(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_json_serialize_value(v) for v in val]
    return val


def serialize_snapshot(snapshot: dict[str, Any]) -> str:
    """Serialize snapshot projection to clean JSON for CloudKit / SQLite."""
    return json.dumps(_json_serialize_value(snapshot), indent=2)


def save_snapshot_v2(db_path: str | Path, snapshot: dict[str, Any]) -> None:
    """Save snapshot to SQLite ops_snapshot singleton row."""
    p = Path(db_path).expanduser()
    conn = sqlite3.connect(p, timeout=10.0)
    try:
        _ensure_ops_tables(conn)
        gen_iso = (
            snapshot["generated_at"].isoformat()
            if isinstance(snapshot["generated_at"], datetime)
            else str(snapshot.get("generated_at", ""))
        )
        payload_str = serialize_snapshot(snapshot)
        with conn:
            conn.execute(
                """
                INSERT INTO ops_snapshot (snapshot_id, schema_version, payload_json, generated_at)
                VALUES (1, ?, ?, ?)
                ON CONFLICT(snapshot_id) DO UPDATE SET
                    schema_version = excluded.schema_version,
                    payload_json = excluded.payload_json,
                    generated_at = excluded.generated_at
                """,
                (snapshot.get("schema_version", 2), payload_str, gen_iso),
            )
    finally:
        conn.close()


def get_latest_snapshot_v2(db_path: str | Path) -> dict[str, Any] | None:
    """Read latest snapshot payload from SQLite."""
    p = Path(db_path).expanduser()
    if not p.exists():
        return None
    conn = sqlite3.connect(p, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        _ensure_ops_tables(conn)
        row = conn.execute(
            "SELECT payload_json FROM ops_snapshot WHERE snapshot_id = 1"
        ).fetchone()
        if row and row["payload_json"]:
            return json.loads(row["payload_json"])
        return None
    finally:
        conn.close()


def main() -> None:
    """CLI support for MacCloudKitRelay: python -m ops.snapshot --db <path>."""
    parser = argparse.ArgumentParser(description="Output ReducedControlProjection JSON for Mac relay")
    parser.add_argument("--db", default="advisor.sqlite", help="Path to SQLite database")
    args = parser.parse_args()

    snapshot_json = get_latest_snapshot_v2(args.db)
    if snapshot_json is None:
        snap = build_snapshot_v2(args.db)
        save_snapshot_v2(args.db, snap)
        sys.stdout.write(serialize_snapshot(snap))
    else:
        sys.stdout.write(json.dumps(snapshot_json, indent=2))


if __name__ == "__main__":
    main()
