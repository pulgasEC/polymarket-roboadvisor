"""Official SDK calls; acceptance is never treated as a confirmed fill."""
from decimal import Decimal as D, ROUND_DOWN
from datetime import datetime, timezone
import threading
from concurrent.futures import ThreadPoolExecutor


BOOK_WORKERS = 8      # bounded pool for parallel venue reads (books, per-token fallbacks)
BOOKS_PER_REQUEST = 100  # token ids per batch /books request
_POOL = None
_POOL_LOCK = threading.Lock()


def parallel_map(fn, items):
    """[fn(item) or the exception it raised] in input order, run on a shared bounded thread pool.

    The pool is long-lived so per-thread HTTP clients (ShadowClient market_factory) are reused."""
    global _POOL
    items = list(items)
    if len(items) <= 1:
        return [_call(fn, item) for item in items]
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = ThreadPoolExecutor(max_workers=BOOK_WORKERS, thread_name_prefix='venue-read')
    return list(_POOL.map(lambda item: _call(fn, item), items))


def _call(fn, item):
    try:
        return fn(item)
    except Exception as error:
        return error


class NoBook(ValueError):
    """The batch /books answer had no book for this token (no orderbook: closed or resolved market)."""


def quotes(client, token_ids):
    """{token_id: quote() dict, or the exception quote() would raise} for many tokens at once.

    Books come from the batch /books endpoint (chunks fetched in parallel). A token the batch
    answered without a book gets NoBook (a single read would only be rejected too); the tokens of
    a failed chunk, or of a client without the batch endpoint, fall back to quote(), in parallel."""
    ids = list(dict.fromkeys(str(t) for t in token_ids if t))
    out = {}
    if not ids:
        return out
    batch = getattr(client, 'get_order_books', None)
    if batch is not None:
        chunks = [ids[i:i + BOOKS_PER_REQUEST] for i in range(0, len(ids), BOOKS_PER_REQUEST)]
        for chunk, books in zip(chunks, parallel_map(lambda chunk: batch(token_ids=chunk), chunks)):
            if isinstance(books, Exception):
                continue
            out.update((token, NoBook(f'No orderbook for {token[:12]}…')) for token in chunk)
            for book in books:
                token = str(getattr(book, 'asset_id', ''))
                if not isinstance(out.get(token), NoBook):
                    continue  # not asked for in this chunk, or already answered
                out[token] = _call(lambda b: _quote_from_book(b, token), book)
    missing = [t for t in ids if t not in out]
    for token, result in zip(missing, parallel_map(lambda t: quote(client, t), missing)):
        out[token] = result
    return out


def quote(client, token_id):
    global _WARM_TOKEN
    result = _quote_from_book(client.get_order_book(token_id=token_id), token_id)
    _WARM_TOKEN = token_id
    return result


# Threads of the copy BUY hot path (copytrade.executor's pool). Idle pooled connections are
# dropped after ~30 s and a cold one costs ~100 ms more (new TLS), so keep_warm touches them.
HOT_THREAD_PREFIX = 'copy-hot'
_WARM_TOKEN = None  # last token with a usable book: target of the keep-warm book read


def keep_warm(client):
    """One cheap read on each connection a copy BUY uses: the CLOB book endpoint and, for an
    authenticated client, the order endpoint's host (closed-only flag). Errors are ignored."""
    done = []
    token = _WARM_TOKEN
    for name, call in (('book', token and (lambda: client.get_order_book(token_id=token))),
                       ('auth', getattr(client, 'get_closed_only_mode', None))):
        if call is None:
            continue
        try:
            call()
            done.append(name)
        except Exception:
            pass
    return done


def _quote_from_book(book, token_id):
    if book.asset_id != token_id:
        raise ValueError('Book token mismatch')
    timestamp = getattr(book, 'timestamp', None)
    if timestamp is not None and (timestamp.tzinfo is None or timestamp.utcoffset() is None or not -5 <= (datetime.now(timezone.utc)-timestamp).total_seconds() <= 60):
        raise ValueError('Invalid or stale book timestamp')
    if not all(x.is_finite() and x > 0 for x in (book.tick_size, book.min_order_size)):
        raise ValueError('Invalid book constraints')
    for level in (*book.bids, *book.asks):
        if not level.price.is_finite() or not level.size.is_finite() or not 0 < level.price < 1 or level.size < 0:
            raise ValueError('Invalid book level')
    bid = max((level.price for level in book.bids if level.size > 0), default=D('0'))
    ask = min((level.price for level in book.asks if level.size > 0), default=D('1'))
    return dict(bid=bid, ask=ask, tick=book.tick_size, min_size=book.min_order_size)


# Per-thread timing of the last submit() (perf_counter seconds): sign = order built and signed,
# sent = POST started, answered = response parsed. Read by the copy lane's latency log.
LAST_SEND = threading.local()


