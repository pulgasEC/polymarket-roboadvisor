"""Durable confirmed fill history and recoverable local runtime state."""
import sqlite3
from decimal import Decimal
from datetime import datetime, timezone


def connect(path):
    conn = sqlite3.connect(path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    conn.execute('PRAGMA busy_timeout = 30000')
    if str(path) != ':memory:':
        try:
            conn.execute('PRAGMA journal_mode = WAL')
        except sqlite3.OperationalError:
            pass
    conn.executescript('''
        CREATE TABLE IF NOT EXISTS candidates (
            token_id TEXT PRIMARY KEY, screening_result TEXT, question TEXT, option TEXT, reason TEXT);
        CREATE TABLE IF NOT EXISTS buy_fills (
            buy_fill_id TEXT PRIMARY KEY, token_id TEXT NOT NULL, option TEXT,
            shares TEXT NOT NULL, execution_price TEXT NOT NULL, sl_price TEXT, tp_price TEXT,
            executed_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sell_fills (
            sell_fill_id TEXT PRIMARY KEY, buy_fill_id TEXT NOT NULL REFERENCES buy_fills(buy_fill_id),
            token_id TEXT NOT NULL, shares TEXT NOT NULL, execution_price TEXT NOT NULL,
            executed_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS runtime_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    ''')
    try:  # load_attempts reads the phase from this index instead of decoding every attempt's JSON
        conn.execute(f"CREATE INDEX IF NOT EXISTS {_ATTEMPT_PHASE_INDEX} ON runtime_state(json_extract(value, '$.phase')) "
                     "WHERE key >= 'attempt:' AND key < 'attempt;'")
    except sqlite3.OperationalError:
        pass  # read-only or locked: load_attempts falls back to the plain scan
    return conn


def _utc(value):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('Fill timestamps must be timezone aware')
    return value.astimezone(timezone.utc).isoformat()


def save_candidate(conn, trade, now=None):
    from datetime import datetime, timezone
    ts = now or datetime.now(timezone.utc)
    day_key = f"daily_reviewed:{ts.strftime('%Y-%m-%d')}"
    with conn:
        conn.execute('INSERT OR REPLACE INTO candidates VALUES (?,?,?,?,?)',
                     (trade.token_id, str(trade.screening_result), trade.question, trade.option, trade.reason))
        conn.execute(
            """
            INSERT INTO runtime_state (key, value) VALUES (?, '1')
            ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)
            """,
            (day_key,),
        )
        conn.execute(
            """
            INSERT INTO runtime_state (key, value) VALUES ('total_screenings', '1')
            ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)
            """
        )


def save_fills(conn, trade):
    from queries import purchase_lots
    if trade.phase == 'recorded':
        return trade
    if trade.phase != 'confirmed':
        raise ValueError('Only confirmed fills can be recorded')
    if trade.direction not in ('BUY', 'SELL') or not trade.order_id:
        raise ValueError('A valid direction and order identity are required')
    for bound in (trade.sl_price, trade.tp_price):
        if bound is not None and (not Decimal(bound).is_finite() or not 0 <= Decimal(bound) <= 1):
            raise ValueError('Invalid exit bound')
    with conn:
        for fill in trade.fills:
            identity = f"{trade.order_id}:{fill['trade_id']}"
            shares = Decimal(fill['shares'])
            price = Decimal(fill['execution_price'])
            if not shares.is_finite() or shares <= 0 or not price.is_finite() or price <= 0 or price >= 1:
                raise ValueError('Invalid fill quantity or price')
            timestamp = _utc(fill['executed_at'])
            if trade.direction == 'BUY':
                onchain_id = f'onchain:{trade.token_id}'
                # A sold onchain placeholder is still referenced by sell_fills; deleting it
                # violates the FK and used to leave the BUY attempt stuck in-flight.
                if conn.execute('SELECT 1 FROM sell_fills WHERE buy_fill_id = ?', (onchain_id,)).fetchone() is None:
                    conn.execute('DELETE FROM buy_fills WHERE buy_fill_id = ?', (onchain_id,))
                conn.execute('INSERT OR IGNORE INTO buy_fills VALUES (?,?,?,?,?,?,?,?)',
                    (identity, trade.token_id, trade.option, str(shares), str(price),
                     str(trade.sl_price) if trade.sl_price is not None else None,
                     str(trade.tp_price) if trade.tp_price is not None else None, timestamp))
            else:
                marker = 'fill:' + identity
                if conn.execute('SELECT 1 FROM runtime_state WHERE key=?', (marker,)).fetchone():
                    continue
                lots = purchase_lots(conn, trade.token_id)
                if sum((lot['remaining'] for lot in lots), Decimal(0)) < shares:
                    raise ValueError('Sale exceeds shares held for this token')
                for lot in lots:
                    allocated = min(shares, lot['remaining'])
                    if allocated <= 0:
                        continue
                    conn.execute('INSERT INTO sell_fills VALUES (?,?,?,?,?,?)',
                        (identity + ':' + lot['buy_fill_id'], lot['buy_fill_id'], trade.token_id,
                         str(allocated), str(price), timestamp))
                    shares -= allocated
                    if not shares:
                        break
                conn.execute('INSERT INTO runtime_state VALUES (?,?)', (marker, 'true'))
                try:
                    from datetime import datetime, timezone, timedelta
                    ts_dt = datetime.fromisoformat(timestamp) if isinstance(timestamp, str) else timestamp
                    if ts_dt.tzinfo is None:
                        ts_dt = ts_dt.replace(tzinfo=timezone.utc)
                    _write_state(conn, f'cooldown:{trade.token_id}', (ts_dt + timedelta(hours=12)).isoformat())
                except Exception:
                    pass
        attempt = _attempt(trade)
        attempt['phase'] = 'recorded'
        _write_state(conn, 'attempt:' + trade.attempt_id, attempt)
    trade.phase = 'recorded'
    return trade


def _encode(value):
    if isinstance(value, Decimal):
        return {'__decimal__': str(value)}
    if isinstance(value, datetime):
        return {'__datetime__': _utc(value)}
    raise TypeError(f'Unsupported runtime value: {type(value).__name__}')


def _decode(value):
    if set(value) == {'__decimal__'}:
        return Decimal(value['__decimal__'])
    if set(value) == {'__datetime__'}:
        return datetime.fromisoformat(value['__datetime__'])
    return value


def _write_state(conn, key, value):
    import json
    conn.execute('INSERT OR REPLACE INTO runtime_state VALUES (?,?)',
                 (key, json.dumps(value, default=_encode, allow_nan=False)))


def set_copy_position(conn, token_id, metadata, only_if_missing=False):
    """Mark token_id as a copy position (copytrade:position:<token>): mirror positions exit with
    their wallet, never on model SL/TP. Caller commits. False when only_if_missing and marked."""
    import json
    key = f'copytrade:position:{token_id}'
    if only_if_missing and conn.execute('SELECT 1 FROM runtime_state WHERE key=?', (key,)).fetchone():
        return False
    _write_state(conn, key, json.dumps(metadata))
    return True


def record_exit_fills(conn, token_id, shares, price, executed_at, prefix):
    """Close `shares` of token_id FIFO over its open lots at `price` (no venue order behind it:
    venue sync of a closed/redeemed position, or a resolved-market settlement). Caller commits."""
    import queries
    remaining = Decimal(str(shares))
    closed = Decimal("0")
    for lot in queries.purchase_lots(conn, token_id):
        if remaining <= 0:
            break
        if lot['remaining'] <= 0:
            continue
        alloc = min(remaining, lot['remaining'])
        cursor = conn.execute('INSERT OR IGNORE INTO sell_fills VALUES (?,?,?,?,?,?)',
                              (f"{prefix}:{token_id}:{lot['buy_fill_id']}", lot['buy_fill_id'], token_id, str(alloc),
                               str(price), executed_at))
        remaining -= alloc
        if cursor.rowcount:
            closed += alloc
    return closed  # shares actually closed: an id already used for a lot never closes it twice


def set_state(conn, key, value):
    with conn:
        _write_state(conn, key, value)


def get_state(conn, key, default=None):
    import json
    row = conn.execute('SELECT value FROM runtime_state WHERE key=?', (key,)).fetchone()
    return json.loads(row[0], object_hook=_decode) if row else default


def _attempt(trade):
    from dataclasses import asdict, is_dataclass
    return asdict(trade) if is_dataclass(trade) else vars(trade).copy()


def save_attempt(conn, trade):
    if not trade.attempt_id:
        raise ValueError('Attempt identity is required')
    set_state(conn, 'attempt:' + trade.attempt_id, _attempt(trade))


_ATTEMPT_PHASE_INDEX = 'runtime_state_attempt_phase'
_TERMINAL_PHASES = ('new', 'rejected', 'recorded', 'empty', 'expired', 'failed', 'invalid', 'blocked')


def load_attempts(conn):
    """Open attempts, oldest key first. Terminal ones are filtered in SQL (thousands of them
    accumulate), so only the few open records are decoded."""
    import json
    where = ("WHERE key >= 'attempt:' AND key < 'attempt;' "
             f"AND json_extract(value, '$.phase') NOT IN ({','.join('?' * len(_TERMINAL_PHASES))}) ORDER BY key")
    try:  # ~0.5 ms with the phase index (see connect) instead of ~15 ms over thousands of attempts
        rows = conn.execute(f"SELECT value FROM runtime_state INDEXED BY {_ATTEMPT_PHASE_INDEX} {where}",
                            _TERMINAL_PHASES).fetchall()
    except sqlite3.OperationalError:  # no such index (connection not opened by connect)
        rows = conn.execute(f"SELECT value FROM runtime_state {where}", _TERMINAL_PHASES).fetchall()
    return [json.loads(value, object_hook=_decode) for (value,) in rows]


def is_paused(conn):
    return get_state(conn, 'paused') in ('true', True, '1', 1)


def set_paused(conn, paused=True):
    set_state(conn, 'paused', 'true' if paused else 'false')


def is_force_closed(conn, token_id):
    return get_state(conn, f'force_close:{token_id}') in ('true', True, '1', 1)


def clear_force_closed(conn, token_id):
    set_state(conn, f'force_close:{token_id}', 'false')


def is_cooling_down(conn, token_id, now=None):
    val = get_state(conn, f'cooldown:{token_id}')
    if not val:
        return False
    try:
        from datetime import datetime, timezone
        expires = datetime.fromisoformat(val) if isinstance(val, str) else val
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        return current < expires
    except Exception:
        return False


def set_cooldown(conn, token_id, until):
    iso = until.isoformat() if hasattr(until, 'isoformat') else str(until)
    set_state(conn, f'cooldown:{token_id}', iso)


def clear_cooldown(conn, token_id):
    with conn:
        conn.execute('DELETE FROM runtime_state WHERE key = ?', (f'cooldown:{token_id}',))
