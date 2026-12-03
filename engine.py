"""One mutable attempt; side effects stay at explicit venue and storage seams."""
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_UP, InvalidOperation
from uuid import uuid4

D = Decimal
UTC = timezone.utc

@dataclass
class Trade:
    token_id: str
    question: str = ''
    option: str = ''
    reason: str = ''
    screening_result: str = 'fail'
    market: dict = field(default_factory=dict)
    probabilities: list = field(default_factory=list)
    probability: Decimal | None = None
    direction: str = 'BUY'
    budget: Decimal = D('0')
    shares: Decimal = D('0')
    ask: Decimal = D('0')
    bid: Decimal = D('0')
    tick: Decimal = D('.01')
    min_size: Decimal = D('0')
    entry_price: Decimal | None = None
    price_bound: Decimal | None = None
    sl_price: Decimal | None = None
    tp_price: Decimal | None = None
    attempt_id: str = field(default_factory=lambda: uuid4().hex)
    order_id: str | None = None
    trade_ids: list = field(default_factory=list)
    phase: str = 'new'
    fills: list = field(default_factory=list)
    order_type: str = 'FAK'  # 'GTD': resting limit BUY (copy mirror) cancelled at expires_at
    expires_at: datetime | None = None
    submitted_at: datetime | None = None  # when the order was sent (grace before 'unfilled')
    held_at_submit: Decimal | None = None  # shares of the token in our books when it was sent
    copy_meta: dict | None = None  # copy BUY: the copytrade:position metadata (wallet, entry, mode)


# The router (main loop) and the copy lane (its own thread) share one process: the one-attempt-
# per-token check and the durable 'submitting' record happen under this lock (a few ms, no network),
# so two threads can never both send for the same token. BUYs on different tokens never wait for
# each other; cash is guarded by the sleeve headroom and the venue/paper balance. Attempts being
# sent right now are listed in _SENDING so recovery never mistakes them for a crash leftover.
_SUBMIT_LOCK = threading.RLock()
_SENDING: set = set()



DEFAULT_MIN_STOP_TICKS_BELOW_BID = 1
DEFAULT_STOP_SPREAD_BUFFER_TICKS = 1
_min_stop_ticks_below_bid = DEFAULT_MIN_STOP_TICKS_BELOW_BID
_stop_spread_buffer_ticks = DEFAULT_STOP_SPREAD_BUFFER_TICKS


def configure_exits(config=None):
    """Load shared SL clearance settings from strategy config (exits.*)."""
    global _min_stop_ticks_below_bid, _stop_spread_buffer_ticks
    cfg = config or {}
    _min_stop_ticks_below_bid = int(cfg.get('min_stop_ticks_below_bid', DEFAULT_MIN_STOP_TICKS_BELOW_BID))
    _stop_spread_buffer_ticks = int(cfg.get('stop_spread_buffer_ticks', DEFAULT_STOP_SPREAD_BUFFER_TICKS))


def _floor_price(price, tick):
    if price is None or not tick or tick <= 0:
        return price
    return (price / tick).to_integral_value(rounding=ROUND_DOWN) * tick


def stop_price_below_bid(
    bid,
    ask,
    tick,
    sl_price,
    min_ticks_below_bid=None,
    spread_buffer_ticks=None,
):
    """Push a tight SL below the bid; leave an already-wider stop unchanged.

    The stop must sit at least max(min_ticks * tick, spread + buffer ticks)
    below the current best bid, so a buy at the ask is not immediately
    stopped out on the bid. If that clearance is not a valid price, the
    caller keeps the existing 0 < sl < entry check and skips the entry.
    """
    if sl_price is None or bid is None or ask is None or tick is None:
        return sl_price
    values = (sl_price, bid, ask, tick)
    if any(not v.is_finite() or v <= 0 for v in values):
        return sl_price
    min_ticks = D(str(min_ticks_below_bid if min_ticks_below_bid is not None else _min_stop_ticks_below_bid))
    buffer_ticks = D(str(spread_buffer_ticks if spread_buffer_ticks is not None else _stop_spread_buffer_ticks))
    spread = max(D('0'), ask - bid)
    margin = max(min_ticks * tick, spread + buffer_ticks * tick)
    cap = _floor_price(bid - margin, tick)
    if cap is None:
        return sl_price
    return min(sl_price, cap)


def screen(trade, scorer):
    try:
        probabilities = scorer(trade.market)
        if len(probabilities) != len(trade.market['outcomes']) or not probabilities:
            raise ValueError('Invalid outcome distribution')
        tokens=[o['token_id'] for o in trade.market['outcomes']]
        if len(set(tokens)) != len(tokens) or not trade.ask.is_finite() or not trade.bid.is_finite():
            raise ValueError('Invalid market inputs')
        values = [D(str(p)) for p in probabilities]
        if any(not p.is_finite() or not 0 < p < 1 for p in values) or abs(sum(values)-1) > D('.000001'):
            raise ValueError('Invalid outcome distribution')
        index = [o['token_id'] for o in trade.market['outcomes']].index(trade.token_id)
        tick = trade.tick if (getattr(trade, 'tick', None) and trade.tick.is_finite() and trade.tick > 0) else D('.001')
        trade.probabilities = values
        trade.probability = (values[index] / tick).to_integral_value(rounding=ROUND_HALF_EVEN) * tick
        trade.screening_result = 'pass' if trade.probability > trade.ask > 0 else 'fail'
        trade.reason = f'Model probability {trade.probability:.0%}; available purchase price {trade.ask:.0%}.'
    except (ValueError, KeyError, OSError, TypeError, InvalidOperation) as error:
        trade.screening_result, trade.reason = 'fail', f'Model unavailable: {error}'
        trade.probability = None
    return trade