def warm_order_metadata(client, token_id):
    """Fill the SDK's per-token order metadata cache (tick size, neg-risk, exchange) ahead of
    create_*_order, which otherwise makes up to two CLOB reads for a token it has not seen.

    True when warmed; False for clients without that cache (paper ShadowClient, test fakes)."""
    ctx = getattr(client, '_ctx', None)
    cache = getattr(ctx, 'order_metadata', None)
    if cache is None or not hasattr(cache, 'resolve_market'):
        return False
    cache.resolve_market(ctx, token_id=str(token_id))
    return True


class PreflightError(ValueError):
    """Raised before anything is sent to the venue: the attempt is a clean rejection, not uncertain."""


def submit(client, book=None, **arguments):
    """FAK BUY/SELL, or a GTD limit BUY (copy mirror: price/size/expiration) that may rest.

    book: a quote() taken for this same decision, reused instead of fetching the book again.
    """
    side = arguments['side']
    limit = arguments.get('order_type') == 'GTD'
    if book is None:
        try:
            book = quote(client, arguments['token_id'])
        except Exception as error:
            raise PreflightError(f'No usable book: {error}') from error
    if side not in ('BUY', 'SELL') or arguments.get('order_type') not in ('FAK', 'GTD') or (limit and side != 'BUY'):
        raise PreflightError('Only BUY/SELL FAK orders and GTD limit BUYs supported')
    if limit:
        bound, quantity = D(arguments['price']), D(arguments['size'])
    else:
        bound = D(arguments['max_price'] if side == 'BUY' else arguments['min_price'])
        quantity = D(arguments['amount'] if side == 'BUY' else arguments['shares'])
    if not all(x.is_finite() for x in (bound, quantity, book['tick'], book['min_size'])):
        raise PreflightError('Nonfinite order constraint')
    if not 0 < bound < 1 or book['tick'] <= 0 or bound % book['tick'] or quantity <= 0:
        raise PreflightError('Invalid order constraint')
    shares = (quantity / bound if side == 'BUY' and not limit else quantity).quantize(D('.01'), rounding=ROUND_DOWN)
    min_size = book['min_size'] if side == 'BUY' else min(book['min_size'], D('.01'))
    # A limit BUY may rest below the ask until it expires; a FAK must be fillable now.
    if shares < min_size or (side == 'BUY' and not limit and book['ask'] > bound) or (side == 'SELL' and book['bid'] < bound):
        raise PreflightError('Order below minimum or outside available book')
    if side == 'SELL':
        arguments['shares'] = str(shares)
    from polymarket.errors import UserInputError, InsufficientLiquidityError, SigningError, CancelledSigningError, RateLimitError, RequestRejectedError
    rejected = dict(ok=False, order_id=None, trade_ids=[])
    import time as _time
    LAST_SEND.started, LAST_SEND.signed, LAST_SEND.sent, LAST_SEND.answered = _time.perf_counter(), None, None, None
    try:
        if limit:
            signed = client.create_limit_order(token_id=arguments['token_id'], side='BUY', price=arguments['price'],
                                               size=str(shares), expiration=int(arguments['expiration']))
        else:
            signed = client.create_market_order(**arguments)
    except (UserInputError, InsufficientLiquidityError, SigningError, CancelledSigningError, RateLimitError):
        return rejected
    LAST_SEND.signed = LAST_SEND.sent = _time.perf_counter()
    try:
        response = client.post_order(signed)
        LAST_SEND.answered = _time.perf_counter()
    except RateLimitError:
        return rejected
    except RequestRejectedError as error:
        if 400 <= error.status < 500:
            return rejected
        raise
    return dict(ok=response.ok, order_id=getattr(response, 'order_id', None), trade_ids=list(getattr(response, 'trade_ids', ())))


def cancel(client, order_id):
    """Cancel a resting order. True once the venue answered for it (cancelled, or already
    matched/expired); confirm() then reads the final order state. False on transport errors."""
    try:
        response = client.cancel_order(order_id=order_id)
    except Exception:
        return False
    return order_id in set(getattr(response, 'canceled', ()) or ()) or order_id in (getattr(response, 'not_canceled', None) or {})


