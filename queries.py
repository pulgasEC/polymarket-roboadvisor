"""Accounting projections calculated with exact decimal arithmetic."""
from decimal import Decimal
from datetime import datetime, timezone


# Tokens with at least one lot not fully sold. REAL is only a pre-filter (fills carry at most
# 6 decimals, so any real remainder is far above 1e-9); every amount returned is exact Decimal.
_OPEN_TOKENS = ('SELECT b2.token_id FROM buy_fills b2 LEFT JOIN (SELECT buy_fill_id, total(CAST(shares AS REAL)) AS sold '
                'FROM sell_fills GROUP BY buy_fill_id) s2 ON s2.buy_fill_id=b2.buy_fill_id '
                'WHERE ABS(CAST(b2.shares AS REAL) - coalesce(s2.sold, 0)) > 1e-9')


def _lots(conn, token_id=None, open_only=False):
    """Purchase lots by token (one token, all, or only tokens still held): one read per table.

    The copy lane and the router share the GIL; every sqlite call and every fetched row is a GIL
    hand-off, so these projections read each table once (not once per token and per lot), and
    open_only (all-token reads) fetches just the held tokens' lots, not the whole fill history.
    """
    clauses, args = [], ()
    if token_id is not None:
        clauses.append('b.token_id=?'); args = (token_id,)
    if open_only:
        clauses.append(f'b.token_id IN ({_OPEN_TOKENS})')
    where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
    sold = {}
    for buy_fill_id, shares in conn.execute(
            f'SELECT s.buy_fill_id, s.shares FROM sell_fills s JOIN buy_fills b ON b.buy_fill_id=s.buy_fill_id {where}', args):
        sold[buy_fill_id] = sold.get(buy_fill_id, Decimal(0)) + Decimal(shares)
    lots = {}
    for row in conn.execute(f'SELECT b.* FROM buy_fills b {where} ORDER BY b.token_id,b.executed_at,b.buy_fill_id', args):
        lot = dict(row)
        for key in ('shares', 'execution_price', 'sl_price', 'tp_price'):
            lot[key] = Decimal(lot[key]) if lot[key] is not None else None
        lot['executed_at'] = datetime.fromisoformat(lot['executed_at'])
        lot['remaining'] = lot['shares'] - sold.get(lot['buy_fill_id'], Decimal(0))
        lots.setdefault(lot['token_id'], []).append(lot)
    return lots


def purchase_lots(conn, token_id):
    return _lots(conn, token_id).get(token_id, [])


def _average(lots, remaining=False):
    quantity = 'remaining' if remaining else 'shares'
    shares = sum((lot[quantity] for lot in lots), Decimal(0))
    return sum((lot[quantity] * lot['execution_price'] for lot in lots), Decimal(0)) / shares if shares else None


def average_purchase_price(conn, token_id, remaining=False):
    return _average(purchase_lots(conn, token_id), remaining)


def holdings(conn, token_id=None):
    result = []
    for token, lots in _lots(conn, token_id, open_only=token_id is None).items():
        shares = sum((lot['remaining'] for lot in lots), Decimal(0))
        if shares > 0:
            result.append(dict(token_id=token, shares=shares, average_purchase_price=_average(lots)))
    return result


def closed(conn):
    return [lot for lots in _lots(conn).values() for lot in lots if lot['remaining'] == 0]


def cash_pnl(conn, start, end):
    from store import _utc
    start, end = _utc(start), _utc(end)
    result = Decimal(0)
    for table, sign in (('buy_fills', -1), ('sell_fills', 1)):
        for row in conn.execute(f'SELECT shares,execution_price FROM {table} WHERE executed_at>=? AND executed_at<?', (start, end)):
            result += sign * Decimal(row[0]) * Decimal(row[1])
    return result


def weekly_loss(conn, start, end):
    return max(Decimal(0), -cash_pnl(conn, start, end))


def collateral_cash(conn):
    """Cash in runtime_state['collateral_balance'] (plain or {"__decimal__": ...}); None when unknown."""
    import json
    row = conn.execute("SELECT value FROM runtime_state WHERE key = 'collateral_balance'").fetchone()
    if not row or row[0] in (None, ''):
        return None
    try:
        raw = row[0]
        parsed = json.loads(raw) if isinstance(raw, str) and raw.strip().startswith('{') else raw
        if isinstance(parsed, dict) and '__decimal__' in parsed:
            parsed = parsed['__decimal__']
        return Decimal(str(parsed))
    except Exception:
        return None