def calculate_exits(trade):
    entry = trade.entry_price if trade.direction == 'SELL' else trade.ask
    p = trade.probability
    if p is None or entry is None or any(not v.is_finite() for v in (p,entry,trade.tick,trade.bid,trade.ask)) or trade.tick not in tuple(map(D,('.1','.01','.005','.0025','.001','.0001'))):
        trade.phase = 'invalid'; return trade
    if not 0 < entry < 1 or not 0 < p < 1:
        trade.phase = 'invalid'; return trade
    odds_entry = entry / (D('1') - entry)
    odds_model = p / (D('1') - p)
    odds_sl = (odds_entry * odds_entry) / odds_model
    raw_sl = odds_sl / (D('1') + odds_sl)
    trade.sl_price, trade.tp_price = _floor_price(raw_sl, trade.tick), _floor_price(p, trade.tick)
    if trade.direction != 'SELL':
        trade.sl_price = stop_price_below_bid(trade.bid, trade.ask, trade.tick, trade.sl_price)
    trade.price_bound = _floor_price(trade.bid, trade.tick) if trade.direction == 'SELL' else _floor_price(trade.ask, trade.tick)
    if not 0 < trade.sl_price < entry < trade.tp_price < 1 or not 0 < trade.price_bound < 1:
        trade.phase = 'invalid'
    return trade


def submit(trade, client, connection, submit_order=None, now=None, require_exits=True, quote=None):
    """require_exits=False is only for mirror-mode copy BUYs, which exit when the whale exits.
    quote: the book already read for this decision (reused by the venue pre-flight)."""
    import store
    if trade.phase != 'new':
        return trade
    if require_exits and (any(v is None or not v.is_finite() or not 0 < v < 1 for v in (trade.sl_price,trade.tp_price)) or trade.sl_price >= trade.tp_price):
        trade.phase='invalid';return trade
    if trade.price_bound is None or not trade.price_bound.is_finite() or not 0 < trade.price_bound < 1:
        trade.phase = 'invalid'; return trade
    with _SUBMIT_LOCK:
        open_attempts = store.load_attempts(connection)
        # One open order per token, except that an unresolved BUY never holds up a SELL (a
        # wallet exit is followed at once; shares a late BUY fill adds are sold on the next exit).
        if any(item['token_id'] == trade.token_id and (trade.direction == 'BUY' or item.get('direction', 'BUY') == 'SELL')
               for item in open_attempts):
            trade.phase = 'blocked'; return trade
        if trade.direction not in ('BUY', 'SELL'):
            trade.phase = 'invalid'; return trade
        if trade.direction == 'BUY':
            limit=store.get_state(connection,'weekly_loss_limit')
            if store.is_paused(connection):
                trade.phase='blocked';trade.reason='Execution paused by operator';return trade
            if trade.screening_result != 'pass' or (require_exits and (trade.sl_price is None or trade.tp_price is None)) or not buying_allowed(connection,limit,now or datetime.now(UTC)):
                trade.phase='blocked';return trade
        quantity = trade.budget if trade.direction == 'BUY' else trade.shares
        if not quantity.is_finite() or quantity <= 0:
            trade.phase = 'invalid'; return trade
        if trade.order_type == 'GTD' and (trade.direction != 'BUY' or trade.expires_at is None):
            trade.phase = 'invalid'; return trade
        trade.phase = 'submitting'
        trade.submitted_at = datetime.now(UTC)
        trade.held_at_submit = _held(connection, trade.token_id)
        _SENDING.add(trade.attempt_id)
        try:
            store.save_attempt(connection, trade)
        except Exception:
            _SENDING.discard(trade.attempt_id)
            raise
    arguments = dict(token_id=trade.token_id, side=trade.direction, order_type=trade.order_type)
    if trade.order_type == 'GTD':
        # Venue-side expiry is only a safety net (the SDK needs >= 3 min); the copy lane cancels
        # the order itself at trade.expires_at.
        import time as _time
        arguments.update(price=str(trade.price_bound), size=str(trade.shares),
                         expiration=max(int(trade.expires_at.timestamp()), int(_time.time())) + 200)
    elif trade.direction == 'BUY':
        arguments.update(amount=str(trade.budget),max_price=str(trade.price_bound),max_spend=str(trade.budget))
    else:
        arguments.update(shares=str(trade.shares),min_price=str(trade.price_bound))
    if quote is not None:
        arguments['book'] = quote
    try:
        if submit_order is None:
            from venue import submit as submit_order
        response = submit_order(client,**arguments)
        if not response['ok']:
            trade.phase = 'rejected'
        else:
            trade.order_id = response.get('order_id')
            trade.trade_ids = response.get('trade_ids', [])
            trade.phase = 'pending' if trade.order_id else 'uncertain'
    except Exception as error:
        # Pre-flight failures never reached the venue: terminal rejection, retried next cycle.
        # Anything after sending stays uncertain until confirm() resolves it.
        from venue import PreflightError
        if isinstance(error, PreflightError):
            trade.phase = 'rejected'
            trade.reason = f"{trade.reason} | pre-flight: {error}" if trade.reason else f"pre-flight: {error}"
        else:
            trade.phase = 'uncertain'
    try:
        store.save_attempt(connection, trade)
    finally:
        _SENDING.discard(trade.attempt_id)
    return trade