def attempt_result(client, order_id, trade_ids):
    try:
        order = client.get_order(order_id=order_id)
    except Exception:
        order = None
    if order is not None:
        if order.id != order_id:
            raise ValueError('Order identity mismatch')
        ids = set(trade_ids) | set(order.associate_trades)
    else:
        ids = set(trade_ids)
        if not ids and hasattr(client, 'list_account_trades'):
            try:
                ids = _order_trade_ids(client.list_account_trades().iter_items(), order_id)
            except Exception:
                pass
    records, found = [], set()
    for trade_id in sorted(ids):
        for trade in client.list_account_trades(id=trade_id).iter_items():
            if trade.id != trade_id or trade.id in found:
                continue
            if trade.matched_at.tzinfo is None or trade.matched_at.utcoffset() is None:
                raise ValueError('Missing execution timezone')
            legs = [leg for leg in trade.maker_orders if leg.order_id == order_id]
            if trade.taker_order_id == order_id:
                if trade.maker_orders:
                    # Each maker leg is the other side of our token, or the same side of the complementary
                    # token (a mint for a BUY, a merge for a SELL: our price is 1 - its price).
                    if any((leg.asset_id == trade.asset_id) == (leg.side == trade.side) for leg in trade.maker_orders) or sum((leg.matched_amount for leg in trade.maker_orders), D('0')) != trade.size:
                        raise ValueError('Ambiguous complementary token execution')
                    if len({leg.order_id for leg in trade.maker_orders}) != len(trade.maker_orders):
                        raise ValueError('Duplicate execution leg')
                    found.add(trade.id)
                    for leg in trade.maker_orders:
                        leg_price = leg.price if leg.asset_id == trade.asset_id else (D('1') - leg.price)
                        records.append(dict(trade_id=f'{trade.id}:{leg.order_id}',order_id=order_id,token_id=trade.asset_id,side=trade.side,status=trade.status,shares=leg.matched_amount,execution_price=leg_price,executed_at=trade.matched_at))
                    continue
                token, side, price, shares = trade.asset_id, trade.side, trade.price, trade.size
            elif legs:
                if len({(leg.asset_id, leg.side, leg.price) for leg in legs}) != 1:
                    raise ValueError('Ambiguous maker execution')
                token, side, price = legs[0].asset_id, legs[0].side, legs[0].price
                shares = sum((leg.matched_amount for leg in legs), D('0'))
            else:
                raise ValueError('Trade does not belong to order')
            found.add(trade.id)
            records.append(dict(trade_id=trade.id,order_id=order_id,token_id=token,side=side,status=trade.status,shares=shares,execution_price=price,executed_at=trade.matched_at))
    matched = sum((record['shares'] for record in records), D('0'))
    if order is not None:
        stopped = order.status.upper() in ('CANCELED', 'CANCELLED', 'EXPIRED') or (order.status.upper() == 'MATCHED' and order.order_type == 'FAK' and bool(ids)) or (order.original_size > 0 and order.size_matched == order.original_size)
        terminal = stopped and found == ids and matched == order.size_matched and all(record['status'] in ('CONFIRMED','FAILED') for record in records)
    else:
        is_open = False
        if hasattr(client, 'list_open_orders'):
            try:
                is_open = any(getattr(o, 'id', None) == order_id for o in client.list_open_orders().iter_items())
            except Exception:
                pass
        if not is_open and not ids and not records:
            # Neither the order nor a trade is listed. A filled order looks like this for a while
            # (get_order answers null once matched; trades are listed after settlement), so
            # confirm() re-checks (order_trades_since, position_size) before calling it unfilled.
            terminal = True
        else:
            terminal = bool(records) and found == ids and all(record['status'] in ('CONFIRMED','FAILED') for record in records)
    return dict(terminal=terminal, trades=records)


FILL_GRACE_SECONDS = 60  # an unseen order is only called unfilled this long after it was sent
# A FAK SELL never rests: it fills at once or is killed. Unseen after this long (and no trade or position
# change either) it is unfilled, so the copy lane re-sends the exit at a fresh bid instead of waiting a minute.
FAK_SELL_GRACE_SECONDS = 3


def _order_trade_ids(trades, order_id):
    """Ids of the trades where order_id was the taker or one of the makers."""
    return {t.id for t in trades if getattr(t, 'taker_order_id', None) == order_id
            or any(getattr(leg, 'order_id', None) == order_id for leg in getattr(t, 'maker_orders', ()))}


def order_visible(client, order_id):
    """True when the venue still answers for order_id (its final state is then authoritative)."""
    try:
        return client.get_order(order_id=order_id) is not None
    except Exception:
        return False


def order_trades_since(client, order_id, token_id, since=None):
    """Trade ids of order_id among the account's trades on token_id since `since` (one filtered
    read; the re-check for an order the venue no longer lists). Empty on errors."""
    if not hasattr(client, 'list_account_trades'):
        return set()
    query = dict(asset_id=token_id)
    if since is not None:
        query['after'] = str(int(since.timestamp()) - 5)
    try:
        page = client.list_account_trades(**query)
        return _order_trade_ids(page.iter_items() if hasattr(page, 'iter_items') else page, order_id)
    except Exception:
        return set()


def position_size(client, token_id):
    """Open venue position size for token_id (0 when not held), None when it cannot be read."""
    try:
        page = client.list_positions()
        items = page.iter_items() if hasattr(page, 'iter_items') else page
        return sum((D(str(getattr(p, 'current_size', 0) or 0)) for p in items if str(getattr(p, 'token_id', '')) == str(token_id)), D('0'))
    except Exception:
        return None
