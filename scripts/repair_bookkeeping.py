"""Repair fill cost basis and set the current-bankroll P&L window.

Does not place, cancel, or change any orders. Updates execution_price on
existing buy_fills/sell_fills to the fee-inclusive USDC per share from a
trade list (CSV or public activity), and writes runtime_state keys
bankroll_principal and pnl_since. Never deletes rows.
"""
from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_EVEN
from pathlib import Path

D = Decimal


def _dec(value) -> Decimal:
    return D(str(value))


def effective_price(usdc, shares) -> Decimal:
    shares = _dec(shares)
    if shares <= 0:
        raise ValueError("shares must be positive")
    return (_dec(usdc) / shares).quantize(D("0.00000001"), rounding=ROUND_HALF_EVEN)


def _parse_ts(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    raw = str(value).replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        try:
            dt = datetime.fromtimestamp(int(value), timezone.utc)
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _token(value) -> str:
    return str(value)


def _share_pool(trades):
    """Token+side -> leftover (shares, usdc) lots, earliest first."""
    unused = {}
    for trade in trades:
        side = str(trade.get("side") or "").upper()
        typ = str(trade.get("type") or "TRADE").upper()
        if typ == "REDEEM":
            continue
        if typ not in ("TRADE", "") or side not in ("BUY", "SELL"):
            continue
        key = (_token(trade["token_id"]), side)
        unused.setdefault(key, []).append({
            "shares": _dec(trade["shares"]),
            "usdc": _dec(trade["usdc"]),
            "at": _parse_ts(trade.get("timestamp") or trade.get("executed_at")) or datetime.min.replace(tzinfo=timezone.utc),
        })
    for key in unused:
        unused[key].sort(key=lambda t: t["at"])
    return unused


def allocate_usdc(bucket, shares):
    """Consume `shares` from leftover trades (FIFO) and return the USDC that belongs to them."""
    need = D(str(shares))
    usdc = D("0")
    while need > D("0.00000001") and bucket:
        lot = bucket[0]
        if lot["shares"] <= 0:
            bucket.pop(0)
            continue
        unit = lot["usdc"] / lot["shares"] if lot["shares"] else D("0")
        take = min(need, lot["shares"])
        usdc += take * unit
        lot["shares"] -= take
        lot["usdc"] -= take * unit
        if lot["shares"] <= D("0.00000001"):
            bucket.pop(0)
        need -= take
    if need > D("0.01"):
        return None
    return usdc


def match_prices(fills, trades):
    """Map each DB fill to fee-inclusive USDC from venue trades of the same token and side.

    A single venue trade can cover several fill lots (and the reverse): leftover
    shares are consumed FIFO. Redeem fills already priced 0 or 1 are left alone.
    """
    unused = _share_pool(trades)
    ordered = sorted(
        fills,
        key=lambda f: (_parse_ts(f.get("executed_at")) or datetime.min.replace(tzinfo=timezone.utc), f["fill_id"]),
    )
    updates = []
    unmatched = []
    for fill in ordered:
        side = str(fill["side"]).upper()
        token = _token(fill["token_id"])
        ident = fill["fill_id"]
        shares = _dec(fill["shares"])
        current = _dec(fill["execution_price"])
        if side == "SELL" and current in (D("0"), D("1")):
            continue
        bucket = unused.get((token, side), [])
        usdc = allocate_usdc(bucket, shares)
        if usdc is None:
            unmatched.append(ident)
            continue
        price = effective_price(usdc, shares)
        if price != current:
            updates.append((ident, side, price, current))
    return updates, unmatched



def apply_price_updates(conn, updates, apply=False):
    """Write new execution_price values. `updates` from match_prices."""
    if not apply:
        return len(updates)
    for ident, side, price, _current in updates:
        table = "buy_fills" if side == "BUY" else "sell_fills"
        key = "buy_fill_id" if side == "BUY" else "sell_fill_id"
        conn.execute(
            f"UPDATE {table} SET execution_price = ? WHERE {key} = ?",
            (str(price), ident),
        )
    return len(updates)


def set_bankroll(conn, principal, pnl_since, apply=False):
    """Store bankroll_principal and pnl_since (ISO UTC)."""
    principal = _dec(principal)
    since = _parse_ts(pnl_since)
    if since is None:
        raise ValueError("pnl_since is required")
    iso = since.astimezone(timezone.utc).isoformat()
    if not apply:
        return principal, iso
    conn.execute("INSERT OR REPLACE INTO runtime_state VALUES ('bankroll_principal', ?)", (str(principal),))
    conn.execute("INSERT OR REPLACE INTO runtime_state VALUES ('pnl_since', ?)", (iso,))
    return principal, iso


def load_fills(conn, since=None):
    since_dt = _parse_ts(since)
    fills = []
    for row in conn.execute(
        "SELECT buy_fill_id, token_id, shares, execution_price, executed_at FROM buy_fills"
    ):
        if since_dt and (_parse_ts(row[4]) is None or _parse_ts(row[4]) < since_dt):
            continue
        fills.append(dict(fill_id=row[0], token_id=row[1], shares=row[2], execution_price=row[3],
                          executed_at=row[4], side="BUY"))
    for row in conn.execute(
        "SELECT sell_fill_id, token_id, shares, execution_price, executed_at FROM sell_fills"
    ):
        if since_dt and (_parse_ts(row[4]) is None or _parse_ts(row[4]) < since_dt):
            continue
        fills.append(dict(fill_id=row[0], token_id=row[1], shares=row[2], execution_price=row[3],
                          executed_at=row[4], side="SELL"))
    return fills


def load_trades_from_csv(path):
    """CSV columns: marketName, action, usdcAmount, tokenAmount, tokenName, timestamp, hash.

    Token ids are not in the Polymarket history export, so this loader is only
    used when a token_id column is present. Otherwise the caller should pass
    public activity trades.
    """
    import csv
    trades = []
    with open(path, encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            token = row.get("token_id") or row.get("tokenId") or row.get("asset")
            if not token:
                continue
            action = (row.get("action") or row.get("type") or row.get("side") or "").strip().upper()
            side = "BUY" if action in ("BUY",) else "SELL" if action in ("SELL",) else None
            typ = "REDEEM" if action == "REDEEM" else "TRADE" if side else action
            if typ == "REDEEM" or side is None:
                continue
            trades.append(dict(
                token_id=token,
                side=side,
                type=typ,
                shares=row.get("tokenAmount") or row.get("shares"),
                usdc=row.get("usdcAmount") or row.get("usdc_size") or row.get("usdc"),
                timestamp=row.get("timestamp") or row.get("executed_at"),
            ))
    return trades


def repair(conn, trades, principal, pnl_since, apply=False):
    """Set the bankroll window and update fill prices from `trades`. Returns a report dict."""
    fills = load_fills(conn, since=pnl_since)
    updates, unmatched = match_prices(fills, trades)
    if apply:
        apply_price_updates(conn, updates, apply=True)
        set_bankroll(conn, principal, pnl_since, apply=True)
    else:
        set_bankroll(conn, principal, pnl_since, apply=False)
    return {
        "updates": [(ident, side, str(price), str(old)) for ident, side, price, old in updates],
        "unmatched": list(unmatched),
        "principal": str(_dec(principal)),
        "pnl_since": _parse_ts(pnl_since).astimezone(timezone.utc).isoformat(),
        "apply": apply,
    }


def _load_activity_trades(user):
    """Public Data API v2 activity (TRADE only) for the account. Caller must not print `user`."""
    import json
    import subprocess
    url = f"https://data-api.polymarket.com/v2/activity?user={user}&limit=500"
    result = subprocess.run(
        ["/usr/bin/curl", "-sS", "-m", "45", "-H", "Accept: application/json", url],
        capture_output=True, text=True, check=True,
    )
    payload = json.loads(result.stdout)
    data = payload.get("data") if isinstance(payload, dict) else payload
    trades = []
    for item in data or []:
        typ = str(item.get("type") or "TRADE").upper()
        side = str(item.get("side") or "").upper()
        if typ != "TRADE" or side not in ("BUY", "SELL"):
            continue
        trades.append(dict(
            token_id=item.get("token_id"),
            side=side,
            type=typ,
            shares=item.get("size"),
            usdc=item.get("usdc_size"),
            timestamp=item.get("timestamp"),
        ))
    return trades


def _wallet_from_env():
    import os
    path = Path(__file__).resolve().parent.parent / ".env"
    if path.is_file():
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value
    return os.environ.get("POLYMARKET_WALLET_ADDRESS") or os.environ.get("POLYMARKET_FUNDER_ADDRESS")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Repair live bookkeeping prices and P&L window")
    parser.add_argument("--db", required=True, help="Path to advisor.sqlite")
    parser.add_argument("--principal", required=True, help="Live deposit amount, e.g. 100.64")
    parser.add_argument("--pnl-since", required=True, help="Inclusive ISO timestamp of the deposit")
    parser.add_argument("--csv", default=None, help="Optional trades CSV with a token_id column")
    parser.add_argument("--apply", action="store_true", help="Write changes (default is dry-run)")
    args = parser.parse_args(argv)

    trades = load_trades_from_csv(args.csv) if args.csv else []
    if not trades:
        wallet = _wallet_from_env()
        if not wallet:
            raise SystemExit("No trades: pass --csv with token_id or set the wallet env")
        trades = _load_activity_trades(wallet)

    db_path = Path(args.db).expanduser()
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        report = repair(conn, trades, args.principal, args.pnl_since, apply=args.apply)
        if args.apply:
            conn.commit()
        print(
            f"bookkeeping repair apply={report['apply']} "
            f"updates={len(report['updates'])} unmatched={len(report['unmatched'])} "
            f"principal={report['principal']} pnl_since={report['pnl_since']}"
        )
    finally:
        conn.close()
    return report


if __name__ == "__main__":
    main()