def _save_confirmed_fills(trade, connection):
    """Write confirmed fills, or fail the attempt so it cannot occupy the in-flight BUY slot."""
    import store
    try:
        store.save_fills(connection, trade)
    except Exception as error:
        trade.phase = 'failed'
        note = f"save_fills failed: {error}"
        trade.reason = f"{trade.reason} | {note}" if trade.reason else note
        store.save_attempt(connection, trade)
        print(f"[engine] {note} for {trade.token_id} order {trade.order_id}; attempt marked failed", flush=True)
    return trade


def _held(connection, token_id):
    import queries
    return sum((h['shares'] for h in queries.holdings(connection, token_id)), D('0'))


def _live_view(client):
    """A venue whose order/trade/position listings lag its fills (not a paper client, which settles
    at once and has no position listing lag)."""
    return client is not None and hasattr(client, 'list_positions') and not hasattr(client, 'settle_position')


def _in_fill_grace(trade, client=None):
    """True while a sent order is younger than its grace on a live venue: venue.FILL_GRACE_SECONDS, or
    the short venue.FAK_SELL_GRACE_SECONDS for a FAK SELL (it cannot rest, so a miss shows within seconds)."""
    from venue import FILL_GRACE_SECONDS, FAK_SELL_GRACE_SECONDS
    grace = FAK_SELL_GRACE_SECONDS if trade.direction == 'SELL' and trade.order_type == 'FAK' else FILL_GRACE_SECONDS
    sent = trade.submitted_at
    if not isinstance(sent, datetime) or (client is not None and not _live_view(client)):
        return False
    return (datetime.now(UTC) - sent).total_seconds() < grace


def _position_outcome(trade, client, connection):
    """Final phase from the venue position after the grace: 'recorded' when it moved in the order's
    direction since the send (a BUY grew it, a SELL shrank it; sync_onchain_positions books the
    shares), else the unfilled phase ('expired' GTD / 'empty'). None while it cannot be read.
    Whatever the order status says (cancelled, zero matched, unlisted), only the position decides."""
    from venue import position_size
    unfilled = 'expired' if trade.order_type == 'GTD' else 'empty'
    if not _live_view(client):
        return unfilled  # paper/test clients: the order facts are final
    size = position_size(client, trade.token_id)
    if size is None:
        return None
    if trade.held_at_submit is None:
        # Sent before the baseline existed: nothing tells a fill from no fill, but when our books
        # already equal the venue there is nothing left to book (the sync took any fill).
        return 'recorded' if abs(size - _held(connection, trade.token_id)) < D('.01') else None
    base = trade.held_at_submit
    moved = size - base >= D('.01') if trade.direction == 'BUY' else base - size >= D('.01')
    return 'recorded' if moved else unfilled


def _already_booked(trade, client, connection, shares):
    """True when the venue sync already booked these fills (they would count twice): our books moved
    by them since the send, or (no send baseline) already equal the venue position."""
    held = _held(connection, trade.token_id)
    if trade.held_at_submit is not None:
        moved = held - trade.held_at_submit if trade.direction == 'BUY' else trade.held_at_submit - held
        return moved >= shares - D('.01')
    if not _live_view(client):
        return False
    from venue import position_size
    size = position_size(client, trade.token_id)
    return size is not None and abs(size - held) < D('.01')


def _settle_by_position(trade, client, connection):
    """Grace over and the order facts give no fill: let the venue position decide (see _position_outcome)."""
    import store
    if _in_fill_grace(trade, client):
        return trade
    phase = _position_outcome(trade, client, connection)
    if phase is not None:
        trade.phase = phase
        store.save_attempt(connection, trade)
    return trade