def _parse_ts(value):
    """Parse a fill or runtime_state timestamp to an aware UTC datetime, or None."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    raw = str(value).replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def bankroll_principal(conn):
    """Starting cash of the current bankroll (runtime_state['bankroll_principal']), or None."""
    row = conn.execute("SELECT value FROM runtime_state WHERE key = 'bankroll_principal'").fetchone()
    if not row or row[0] in (None, ""):
        return None
    try:
        raw = row[0]
        if isinstance(raw, str) and raw.strip().startswith("{"):
            import json
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and "__decimal__" in parsed:
                raw = parsed["__decimal__"]
        return Decimal(str(raw))
    except Exception:
        return None


def pnl_since(conn):
    """Start of the current bankroll window (runtime_state['pnl_since']), or None (all history)."""
    row = conn.execute("SELECT value FROM runtime_state WHERE key = 'pnl_since'").fetchone()
    if not row or not row[0]:
        return None
    return _parse_ts(row[0] if not isinstance(row, tuple) else row[0])


def realized_pnl(conn, since=None):
    """Closed-trade P&L: sold shares × (sell price − matched buy price).

    `since` is an inclusive timestamp (datetime or ISO string). Comparisons use
    parsed instants, not raw ISO strings, so mixed offsets stay correct. When
    `since` is omitted, every joined sell is included (legacy all-time view).
    """
    since_dt = _parse_ts(since)
    total = Decimal(0)
    rows = conn.execute(
        """
        SELECT s.shares, s.execution_price, b.execution_price, s.executed_at
        FROM sell_fills s
        JOIN buy_fills b ON s.buy_fill_id = b.buy_fill_id
        """
    )
    for shares, sell_px, buy_px, executed_at in rows:
        if since_dt is not None:
            sold_at = _parse_ts(executed_at)
            if sold_at is None or sold_at < since_dt:
                continue
        total += Decimal(str(shares)) * (Decimal(str(sell_px)) - Decimal(str(buy_px)))
    return total


def open_position_cost(conn):
    """Cost basis of every open lot (remaining shares × entry price), all sleeves."""
    total = Decimal(0)
    for lots in _lots(conn, open_only=True).values():
        total += sum((lot['remaining'] * lot['execution_price'] for lot in lots), Decimal(0))
    return total


def equity_at_cost(conn):
    """Our equity as cash + open positions at cost (same definition as the prop-sizing backtest).

    Cash is runtime_state['collateral_balance'] (0 when unknown). Resting unfilled BUY
    notionals are not added: they are still cash if the balance is gross, or already
    deducted if the client reserved them.
    """
    cash = collateral_cash(conn)
    if cash is None:
        cash = Decimal(0)
    return cash + open_position_cost(conn)


def attempt_buy_notional(attempt):
    """USDC locked by an open BUY attempt: limit x shares for a GTD, otherwise the budget."""
    from decimal import ROUND_DOWN
    shares = Decimal(str(attempt.get('shares') or 0))
    price = attempt.get('price_bound')
    budget = attempt.get('budget')
    if attempt.get('order_type') == 'GTD' and shares > 0 and price is not None:
        price = Decimal(str(price))
        if price > 0:
            return (shares * price).quantize(Decimal('0.01'), rounding=ROUND_DOWN)
    if budget is not None:
        budget = Decimal(str(budget))
        if budget > 0:
            return budget.quantize(Decimal('0.01'), rounding=ROUND_DOWN)
    if shares > 0 and price is not None:
        price = Decimal(str(price))
        if price > 0:
            return (shares * price).quantize(Decimal('0.01'), rounding=ROUND_DOWN)
    return Decimal(0)


def copy_position_tokens(conn):
    """Tokens with a copytrade:position marker (copy-sleeve positions), in one read."""
    prefix = 'copytrade:position:'
    return {key[len(prefix):] for (key,) in conn.execute(
        "SELECT key FROM runtime_state WHERE key >= ? AND key < ?", (prefix, prefix[:-1] + ';'))}


def resting_sleeve_cost(conn, copy_tokens=None):
    """Notional of open BUY attempts, split {True: copy, False: router}.

    Mirror GTD limits are always copy. Other open BUYs follow the copytrade:position marker.
    """
    import store
    costs = {True: Decimal(0), False: Decimal(0)}
    copy_tokens = copy_position_tokens(conn) if copy_tokens is None else copy_tokens
    for item in store.load_attempts(conn):
        if item.get('direction', 'BUY') != 'BUY':
            continue
        cost = attempt_buy_notional(item)
        if cost <= 0:
            continue
        is_copy = item.get('order_type') == 'GTD' or item.get('token_id') in copy_tokens
        costs[is_copy] += cost
    return costs


def sleeve_headroom(conn, cash, share, copy_sleeve):
    """Cash one sleeve (copy trading or the router) may still deploy.

    Its share of capital (cash + cost of every open position + notional of resting BUY
    orders) minus what it already holds or has reserved (copy positions and GTD copy
    limits count as copy; the rest as the router), never more than the cash itself and
    never below zero. If `cash` is already net of reservations, adding those notionals
    back into capital keeps the total unchanged.
    """
    cash, share = Decimal(str(cash)), Decimal(str(share))
    held = {True: Decimal(0), False: Decimal(0)}
    copy_tokens = copy_position_tokens(conn)
    for token, lots in _lots(conn, open_only=True).items():
        cost = sum((lot['remaining'] * lot['execution_price'] for lot in lots), Decimal(0))
        if cost > 0:
            held[token in copy_tokens] += cost
    reserved = resting_sleeve_cost(conn, copy_tokens)
    held[True] += reserved[True]
    held[False] += reserved[False]
    capital = cash + held[True] + held[False]
    return max(Decimal(0), min(cash, share * capital - held[bool(copy_sleeve)]))
