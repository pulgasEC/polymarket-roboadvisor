"""Multi-stream dynamic market discovery with rotation, tight-spread filtering, and near-term priority."""
from datetime import datetime, timezone, timedelta
from decimal import Decimal as D
from itertools import islice, chain
from venue import quotes, parallel_map

_CYCLE_COUNTER = 0

TAG_ROTATION = [
    (2, 'politics'),
    (100265, 'geopolitics'),
    (74, 'science'),
    (154, 'middle-east'),
    (144, 'elections'),
    (101970, 'world'),
    (1, 'crypto'),
    (10, 'business'),
    (100344, 'macro'),
    (4, 'tech'),
    (100084, 'entertainment'),
    (3, 'sports'),
]


def _until_error(items, errors):
    """Items of a lazily paged listing until a request fails; the failure is kept in errors."""
    try:
        yield from items
    except Exception as error:
        errors.append(error)


def discover(client, limit=100, now=None, holding_tokens=(), max_spread=D('.12')):
    """Markets worth screening this cycle. A failed request (a dropped connection, a timeout) only
    costs the stream or market it hit; discovery raises only when it found nothing and something failed."""
    global _CYCLE_COUNTER
    observed = now or datetime.now(timezone.utc)
    if observed.tzinfo is None or observed.utcoffset() is None:
        raise ValueError('Missing observation timezone')
    result, seen, errors = [], set(), []
    held_set = set(holding_tokens)

    def _safe_stream(**kw):
        try:
            return _until_error(client.list_markets(**kw).iter_items(), errors)
        except Exception as error:
            errors.append(error)
            return iter(())

    # Each stream is created and paged inside its pool worker (its own HTTP client), all in parallel.
    held = (lambda: list(_safe_stream(clob_token_ids=list(holding_tokens), include_tag=True))) if holding_tokens else list

    cycle = _CYCLE_COUNTER
    _CYCLE_COUNTER += 1

    # Slice quotas: evenly distribute allocation across streams so all categories contribute
    near_quota = max(1, int(limit * 0.25))
    vol_quota = max(1, int(limit * 0.30))
    tag_quota = max(1, int(limit * 0.25))
    liq_quota = max(1, int(limit * 0.20))

    # 1. Prioritize Near-Term Resolving Markets (7 to 45 Days) sweeping up to 800 catalyst markets
    near_offset = (cycle * near_quota) % 800
    near_stream = lambda: list(islice(
        _safe_stream(
            closed=False,
            end_date_min=observed + timedelta(days=7),
            end_date_max=observed + timedelta(days=45),
            order='volume',
            ascending=False,
            include_tag=True,
        ),
        near_offset,
        near_offset + near_quota,
    ))

    # 2. High-Volume Stream with advancing offset sweeping up to 1,500+ top markets
    vol_offset = (cycle * vol_quota) % 1500
    vol_stream = lambda: list(islice(
        _safe_stream(closed=False, order='volume', ascending=False, include_tag=True),
        vol_offset,
        vol_offset + vol_quota,
    ))

    # 3. Multi-Category Tag Sampling (rotating through 12 major domains with advancing tag offsets)
    tag_id, _ = TAG_ROTATION[cycle % len(TAG_ROTATION)]
    tag_offset = (cycle * tag_quota) % 400
    tag_stream = lambda: list(islice(
        _safe_stream(closed=False, tag_id=tag_id, order='volume', ascending=False, include_tag=True),
        tag_offset,
        tag_offset + tag_quota,
    ))

    # 4. High-Liquidity Stream sweeping top 800 liquidity markets
    liq_offset = (cycle * liq_quota) % 800
    liq_stream = lambda: list(islice(
        _safe_stream(closed=False, order='liquidity', ascending=False, include_tag=True),
        liq_offset,
        liq_offset + liq_quota,
    ))

    # 5. Base fallback stream (always offset 0 to guarantee coverage and test determinism)
    fallback_stream = islice(_safe_stream(closed=False, include_tag=True), limit)

    # The fallback stays lazy and is only paged when the quota streams came up short of limit.
    held, *quota_lists = parallel_map(lambda read: read(), [held, near_stream, vol_stream, tag_stream, liq_stream])
    for listed in (held, *quota_lists):
        if isinstance(listed, Exception):  # _until_error already keeps request failures
            errors.append(listed)
    held = held if isinstance(held, list) else []
    quota_lists = [listed if isinstance(listed, list) else [] for listed in quota_lists]
    candidates = islice(chain(*quota_lists, fallback_stream), limit)

    # First pass: markets and outcomes that qualify before any book is read.
    pending = []
    for market in chain(held, candidates):
        raw_outcomes = (market.outcomes.yes, market.outcomes.no) if hasattr(market.outcomes, 'yes') and hasattr(market.outcomes, 'no') else list(market.outcomes)
        identity = tuple(getattr(o, 'token_id', str(i)) for i, o in enumerate(raw_outcomes))
        if identity in seen:
            continue
        seen.add(identity)
        state = market.state
        if not state.active or state.closed or not state.accepting_orders or not market.question or state.end_date is None:
            continue
        if state.end_date.tzinfo is None or state.end_date.utcoffset() is None:
            continue
        category = (market.category or '').strip().lower()
        if not category:
            labels = [str(value).lower() for tag in getattr(market, 'tags', ()) for value in (getattr(tag, 'slug', None), getattr(tag, 'label', None)) if value]
            category = labels[0] if labels else 'general'
        is_held_market = any(getattr(o, 'token_id', None) in held_set for o in raw_outcomes)
        priced = []
        for outcome in raw_outcomes:
            tok_id = getattr(outcome, 'token_id', None)
            if not tok_id or getattr(outcome, 'price', None) is None:
                break
            price = D(str(outcome.price))
            if not price.is_finite() or not 0 < price < 1:
                break
            priced.append((outcome, tok_id, price))
        if len(priced) < 2:
            continue
        pending.append((market, category, is_held_market, priced))

    # One batch of books for every outcome still in play (instead of one request per outcome).
    books = quotes(client, [tok_id for *_, priced in pending for _, tok_id, _ in priced])
    for market, category, is_held_market, priced in pending:
        outcomes = []
        for outcome, tok_id, price in priced:
            q = books.get(str(tok_id))
            if not isinstance(q, dict):  # ValueError: no usable book; anything else: the request failed
                if q is not None and not isinstance(q, ValueError):
                    errors.append(q)
                break
            # Tight-Spread Filter: Skip un-tradable wide spreads (> max_spread) on active candidate markets
            if not is_held_market and max_spread is not None and 0 < q['bid'] < 1 and 0 < q['ask'] < 1:
                spread = q['ask'] - q['bid']
                if spread > max_spread:
                    break
            outcomes.append(dict(token_id=tok_id, option=getattr(outcome, 'label', 'Option'), price=price, **q))
        volume = getattr(market.metrics, 'volume', None)
        if len(outcomes) >= 2 and volume is not None and D(str(volume)).is_finite() and D(str(volume)) >= 0:
            result.append(dict(question=market.question, category=category, volume=D(str(volume)), end_time=market.state.end_date, updated_at=observed, outcomes=outcomes))
    if not result and errors:
        raise errors[0]
    return result