def confirm(trade, client, connection, attempt_result=None):
    import store
    if trade.phase not in ('pending', 'confirmed', 'uncertain') or not trade.order_id:
        if trade.phase == 'uncertain' and not trade.order_id and client is not None and _in_fill_grace(trade, client):
            return trade  # the venue may not list a just-sent order or its position yet
        if trade.phase == 'uncertain' and not trade.order_id and trade.held_at_submit is not None and _live_view(client):
            return _settle_by_position(trade, client, connection)
        if trade.phase == 'uncertain' and not trade.order_id and client is not None:
            has_venue_activity = False
            has_checker = False
            if hasattr(client, 'list_positions'):
                has_checker = True
                try:
                    positions = client.list_positions()
                    items = positions.iter_items() if hasattr(positions, 'iter_items') else positions
                    has_venue_activity = any(str(getattr(p, 'token_id', '')) == trade.token_id and getattr(p, 'current_size', 0) > 0 for p in items)
                except Exception:
                    pass
            if hasattr(client, 'list_open_orders') and not has_venue_activity:
                has_checker = True
                try:
                    orders = client.list_open_orders()
                    items = orders.iter_items() if hasattr(orders, 'iter_items') else orders
                    has_venue_activity = any(getattr(o, 'asset_id', None) == trade.token_id for o in items)
                except Exception:
                    pass
            if has_checker and not has_venue_activity:
                trade.phase = 'empty'
                store.save_attempt(connection, trade)
        return trade
    if trade.phase == 'confirmed':
        return _save_confirmed_fills(trade, connection)
    try:
        if attempt_result is None:
            from venue import attempt_result
        result = attempt_result(client,trade.order_id,trade.trade_ids)
        if result['terminal'] and not result['trades']:
            # No fill listed, whatever the order status says (null, cancelled, zero matched): the
            # venue lists matches late. Re-check the token's trades since the send; without one,
            # the venue position after the grace decides.
            from venue import order_trades_since
            found = order_trades_since(client, trade.order_id, trade.token_id, trade.submitted_at)
            if found - set(trade.trade_ids):
                trade.trade_ids = sorted(set(trade.trade_ids) | found)
                store.save_attempt(connection, trade)
                result = attempt_result(client, trade.order_id, trade.trade_ids)
            else:
                return _settle_by_position(trade, client, connection)
        records = result['trades']
        confirmed = [];seen=set()
        for record in records:
            if not record.get('trade_id') or record['trade_id'] in seen:
                raise ValueError('Duplicate or missing trade identity')
            seen.add(record['trade_id'])
            if record['status'] not in ('CONFIRMED','FAILED'):
                return trade
            if record['order_id'] != trade.order_id or record['token_id'] != trade.token_id or record['side'] != trade.direction:
                raise ValueError('Fill identity mismatch')
            if record['status'] == 'FAILED':
                continue
            shares,price=D(str(record['shares'])),D(str(record['execution_price']))
            if not shares.is_finite() or not price.is_finite() or shares <= 0 or not 0 < price < 1:
                raise ValueError('Invalid fill facts')
            if getattr(trade, 'tick', None) and trade.tick > 0:
                price = (price / trade.tick).to_integral_value(rounding=ROUND_HALF_EVEN) * trade.tick
            if (trade.direction == 'BUY' and price > trade.price_bound) or (trade.direction == 'SELL' and price < trade.price_bound):
                raise ValueError('Fill violates bound')
            if not isinstance(record['executed_at'],datetime) or record['executed_at'].tzinfo is None:
                raise ValueError('Invalid fill clock')
            confirmed.append(dict(trade_id=record['trade_id'],shares=shares,execution_price=price,executed_at=record['executed_at']))
        spend = sum((f['shares']*f['execution_price'] for f in confirmed), D(0))
        if trade.direction == 'BUY' and spend.quantize(D('.01'), rounding=ROUND_HALF_EVEN) > trade.budget:
            raise ValueError('Fill exceeds requested quantity')
        if trade.direction == 'SELL' and sum((f['shares'] for f in confirmed), D(0)).quantize(D('.01'), rounding=ROUND_HALF_EVEN) > trade.shares.quantize(D('.01'), rounding=ROUND_HALF_EVEN):
            raise ValueError('Fill exceeds requested quantity')
        if not result['terminal']:
            return trade
        trade.fills=confirmed
        if confirmed and _already_booked(trade, client, connection, sum((f['shares'] for f in confirmed), D(0))):
            trade.phase = 'recorded'  # the venue sync booked these shares first: never twice
            store.save_attempt(connection, trade)
            return trade
        # A resting limit that ended (cancelled at expiry / venue-expired) without fills is 'expired'.
        trade.phase='confirmed' if confirmed else 'failed' if records else ('expired' if trade.order_type == 'GTD' else 'empty')
        store.save_attempt(connection,trade)
        if confirmed:
            _save_confirmed_fills(trade, connection)
    except Exception:
        if trade.phase != 'failed':
            trade.phase='uncertain'; store.save_attempt(connection,trade)
            if trade.order_id and _live_view(client):
                _settle_by_position(trade, client, connection)  # unreadable facts never stay open forever
    return trade


def week_bounds(now):
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('Clock must be timezone aware')
    now=now.astimezone(UTC)
    start=(now-timedelta(days=now.weekday())).replace(hour=0,minute=0,second=0,microsecond=0)
    return start,start+timedelta(days=7)


def weekly_cap(limit):
    """Return a positive weekly loss cap, or None when the cap is disabled (null/0)."""
    if limit is None:
        return None
    try:
        value = limit if isinstance(limit, D) else D(str(limit))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not value.is_finite() or value <= 0:
        return None
    return value


def buying_allowed(connection, limit, now):
    import store,queries
    cap = weekly_cap(limit)
    if cap is None:
        return True
    start,end=week_bounds(now)
    pause=store.get_state(connection,'buy_paused_until')
    if pause and datetime.fromisoformat(pause) > now:
        return False
    if queries.weekly_loss(connection,start,end) >= cap:
        store.set_state(connection,'buy_paused_until',end.isoformat()); return False
    return True


def _force_close_flags(connection):
    """Active force-close keys (token ids or question fragments), read once per pass."""
    import store
    try:
        keys = [row[0] for row in connection.execute("SELECT key FROM runtime_state WHERE key LIKE 'force_close:%'")]
        return [key[len('force_close:'):] for key in keys if store.get_state(connection, key) in ('true', True, '1', 1)]
    except Exception:
        return []


def _is_force_closed_match(connection, token_id, question="", flags=None):
    """flags: _force_close_flags() already read for this pass (None: read them now)."""
    flags = _force_close_flags(connection) if flags is None else flags
    return any(k and (k == token_id or k in token_id or (question and k.lower() in question.lower())) for k in flags)


def _clear_force_closed_match(connection, token_id, question=""):
    import store
    store.clear_force_closed(connection, token_id)
    try:
        for row in connection.execute("SELECT key FROM runtime_state WHERE key LIKE 'force_close:%'"):
            k = row[0][len('force_close:'):]
            if k and (k == token_id or k in token_id or (question and k.lower() in question.lower())):
                store.set_state(connection, row[0], 'false')
    except Exception:
        pass



def _drop_spent_force_closes(connection):
    """Clear force_close:<token id> flags of tokens no longer held. A full copy exit sets the flag
    and clears it only when its own order confirms; a SELL that settled later (late-listed fill,
    venue sync) left it on, and a copy of that token bought afterwards would be sold at once.
    Flags by market-name fragment (operator) are never touched here."""
    import store, queries
    try:
        held = {h['token_id'] for h in queries.holdings(connection)}
        for key in _force_close_flags(connection):
            if key.isdigit() and len(key) >= 20 and key not in held:
                store.clear_force_closed(connection, key)
    except Exception:
        pass


def _stored_exit_prices(connection, token_id, tick=None):
    import queries
    active_lots = [lot for lot in queries.purchase_lots(connection, token_id) if lot['remaining'] > 0]
    sl_lots = [lot for lot in active_lots if lot['sl_price'] is not None]
    tp_lots = [lot for lot in active_lots if lot['tp_price'] is not None]
    stored_sl = (sum(lot['remaining'] * lot['sl_price'] for lot in sl_lots) / sum(lot['remaining'] for lot in sl_lots)) if sl_lots else None
    stored_tp = (sum(lot['remaining'] * lot['tp_price'] for lot in tp_lots) / sum(lot['remaining'] for lot in tp_lots)) if tp_lots else None
    if tick:
        if stored_sl is not None:
            stored_sl = _floor_price(stored_sl, tick)
        if stored_tp is not None:
            stored_tp = _floor_price(stored_tp, tick)
    return stored_sl, stored_tp


def _persist_lot_exits(connection, token_id, sl_price, tp_price):
    if sl_price is None and tp_price is None:
        return
    with connection:  # commit now: an open write transaction would block the copy lane's writes
        connection.execute(
            "UPDATE buy_fills SET sl_price = coalesce(sl_price, ?), tp_price = coalesce(tp_price, ?) WHERE token_id = ?",
            (str(sl_price) if sl_price is not None else None, str(tp_price) if tp_price is not None else None, token_id),
        )


def apply_held_exits(trade, connection):
    """Pin SL/TP to the prices stored at entry. Do not recalculate from the live model."""
    stored_sl, stored_tp = _stored_exit_prices(connection, trade.token_id, trade.tick)
    if stored_sl is not None and stored_tp is not None and 0 < stored_sl < stored_tp < 1:
        trade.sl_price, trade.tp_price = stored_sl, stored_tp
        trade.price_bound = _floor_price(trade.bid, trade.tick) if trade.bid and trade.bid > 0 else (trade.entry_price or D('0.5'))
        if trade.price_bound and 0 < trade.price_bound < 1:
            trade.phase = 'new'
        return trade
    calculate_exits(trade)
    if trade.phase != 'invalid' and trade.sl_price is not None and trade.tp_price is not None:
        _persist_lot_exits(connection, trade.token_id, trade.sl_price, trade.tp_price)
    return trade


def mirror_managed(connection, token_id, mode=None):
    """Copy positions in mirror mode exit only with their whale (or an operator force-close), never on TP/SL.
    mode: copy_trading_mode already read for this pass (None: read it now)."""
    import store
    mode = store.get_state(connection, 'copy_trading_mode') if mode is None else mode
    return mode == 'mirror' and store.get_state(connection, f'copytrade:position:{token_id}') is not None


def score_markets(scorer, markets):
    """{id(market): outcome probabilities, or the exception scoring raised}, each market scored once
    per cycle (not once per outcome). A scorer with .batch scores the whole cycle in one model call."""
    out = {}
    batch = getattr(scorer, 'batch', None)
    if batch is not None and markets:
        try:
            out = {id(m): r for m, r in zip(markets, batch(markets))}
        except Exception:
            out = {}
    for m in markets:
        if id(m) not in out:
            try:
                out[id(m)] = scorer(m)
            except Exception as error:
                out[id(m)] = error
    return out


def _cached_scorer(scorer, scores):
    """scorer(market) answered from score_markets(); the same result or exception, no model call."""
    def cached(market):
        result = scores[id(market)] if id(market) in scores else scorer(market)
        if isinstance(result, Exception):
            raise result
        return result
    return cached


def submit_exit(trade, client, connection, now, force_close=False, question=''):
    """Submit a SELL and clear force-close only after a confirmed (or recorded) fill."""
    import store
    if trade.shares < D('.01') or trade.phase != 'new':
        return trade
    submit(trade, client, connection, now=now)
    confirm(trade, client, connection)
    if trade.phase in ('confirmed', 'recorded'):
        store.set_cooldown(connection, trade.token_id, now + timedelta(hours=12))
        if force_close:
            _clear_force_closed_match(connection, trade.token_id, question)
    return trade



def _decimal_field(obj, *names):
    """First finite Decimal attribute or mapping value among names, or None."""
    for name in names:
        val = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
        if val is None or val == "":
            continue
        try:
            out = D(str(val))
        except (InvalidOperation, ValueError, TypeError):
            continue
        if out.is_finite():
            return out
    return None


def _venue_entry_price(position, account_trades, token_id):
    """Price for an unsynced venue lot: the position average, else a BUY vwap from trades."""
    price = _decimal_field(position, "avg_price", "average_price", "avgPrice", "avg_entry_price")
    if price is not None and D("0") < price <= D("1"):
        return price
    bought = D("0")
    spent = D("0")
    for trade in account_trades:
        asset = str(getattr(trade, "asset_id", None) or getattr(trade, "token_id", None) or "")
        side = str(getattr(trade, "side", "") or "").upper()
        if asset != str(token_id) or side != "BUY":
            continue
        shares = _decimal_field(trade, "shares", "size", "matched_amount")
        px = _decimal_field(trade, "price", "execution_price")
        if shares is None or px is None or shares <= 0 or not (D("0") < px <= D("1")):
            continue
        bought += shares
        spent += shares * px
    if bought > 0:
        return spent / bought
    return None


def _settlement_price(position):
    """0 or 1 when a venue position has resolved, else None."""
    if position is None:
        return None
    status = str(getattr(position, "status", "") or "")
    if "REDEEMABLE" not in status and "CLOSED" not in status:
        return None
    price = _decimal_field(position, "current_price", "cur_price", "price", "payout")
    if price is None:
        return None
    if price == D("0") or price == D("1"):
        return price
    return None


def sync_onchain_positions(connection, client):
    """Synchronize open venue positions into local accounting store."""
    if client is None or not hasattr(client, 'list_positions'):
        return
    import queries, store
    try:
        # All venue reads happen before the write transaction: the copy lane writes the same DB
        # from its own thread, and a lock held across network calls would stall it.
        positions = client.list_positions()
        items = list(positions.iter_items() if hasattr(positions, 'iter_items') else positions)
        if hasattr(client, 'get_balance_allowance'):
            try:
                bal = client.get_balance_allowance(asset_type='COLLATERAL')
                if hasattr(bal, 'balance'):
                    collateral_usdc = (D(str(bal.balance)) / D('1000000')).quantize(D('0.01'))
                    with connection:
                        connection.execute(
                            "INSERT OR REPLACE INTO runtime_state VALUES ('collateral_balance', ?)",
                            (str(collateral_usdc),),
                        )
            except Exception:
                pass
        open_sizes = {str(p.token_id): getattr(p, 'current_size', D('0')) for p in items
                      if getattr(p, 'current_size', D('0')) > 0 and 'REDEEMABLE' not in str(getattr(p, 'status', '')) and 'CLOSED' not in str(getattr(p, 'status', ''))}
        account_trades = []
        held_now = {h['token_id']: h['shares'] for h in queries.holdings(connection)}
        needs_trades = any(
            held_now.get(tok, D('0')) - size >= D('0.01') or size - held_now.get(tok, D('0')) >= D('0.01')
            for tok, size in {**{t: D('0') for t in held_now}, **open_sizes}.items()
        )
        if hasattr(client, 'list_account_trades') and needs_trades:
            try:
                trades_iter = client.list_account_trades()
                account_trades = list(trades_iter.iter_items() if hasattr(trades_iter, 'iter_items') else trades_iter)
            except Exception:
                account_trades = []
        now_iso = datetime.now(UTC).isoformat()
        venue_sizes: dict[str, D] = {}
        items_by_token = {str(p.token_id): p for p in items}
        with connection:
            for p in items:
                size = getattr(p, 'current_size', D('0'))
                tok = str(p.token_id)
                status_str = str(getattr(p, 'status', ''))
                if size > 0 and 'REDEEMABLE' not in status_str and 'CLOSED' not in status_str:
                    venue_sizes[tok] = size
                    held = sum((lot['remaining'] for lot in queries.purchase_lots(connection, tok)), D('0'))
                    if held < size:
                        delta = size - held
                        entry = _venue_entry_price(p, account_trades, tok)
                        if entry is None:
                            continue
                        price = str(entry)
                        option = str(getattr(p, 'outcome', 'YES') or 'YES')
                        title = str(getattr(p, 'title', tok) or tok)
                        existing_pk = connection.execute("SELECT 1 FROM buy_fills WHERE buy_fill_id = ?", (f"onchain:{tok}",)).fetchone()
                        buy_fill_id = f"onchain:{tok}" if not existing_pk else f"onchain:{tok}:{datetime.now(UTC).strftime('%Y%m%d%H%M%S%f')}"
                        sl_val, tp_val = None, None
                        import json
                        for a_row in connection.execute("SELECT key, value FROM runtime_state WHERE key LIKE 'attempt:%'").fetchall():
                            try:
                                v = json.loads(a_row['value'])
                                if v.get('token_id') == tok:
                                    if v.get('sl_price') is not None:
                                        sl_val = v['sl_price'].get('__decimal__') if isinstance(v['sl_price'], dict) else str(v['sl_price'])
                                    if v.get('tp_price') is not None:
                                        tp_val = v['tp_price'].get('__decimal__') if isinstance(v['tp_price'], dict) else str(v['tp_price'])
                                    if v.get('copy_meta') and v.get('direction') == 'BUY' and v.get('order_id'):
                                        # shares from a copy BUY that reached the venue stay a copy position
                                        store.set_copy_position(connection, tok, v['copy_meta'], only_if_missing=True)
                                    if v.get('phase') in ('uncertain', 'pending', 'submitting', 'empty'):
                                        v['phase'] = 'recorded'
                                        connection.execute("INSERT OR REPLACE INTO runtime_state VALUES (?,?)", (a_row['key'], json.dumps(v)))
                            except Exception:
                                pass
                        connection.execute(
                            "INSERT OR IGNORE INTO candidates VALUES (?,?,?,?,?)",
                            (tok, 'pass', title, option, 'Synchronized from venue portfolio'),
                        )
                        connection.execute(
                            "INSERT OR IGNORE INTO buy_fills VALUES (?,?,?,?,?,?,?,?)",
                            (buy_fill_id, tok, option, str(delta), price, sl_val, tp_val, now_iso),
                        )
                        if sl_val or tp_val:
                            connection.execute(
                                "UPDATE buy_fills SET sl_price = coalesce(sl_price, ?), tp_price = coalesce(tp_price, ?) WHERE token_id = ?",
                                (sl_val, tp_val, tok),
                            )
            # Reconcile closed/redeemed positions: if SQLite holds shares no longer active on venue
            for h in queries.holdings(connection):
                tok = h['token_id']
                v_size = venue_sizes.get(tok, D('0'))
                if h['shares'] > v_size and (h['shares'] - v_size) >= D('0.01'):
                    delta = h['shares'] - v_size
                    exit_price = None
                    for trade in account_trades:
                        if getattr(trade, 'asset_id', None) == tok and getattr(trade, 'side', None) == 'SELL':
                            px = getattr(trade, 'price', None)
                            if px is not None:
                                p_dec = D(str(px))
                                if 0 < p_dec <= 1:
                                    exit_price = str(p_dec)
                                    break
                    if exit_price is None:
                        venue_item = items_by_token.get(tok)
                        settled = _settlement_price(venue_item)
                        if settled is None:
                            continue
                        exit_price = str(settled)
                    store.record_exit_fills(connection, tok, delta, exit_price, now_iso, f'onchain_exit:{now_iso}')  # one id per booking: a second partial exit of the same lot must not collide with the first
                    store.set_cooldown(connection, tok, datetime.now(UTC) + timedelta(hours=12))
                    import json
                    for a_row in connection.execute("SELECT key, value FROM runtime_state WHERE key LIKE 'attempt:%'").fetchall():
                        try:
                            v = json.loads(a_row['value'])
                            if v.get('token_id') == tok and v.get('phase') in ('uncertain', 'pending', 'submitting'):
                                v['phase'] = 'recorded'
                                connection.execute("INSERT OR REPLACE INTO runtime_state VALUES (?,?)", (a_row['key'], json.dumps(v)))
                        except Exception:
                            pass
        from copytrade.executor import heal_copy_markers
        heal_copy_markers(connection)  # a copy whose marker was lost or never set must not get router SL/TP
    except Exception:
        pass


def tick(connection,client,scorer,markets,amount_per_buy,weekly_loss_limit,now):
    """Recover first, exit holdings next, then gate each individual new buy."""
    import store,queries
    if not amount_per_buy.is_finite() or amount_per_buy <= 0:
        raise ValueError('Settings must be positive')
    if weekly_loss_limit is not None:
        try:
            parsed_limit = weekly_loss_limit if isinstance(weekly_loss_limit, D) else D(str(weekly_loss_limit))
        except (InvalidOperation, ValueError, TypeError):
            raise ValueError('Settings must be positive')
        if not parsed_limit.is_finite() or parsed_limit < 0:
            raise ValueError('Settings must be positive')
    store.set_state(connection,'weekly_loss_limit', weekly_cap(weekly_loss_limit) or D('0'))
    store.set_state(connection,'amount_per_buy',amount_per_buy)
    for state in store.load_attempts(connection):
        trade=Trade(**state)
        if trade.attempt_id in _SENDING:
            continue  # being sent right now by the copy lane thread, not a crash leftover
        if trade.phase == 'submitting':
            trade.phase='uncertain';store.save_attempt(connection,trade)
        confirm(trade,client,connection)
    sync_onchain_positions(connection, client)
    _drop_spent_force_closes(connection)
    attempts=[]
    handled_tokens=set()
    scorer = _cached_scorer(scorer, score_markets(scorer, markets))
    copy_mode = store.get_state(connection, 'copy_trading_mode')
    flags = _force_close_flags(connection)
    for market in markets:
        for outcome in market['outcomes']:
            t=Trade(outcome['token_id'],market['question'],outcome['option'],market=market,ask=D(str(outcome['ask'])),bid=D(str(outcome['bid'])),tick=D(str(outcome['tick'])),min_size=D(str(outcome['min_size'])))
            screen(t,scorer)
            held=queries.holdings(connection,t.token_id)
            if held:
                handled_tokens.add(t.token_id)
                t.direction='SELL';t.shares=held[0]['shares'];t.entry_price=queries.average_purchase_price(connection,t.token_id,remaining=True)
                force_close = _is_force_closed_match(connection, t.token_id, market.get('question', ''), flags)
                if not force_close and mirror_managed(connection, t.token_id, copy_mode):
                    continue  # copy positions exit with their wallet: no model SL/TP is set or checked
                apply_held_exits(t, connection)
                if force_close and not (t.bid and t.bid > 0):
                    continue  # no buyer: a forced SELL cannot fill, wait for a bid
                if force_close:
                    t.phase = 'new'
                    t.price_bound = _floor_price(t.bid, t.tick)
                    t.sl_price, t.tp_price = D('0.01'), D('0.99')
                if force_close or (t.phase != 'invalid' and t.sl_price is not None and t.tp_price is not None and (t.bid <= t.sl_price or t.bid >= t.tp_price)):
                    submit_exit(t,client,connection,now,force_close=force_close,question=market.get('question', ''))
                    if force_close:
                        flags = _force_close_flags(connection)  # a filled forced SELL clears its key
                    if t.phase != 'new':  # dust below 0.01 shares is never sent; don't report it
                        attempts.append(t)
            elif t.screening_result == 'pass':
                if store.is_cooling_down(connection, t.token_id, now):
                    t.screening_result = 'fail'
                    t.reason = f'Token {t.token_id} is in post-exit cooldown'
                    store.save_candidate(connection, t, now=now)
                    continue
                store.save_candidate(connection,t,now=now);calculate_exits(t)
                if t.phase == 'invalid' or t.price_bound is None:
                    continue
                edge = max(D('0'), t.probability - t.ask) if t.probability is not None else D('0')
                mult = min(D('2'), D('1') + D('3') * edge)
                if t.min_size >= D('5'):
                    min_cost = (t.min_size * t.price_bound).quantize(D('.01'), rounding=ROUND_UP)
                    t.budget = min(amount_per_buy, min_cost)
                else:
                    t.budget = (amount_per_buy * mult).quantize(D('.01'))
                    min_cost = (t.min_size * t.price_bound).quantize(D('.01'), rounding=ROUND_UP)
                avail_cash = queries.collateral_cash(connection)
                copy_state_val = store.get_state(connection, 'copy_trading_allocation_pct')
                if copy_state_val is not None:
                    copy_alloc = D(str(copy_state_val))
                elif store.get_state(connection, 'copy_trading_enabled', False):
                    copy_alloc = D('0.50')
                else:
                    copy_alloc = D('0.00')
                router_state = store.get_state(connection, 'router_allocation_pct')
                model_alloc = D(str(router_state)) if router_state is not None else max(D('0.00'), D('1.00') - copy_alloc)
                if avail_cash is not None:
                    # router sleeve: (1 - allocation_pct) of capital minus what router positions already cost
                    avail_cash = queries.sleeve_headroom(connection, avail_cash, model_alloc, copy_sleeve=False).quantize(D('.01'), rounding=ROUND_DOWN)
                    cash_ok = avail_cash >= min_cost
                    t.budget = min(t.budget, avail_cash)
                else:
                    cash_ok = True
                if t.phase != 'invalid' and t.budget/t.price_bound >= t.min_size and cash_ok and buying_allowed(connection,weekly_loss_limit,now):
                    submit(t,client,connection,now=now);confirm(t,client,connection);attempts.append(t)
            else:
                store.save_candidate(connection,t,now=now)
    # Holdings not screened above: filter first, then read every needed book in one parallel batch.
    leftover = []
    for held_info in queries.holdings(connection):
        tok = held_info['token_id']
        if tok in handled_tokens:
            continue
        row = connection.execute("SELECT question, option FROM candidates WHERE token_id=?", (tok,)).fetchone()
        q_text = row['question'] if row else tok
        opt_text = row['option'] if row else 'YES'
        if not _is_force_closed_match(connection, tok, q_text, flags) and mirror_managed(connection, tok, copy_mode):
            continue
        leftover.append((held_info, tok, q_text, opt_text))
    if client is None:
        leftover = []
    from venue import quotes, parallel_map, NoBook
    books = quotes(client, [tok for _, tok, _, _ in leftover]) if leftover else {}
    # A raw book read only for tokens whose quote failed on a book that exists (NoBook: there is none).
    unquoted = [tok for _, tok, _, _ in leftover if not isinstance(books.get(tok), (dict, NoBook))]
    raw_books = dict(zip(unquoted, parallel_map(lambda tok: client.get_order_book(token_id=tok), unquoted)))
    for held_info, tok, q_text, opt_text in leftover:
        force_close = _is_force_closed_match(connection, tok, q_text, flags)
        if not force_close and mirror_managed(connection, tok, copy_mode):
            continue
        entry_p = queries.average_purchase_price(connection, tok, remaining=True)
        bid, tick_val, min_size_val, ask_val = None, None, None, D('1')
        has_quote = False
        quoted = books.get(tok)
        if isinstance(quoted, dict):
            bid, tick_val, min_size_val, ask_val = quoted['bid'], quoted['tick'], quoted['min_size'], quoted['ask']
            has_quote = True
        else:
            try:
                book = raw_books.get(tok)
                if isinstance(book, Exception) or book is None:
                    raise book or ValueError('no book')
                bids = [level.price for level in book.bids if getattr(level, 'size', 0) > 0]
                if bids:
                    bid = max(bids)
                    has_quote = True
                tick_val = getattr(book, 'tick_size', D('0.01'))
                min_size_val = getattr(book, 'min_order_size', D('1'))
            except Exception:
                pass
        if not has_quote or (force_close and not (bid and bid > 0)):
            continue  # no book / no buyer: wait instead of forcing an unfillable SELL
        t = Trade(
            tok, q_text, opt_text,
            ask=ask_val, bid=bid, tick=tick_val, min_size=min_size_val,
            direction='SELL', shares=held_info['shares'],
            entry_price=entry_p, phase='new',
        )
        apply_held_exits(t, connection)
        if force_close:
            t.phase = 'new'
            t.price_bound = _floor_price(bid, tick_val)
            t.sl_price, t.tp_price = D('0.01'), D('0.99')
        sl_hit = t.sl_price is not None and bid is not None and bid <= t.sl_price
        tp_hit = t.tp_price is not None and bid is not None and bid >= t.tp_price
        if force_close or sl_hit or tp_hit:
            submit_exit(t, client, connection, now, force_close=force_close, question=q_text)
            if force_close:
                flags = _force_close_flags(connection)
            if t.phase != 'new':
                attempts.append(t)
    buying_allowed(connection,weekly_loss_limit,now)
    return attempts
