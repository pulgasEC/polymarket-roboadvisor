"""Execution engine for copy-trading signals: slippage check, sizing, order execution, and exits."""
import json
import logging
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import List, Optional, Tuple

import queries
import store
from copytrade.models import Signal, trade_identity
from copytrade.sizing import calculate_copy_order_size, calculate_prop_copy_order_size
from copytrade.slippage import evaluate_slippage_gate
from engine import Trade, submit, confirm, submit_exit, stop_price_below_bid

logger = logging.getLogger(__name__)
D = Decimal
UTC = timezone.utc


def get_available_copy_bankroll(connection, allocation_pct: Decimal = Decimal("0.50")) -> Decimal:
    """Cash copy trading may still deploy: allocation_pct of capital (cash + open position
    cost + resting copy BUY notional) minus what open copy positions and resting copy
    limits already commit (the router keeps the rest)."""
    total_cash = queries.collateral_cash(connection)
    if total_cash is None:
        total_cash = D("1000.00")
    return queries.sleeve_headroom(connection, total_cash, allocation_pct, copy_sleeve=True).quantize(D("0.01"), rounding=ROUND_DOWN)


def calculate_copy_exits(
    entry_price: Decimal,
    tick: Decimal,
    tp_ratio: Decimal = Decimal("0.25"),
    sl_ratio: Decimal = Decimal("0.15"),
    bid: Decimal | None = None,
    ask: Decimal | None = None,
) -> tuple[Decimal, Decimal]:
    """Calculate autonomous take-profit and stop-loss bounds for copy-trade entry."""
    floor = lambda p: (p / tick).to_integral_value(rounding=ROUND_DOWN) * tick

    raw_tp = min(D("0.99"), entry_price * (D("1") + tp_ratio))
    raw_sl = max(D("0.01"), entry_price * (D("1") - sl_ratio))

    tp_price = floor(raw_tp)
    sl_price = floor(raw_sl)

    # Ensure valid hierarchy: 0 < sl < entry < tp < 1
    if tp_price <= entry_price:
        tp_price = min(D("0.99"), entry_price + tick)
    if sl_price >= entry_price:
        sl_price = max(D("0.01"), entry_price - tick)

    # Shared bid clearance: only moves a tight SL down; wide copy stops stay put.
    if bid is not None and ask is not None:
        sl_price = stop_price_below_bid(bid, ask, tick, sl_price)

    return sl_price, tp_price


def _as_aware(value, fallback=None):
    if value is None:
        return fallback
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    return fallback


def event_has_started(market, now: datetime) -> bool:
    """True when a market's game/event is already live, started, or closed."""
    if market is None:
        return False
    observed = _as_aware(now, datetime.now(timezone.utc))
    state = getattr(market, "state", None)
    if getattr(state, "closed", False) or getattr(market, "closed", False):
        return True
    if getattr(market, "live", None) or getattr(state, "live", None):
        return True
    events = getattr(market, "events", None) or ()
    for event in events:
        ev_state = getattr(event, "state", None)
        if getattr(event, "live", None) or getattr(ev_state, "live", None) or getattr(ev_state, "ended", None):
            return True
        ev_sched = getattr(event, "schedule", None)
        for attr in ("event_start_time", "game_start_time", "start_time", "start_date"):
            for src in (event, ev_state, ev_sched):
                start = _as_aware(getattr(src, attr, None) if src is not None else None)
                if start is not None and start <= observed:
                    return True
    sports = getattr(market, "sports", None)
    starts = []
    if sports is not None:
        start = _as_aware(getattr(sports, "game_start_time", None) or getattr(sports, "event_start_time", None))
        if start is not None:
            starts.append(start)
        is_game = any(getattr(sports, attr, None) for attr in ("game_start_time", "game_id", "sports_market_type"))
        if is_game:
            starts.extend(filter(None, (_as_aware(getattr(state, "start_date", None)),)))
    if not starts:
        return False
    return min(starts) <= observed


def _market_for_token(client, token_id: str, closed: Optional[bool] = None):
    """Reuse the public list_markets lookup already used by discovery (closed=True: closed markets,
    which the default listing leaves out)."""
    if client is None or not hasattr(client, "list_markets"):
        return None
    try:
        extra = {} if closed is None else {"closed": closed}
        page = client.list_markets(clob_token_ids=[token_id], include_tag=True, **extra)
        items = page.iter_items() if hasattr(page, "iter_items") else page
        for market in items:
            return market
    except Exception:
        return None
    return None


def _outcome_price(market, token_id: str) -> Optional[Decimal]:
    outcomes = getattr(market, "outcomes", None)
    for side in ("yes", "no"):
        outcome = getattr(outcomes, side, None)
        if outcome is not None and str(getattr(outcome, "token_id", "")) == str(token_id):
            price = getattr(outcome, "price", None)
            return None if price is None else D(str(price))
    return None


def token_market_price(client, token_id: str) -> tuple:
    """(price, resolved) for a token without a usable book: the payout (1/0) once its market is
    closed and resolved, else the market's outcome price; (None, False) when unknown."""
    market = _market_for_token(client, token_id, closed=True)
    price = _outcome_price(market, token_id) if market is not None else None
    if price is not None and (price <= D("0.005") or price >= D("0.995")):
        return (D("1") if price >= D("0.995") else D("0")), True
    if market is None:
        market = _market_for_token(client, token_id)
        price = _outcome_price(market, token_id) if market is not None else None
    return price, False


# Last printed reason per token a copy exit is waiting on, so each reason is printed once.
_EXIT_NOTES: dict = {}


def exit_notes() -> dict:
    """token -> reason its copy exit is currently waiting (for the reconcile summary)."""
    return dict(_EXIT_NOTES)


def _exit_note(token_id: str, name: str, why: str) -> None:
    if _EXIT_NOTES.get(token_id) != why:
        _EXIT_NOTES[token_id] = why
        print(f"[CopyTrade] Exit of {token_id} ({name}) waiting: {why}", flush=True)


# Backoff between live redemption attempts that failed (seconds; the last value repeats).
REDEEM_BACKOFF_S = (60, 300, 900, 3600)


def _venue_size(client, token_id: str, condition_id: Optional[str]) -> Optional[Decimal]:
    """Shares of token_id the venue wallet still holds (0 once redeemed); None when unknown."""
    if not hasattr(client, "list_positions"):
        return None
    try:
        page = client.list_positions(condition_id=condition_id) if condition_id else client.list_positions()
        for position in (page.iter_items() if hasattr(page, "iter_items") else page):
            if str(getattr(position, "token_id", "") or getattr(position, "asset_id", "")) == str(token_id):
                return D(str(getattr(position, "current_size", None) or getattr(position, "size", None) or 0))
        return D("0")
    except Exception:
        return None


def _redeem_live(connection, client, token_id: str, shares: Decimal, payout: Decimal, now: datetime,
                 name: str) -> tuple:
    """Live redemption of a resolved holding through the SDK (gasless for deposit wallets).

    Returns (done, note). State lives in runtime_state redeem_pending:<token> so it is idempotent:
    a recorded tx hash is never redeemed again, the venue balance is checked before every attempt
    (0 = already redeemed, nothing is sent), losers (payout 0) are only closed in SQLite, and
    failures back off per REDEEM_BACKOFF_S. done=True means the lots can be closed at the payout.
    """
    key = f"redeem_pending:{token_id}"
    raw = store.get_state(connection, key)
    while isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    state = raw if isinstance(raw, dict) else {}
    if state.get("tx") or payout <= 0:
        return True, None
    retry_at = state.get("retry_at")
    if retry_at and datetime.fromisoformat(retry_at) > now:
        return False, f"market resolved, redemption retry after {state.get('error', 'error')[:60]}"
    meta = copy_position(connection, token_id) or {}
    cid = meta.get("condition_id")
    if not cid:
        market = _market_for_token(client, token_id, closed=True)
        cid = str(getattr(market, "condition_id", "") or "") or None
    if not cid:
        return False, "market resolved, redemption waiting: condition id unknown"
    held = _venue_size(client, token_id, cid)
    if held is not None and held < D("0.000001"):
        print(f"[CopyTrade] RESOLVED {token_id[:10]}… ({name}): venue balance already 0 (redeemed earlier), "
              f"closing at {payout}", flush=True)
        return True, None
    state.update({"payout": str(payout), "shares": str(shares), "condition_id": cid,
                  "attempts": int(state.get("attempts", 0)) + 1, "submitted_at": now.isoformat()})
    state.pop("retry_at", None)
    store.set_state(connection, key, json.dumps(state))
    try:
        outcome = client.redeem_positions(condition_id=cid, metadata=f"Redeem {token_id[:10]}")
        outcome = outcome.wait() if hasattr(outcome, "wait") else outcome
        tx = str(getattr(outcome, "transaction_hash", None) or "") or "unknown"
    except Exception as e:
        wait_s = REDEEM_BACKOFF_S[min(state["attempts"], len(REDEEM_BACKOFF_S)) - 1]
        state.update({"error": str(e)[:200], "retry_at": (now + timedelta(seconds=wait_s)).isoformat()})
        store.set_state(connection, key, json.dumps(state))
        print(f"[CopyTrade] Redeem of {token_id[:10]}… ({name}) failed (attempt {state['attempts']}, retry in "
              f"{wait_s}s): {str(e)[:120]}", flush=True)
        return False, "market resolved, redemption failed (will retry)"
    state.update({"tx": tx, "redeemed_at": now.isoformat()})
    state.pop("error", None)
    store.set_state(connection, key, json.dumps(state))
    print(f"[CopyTrade] Redeemed {token_id[:10]}… ({name}): {shares} x {payout} = {shares * payout} USDC, "
          f"tx {tx[:10]}…", flush=True)
    return True, None


def settle_resolved(connection, client, token_id: str, shares: Decimal, now: datetime, name: str = "whale") -> tuple:
    """Settle a held token whose market has resolved, instead of trying to sell it.

    Returns (trade, note). Paper client (has settle_position): the payout (1 or 0 per share) is
    credited. Live client: winners are redeemed on the venue (_redeem_live; idempotent, retried
    with backoff), losers need no transaction. Either way, once settled the lots are closed with
    sell_fills at the payout, copy metadata is cleared and a 'recorded' SELL trade is returned.
    (None, None) when the market is not resolved; (None, note) while a redemption is pending.
    """
    payout, resolved = token_market_price(client, token_id)
    if not resolved:
        return None, None
    row = connection.execute("SELECT question, option FROM candidates WHERE token_id=?", (token_id,)).fetchone()
    question = (row[0] if row else None) or token_id
    paper = hasattr(client, "settle_position")
    if not paper:
        done, note = _redeem_live(connection, client, token_id, shares, payout, now, name)
        if not done:
            return None, note
    entry = queries.average_purchase_price(connection, token_id, remaining=True)
    with connection:
        closed = store.record_exit_fills(connection, token_id, shares, payout, now.isoformat(), "settle")
        connection.execute("DELETE FROM runtime_state WHERE key = ?", (f"copytrade:position:{token_id}",))
        if not paper:
            connection.execute("DELETE FROM runtime_state WHERE key = ?", (f"redeem_pending:{token_id}",))
    if paper:
        client.settle_position(token_id, closed, payout)
    print(f"[CopyTrade] Settled resolved {token_id} ({name}): {closed} shares at {payout}", flush=True)
    _EXIT_NOTES.pop(token_id, None)
    return Trade(token_id=token_id, question=question, option=(row[1] if row else "") or "YES",
                 reason=f"[CopyTrade:{name}] Market resolved: settled at {payout}", direction="SELL",
                 shares=shares, entry_price=entry, price_bound=payout, bid=payout, phase="recorded"), None


# Proportional exit: the bot sells the fraction of its holding that the whale sold of its own position.
EXIT_FULL_FRACTION = D("0.95")   # a fraction at or above this (or an unknown one) closes the whole holding
EXIT_POSITION_READS = 3          # reads of the whale's position when the Data API has not yet shown the sell
EXIT_POSITION_RETRY_S = 0.5
SHARE_STEP = D("0.01")           # venue order sizes have 2 decimals
VENUE_MIN_NOTIONAL = D("1")      # a marketable order must be worth at least $1


def _min_sellable(bid: Decimal, min_size: Decimal) -> Decimal:
    """Smallest partial SELL the venue takes: the market's minimum size, or $1 of shares at the bid."""
    by_value = (VENUE_MIN_NOTIONAL / bid).quantize(SHARE_STEP, rounding=ROUND_UP) if bid and bid > 0 else D("0")
    return max(D(str(min_size or 0)), by_value, SHARE_STEP)


def _whale_exit_fraction(connection, client, signal: Signal, position_fn=None, sleep=time.sleep) -> Optional[Decimal]:
    """Share of its position the whale sold in this trade = sold / (position now + sold); None when
    it cannot be told (reconcile signal, no size, no condition id, Data API error, or the API still
    shows the position from before the sell after EXIT_POSITION_READS reads)."""
    sold = signal.shares
    if signal.source == "reconcile" or sold is None or sold <= 0:
        return None
    cid = (copy_position(connection, signal.token_id) or {}).get("condition_id")
    if not cid:
        market = _market_for_token(client, signal.token_id)
        cid = str(getattr(market, "condition_id", "") or "") or None
    if position_fn is None:
        from copytrade.tracker import whale_token_position as position_fn
    traded = signal.timestamp.timestamp() if signal.timestamp else None
    for read in range(EXIT_POSITION_READS):
        position = position_fn(signal.whale_address, signal.token_id, cid)
        if position is None:
            return None
        seen = position.get("last_event_at")
        if position["size"] > 0 and seen is not None and traded is not None and seen + 2 < traded:
            if read + 1 < EXIT_POSITION_READS:  # position older than the sell: the API has not caught up
                sleep(EXIT_POSITION_RETRY_S)
                continue
            return None
        return min(D("1"), sold / (position["size"] + sold))
    return None


def _exit_shares(held: Decimal, fraction: Optional[Decimal], floor: Decimal) -> Decimal:
    """Shares to sell of `held` when the whale sold `fraction` of its position (rounded down to the
    size step). Everything when the fraction is unknown or >= EXIT_FULL_FRACTION.

    Below the venue minimum (`floor`) the minimum is sold instead, if what stays behind is itself
    still sellable (>= floor); otherwise everything is sold, so no unsellable dust is left."""
    if fraction is None or fraction >= EXIT_FULL_FRACTION:
        return held
    sell = max((held * fraction).quantize(SHARE_STEP, rounding=ROUND_DOWN), floor)
    if sell >= held * EXIT_FULL_FRACTION or held - sell < floor:
        return held
    return sell


def _confirm_open_sells(connection, client, token_id: str) -> None:
    """Settle this token's open SELL attempts now (the router would at its next pass): a FAK sell the
    venue lists late stays 'pending' and would block the next exit for up to a minute."""
    for state in store.load_attempts(connection):
        if state.get("token_id") == token_id and state.get("direction") == "SELL" and state.get("phase") in ("pending", "uncertain"):
            try:
                confirm(Trade(**state), client, connection)
            except Exception as e:
                logger.debug(f"[CopyTrade] Could not confirm open SELL for {token_id[:12]}…: {e}")


def handle_whale_exit(
    connection,
    client,
    signal: Signal,
    now: datetime,
    position_fn=None,
    sleep=time.sleep,
) -> Optional[Trade]:
    """Follow a whale SELL at once, selling the same fraction of our holding that the whale sold of
    its position (whale shares sold / its position just before). The whole holding goes when that
    fraction is unknown or >= EXIT_FULL_FRACTION, for reconcile/settle exits and while the token is
    force-closed. Only a full exit sets force_close:<token>: that flag makes every router pass sell
    the entire holding, which a partial exit must not trigger. Each whale trade is followed once."""
    _confirm_open_sells(connection, client, signal.token_id)
    held = queries.holdings(connection, signal.token_id)
    if not held:
        return None

    shares = held[0]["shares"]
    if shares < D("0.01"):
        return None

    # A SELL needs a live book with a bid. Without one the market has either resolved (settle
    # at the payout instead of selling) or has no buyer right now: never submit then, since a
    # failed pre-flight leaves an 'uncertain' attempt that blocks every later exit; retry later.
    try:
        from venue import quote
        quote_info = quote(client, signal.token_id)
        why = None if quote_info["bid"] > 0 else "no bid"
    except Exception as e:
        why = f"no order book ({str(e)[:60]})"
    if why:
        settled, note = settle_resolved(connection, client, signal.token_id, shares, now, signal.whale_name)
        if settled is None:
            _exit_note(signal.token_id, signal.whale_name, note or why)
        return settled
    bid = quote_info["bid"]
    _EXIT_NOTES.pop(signal.token_id, None)

    ask = quote_info.get("ask", D("0.50"))
    tick = quote_info.get("tick", D("0.01"))
    min_size = quote_info.get("min_size", D("0.01"))

    held_total = shares
    fraction = None
    floor_shares = _min_sellable(bid, min_size)
    # A partial exit needs room for the minimum order and for what stays behind; a token already
    # force-closed (operator or an earlier full exit) is sold whole.
    if held_total >= 2 * floor_shares and not store.is_force_closed(connection, signal.token_id):
        fraction = _whale_exit_fraction(connection, client, signal, position_fn, sleep)
        shares = _exit_shares(held_total, fraction, floor_shares)
    partial = shares < held_total

    reconcile = signal.source == "reconcile"
    if not reconcile:
        if _already_copied_trade(connection, signal):
            logger.info(f"[CopyTrade] Already followed trade {trade_identity(signal)}; skipping.")
            return None
        _claim_copied_trade(connection, signal, now)

    if partial:
        logger.info(
            f"[CopyTrade] Whale {signal.whale_name} sold {fraction:.1%} of its {signal.token_id} position. "
            f"Selling {shares} of {held_total} shares."
        )
    else:
        logger.info(
            f"[CopyTrade] Whale {signal.whale_name} exited {signal.token_id}. Triggering immediate follower exit."
        )
        store.set_state(connection, f"force_close:{signal.token_id}", "true")

    floor = lambda p: (p / tick).to_integral_value(rounding=ROUND_DOWN) * tick if tick else p
    entry_p = queries.average_purchase_price(connection, signal.token_id, remaining=True)
    p_bound = floor(bid) if bid > 0 else (entry_p or D("0.50"))
    if not (0 < p_bound < 1):
        p_bound = D("0.01")

    exit_trade = Trade(
        token_id=signal.token_id,
        question=signal.market_title or signal.token_id,
        option=signal.outcome or "YES",
        reason=(f"[CopyTrade:{signal.whale_name}] Whale sold {fraction:.0%} of its position, following with "
                f"{shares} of {held_total} shares" if partial
                else f"[CopyTrade:{signal.whale_name}] Whale exited position, following immediately"),
        direction="SELL",
        shares=shares,
        entry_price=entry_p,
        price_bound=p_bound,
        sl_price=D("0.01"),
        tp_price=D("0.99"),
        ask=ask,
        bid=bid,
        tick=tick,
        min_size=min_size,
        phase="new",
    )

    result = submit_exit(
        exit_trade,
        client,
        connection,
        now,
        force_close=not partial,
        question=signal.market_title or signal.token_id,
    )
    if not reconcile and result is not None and result.phase in ("blocked", "invalid", "rejected", "empty", "expired", "failed"):
        _unclaim_copied_trade(connection, signal)  # nothing was sold: a re-delivered signal may try again
    if result is not None and result.phase in ("pending", "uncertain"):
        _arm_exit_retry(connection, result, now)  # not seen filled yet: the lane re-sends it if it was not
    if result is not None and result.phase not in ("confirmed", "recorded"):
        _exit_note(signal.token_id, signal.whale_name, f"sell {result.phase} at bid {bid}")
    return result


# Fast retry of an unfilled whale-follow exit. A FAK SELL that the venue shows no fill for within
# venue.FAK_SELL_GRACE_SECONDS (no trade, no position change) was killed unmatched, usually because the
# book moved below our bid: the lane re-sends it at a fresh bid instead of waiting for the router pass.
EXIT_RETRY_KEY = "copytrade:exit_retry:"
EXIT_RETRY_MAX = 3          # re-sends per exit
EXIT_RETRY_WINDOW_S = 120   # after this the router's force_close path (or the next whale sell) takes over


def _arm_exit_retry(connection, trade: Trade, now: datetime, retries: int = 0, since: Optional[str] = None) -> None:
    store.set_state(connection, f"{EXIT_RETRY_KEY}{trade.token_id}",
                    {"attempt_id": trade.attempt_id, "since": since or now.isoformat(), "retries": retries})


def _clear_exit_retry(connection, token_id: str) -> None:
    with connection:
        connection.execute("DELETE FROM runtime_state WHERE key = ?", (f"{EXIT_RETRY_KEY}{token_id}",))


def retry_unfilled_exits(connection, client, now: datetime) -> List[Trade]:
    """Copy lane, every pass: re-send a followed whale exit whose FAK SELL ended unfilled ('empty').
    The old attempt's phase decides, never a guess: confirm() calls it 'empty' only when the venue shows
    no trade for the order and the position did not shrink, so a fill the venue lists late is booked
    ('recorded'/'confirmed') and never sold twice. Sizing and the minimum-size rules are those of the
    exit (_exit_shares); the whole holding goes when the exit was a full one (force_close)."""
    done: List[Trade] = []
    rows = connection.execute("SELECT key FROM runtime_state WHERE key >= ? AND key < ?",
                              (EXIT_RETRY_KEY, EXIT_RETRY_KEY[:-1] + ";")).fetchall()
    for (key,) in rows:
        token_id = key[len(EXIT_RETRY_KEY):]
        try:
            trade = _retry_exit(connection, client, token_id, now)
        except Exception as e:  # one bad token never stops the lane; the router path still covers it
            logger.debug(f"[CopyTrade] Exit retry for {token_id[:12]}… failed: {e}")
            continue
        if trade is not None:
            done.append(trade)
    return done


def _retry_exit(connection, client, token_id: str, now: datetime) -> Optional[Trade]:
    mark = store.get_state(connection, f"{EXIT_RETRY_KEY}{token_id}")
    state = store.get_state(connection, f"attempt:{mark.get('attempt_id')}") if isinstance(mark, dict) else None
    if not state:
        _clear_exit_retry(connection, token_id)
        return None
    previous = Trade(**state)
    if previous.phase in ("pending", "uncertain"):
        confirm(previous, client, connection)  # settles it once the short grace is over
    since = _as_aware(datetime.fromisoformat(mark["since"]), now)
    retries = int(mark.get("retries", 0))
    expired = (now - since).total_seconds() > EXIT_RETRY_WINDOW_S
    if previous.phase in ("pending", "uncertain"):  # still inside the grace: wait
        if expired:
            _clear_exit_retry(connection, token_id)
        return None
    if previous.phase != "empty" or retries >= EXIT_RETRY_MAX or expired:
        _clear_exit_retry(connection, token_id)  # filled/recorded, failed, or out of tries/time
        return None
    held = queries.holdings(connection, token_id)
    held_total = held[0]["shares"] if held else D("0")
    if held_total < D("0.01"):
        _clear_exit_retry(connection, token_id)
        return None
    from venue import quote
    try:
        book = quote(client, token_id)
    except Exception:
        return None  # no fresh book yet: try again next pass
    bid = book["bid"]
    if not bid or bid <= 0:
        return None
    tick, min_size = book.get("tick", D("0.01")), book.get("min_size", D("0.01"))
    forced = store.is_force_closed(connection, token_id)
    fraction = None if forced or previous.shares >= held_total else previous.shares / held_total
    shares = _exit_shares(held_total, fraction, _min_sellable(bid, min_size))
    bound = (bid / tick).to_integral_value(rounding=ROUND_DOWN) * tick if tick else bid
    if not 0 < bound < 1:
        bound = D("0.01")
    base_reason = previous.reason.split(" | retry")[0]
    retry = Trade(
        token_id=token_id, question=previous.question, option=previous.option, direction="SELL",
        reason=f"{base_reason} | retry {retries + 1}: unfilled at {previous.price_bound}, bid now {bid}",
        shares=shares, entry_price=queries.average_purchase_price(connection, token_id, remaining=True),
        price_bound=bound, sl_price=D("0.01"), tp_price=D("0.99"), ask=book.get("ask", D("0.50")), bid=bid,
        tick=tick, min_size=min_size, phase="new",
    )
    result = submit_exit(retry, client, connection, now, force_close=shares >= held_total, question=previous.question)
    print(f"[CopyTrade] Exit retry {retries + 1} {token_id[:12]}…: {shares} sh at bid {bid} -> {result.phase}", flush=True)
    if result.phase in ("pending", "uncertain"):
        _arm_exit_retry(connection, result, now, retries + 1, mark["since"])
    elif result.phase in ("blocked", "rejected"):
        _arm_exit_retry(connection, previous, now, retries + (result.phase == "rejected"), mark["since"])
    else:
        _clear_exit_retry(connection, token_id)  # confirmed/recorded, or nothing left to retry
    return result


def is_mirror(config: Optional[dict]) -> bool:
    return str((config or {}).get("mode", "guarded")).lower() == "mirror"


def copy_position(connection, token_id: str) -> Optional[dict]:
    """Metadata stored when a copy BUY filled (whale, entry, mode, cached condition_id)."""
    value = store.get_state(connection, f"copytrade:position:{token_id}")
    while isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, dict) else None


_COPY_NAME = re.compile(r"^\[CopyTrade:([^\]]+)\]")


def _label(address: str) -> str:
    return f"{address[:6]}…{address[-4:]}"


def resolve_wallets(whales) -> dict:
    """{wallet name or short 0xabcd…wxyz label: address (lower)} for the tracked wallets."""
    names = {}
    for w in whales:
        address = w.normalized_address()
        names[w.name or _label(address)] = address
        names[_label(address)] = address
    return names


def missing_markers(connection, names=None):
    """[(token, metadata)] for held tokens without a copytrade:position marker whose newest copy BUY
    names its wallet, and [(token, why)] for the ones left alone.

    A copy BUY that reached the venue is a copy position whatever bookkeeping booked its shares
    (an 'expired' GTD that filled, a venue-sync `onchain:` lot): the attempt's copy_meta names the
    wallet, else its "[CopyTrade:<name>]" reason, resolved through `names` (tracked wallets) or the
    addresses other attempts recorded for that name. Router holdings have no such attempt."""
    marked = queries.copy_position_tokens(connection)
    lots = {h['token_id']: h for h in queries.holdings(connection) if h['shares'] >= D("0.01")}
    if not set(lots) - marked:
        return [], []
    known = dict(names or {})
    newest = {}
    for (value,) in connection.execute("SELECT value FROM runtime_state WHERE key >= 'attempt:' AND key < 'attempt;'"):
        a = json.loads(value)
        a = json.loads(a) if isinstance(a, str) else a
        meta = a.get('copy_meta') or {}
        if meta.get('whale_name') and meta.get('whale_address'):
            known.setdefault(meta['whale_name'], meta['whale_address'])
        token, match = a.get('token_id'), _COPY_NAME.match(a.get('reason') or '')
        if token in lots and token not in marked and (meta or match) and a.get('direction') == 'BUY' and a.get('order_id'):
            sent = json.dumps(a.get('submitted_at') or a.get('expires_at') or '')
            if token not in newest or sent > newest[token][0]:
                newest[token] = (sent, meta.get('whale_name') or match.group(1), a)
    found, skipped = [], [(t, 'no copy BUY attempt') for t in lots if t not in marked and t not in newest]
    for token, (_, name, a) in sorted(newest.items()):
        meta = a.get('copy_meta') or {}
        address = meta.get('whale_address') or known.get(name)
        if not address:
            skipped.append((token, f'wallet {name!r} not in the tracked list'))
            continue
        first = connection.execute("SELECT min(executed_at) FROM buy_fills WHERE token_id=?", (token,)).fetchone()[0]
        bound = a.get('price_bound')
        found.append((token, {
            "whale_address": address, "whale_name": name,
            "entry_price": str(meta.get('entry_price') or (bound.get('__decimal__') if isinstance(bound, dict) else bound)),
            "sl_price": None, "tp_price": None, "mode": "mirror", "entered_at": first, "backfilled": True,
        }))
    return found, skipped


def heal_copy_markers(connection) -> list:
    """Mark every held copy position that lost (or never got) its marker, so no router SL/TP ever
    applies to it. Runs with each venue sync; costs one marker read when nothing is missing."""
    found, _ = missing_markers(connection)
    if found:
        with connection:
            for token, meta in found:
                store.set_copy_position(connection, token, meta, only_if_missing=True)
        for token, meta in found:
            print(f"[CopyTrade] Restored copy marker {token[:10]}… -> {meta['whale_name']}", flush=True)
    return [token for token, _ in found]


def _has_bid(client, token_id: str) -> bool:
    try:
        from venue import quote
        return quote(client, token_id)["bid"] > 0
    except Exception:
        return False


def reconcile_copy_positions(
    connection,
    client,
    whales,
    config: dict,
    now: datetime,
    holds_fn=None,
) -> List[Trade]:
    """Mirror mode: close copy positions whose whale no longer holds the token.

    One Data API call per open copy position (filtered by condition_id, cached in the
    position metadata after the first market lookup). Unknown answers (API error, no
    condition id) never close anything. With close_when_whale_untracked, positions from
    wallets that dropped out of the tracked set are closed too (only once a set is loaded).
    Metadata for tokens no longer held is cleaned up so mirror rules never leak to the router.
    """
    from copytrade.tracker import whale_holds_token

    holds_fn = holds_fn or whale_holds_token
    tracked = {w.normalized_address() for w in (whales or []) if getattr(w, "enabled", True)}
    close_untracked = bool(config.get("close_when_whale_untracked", True))
    held = {h["token_id"]: h for h in queries.holdings(connection)}
    for token in [t for t in _EXIT_NOTES if t not in held]:
        _EXIT_NOTES.pop(token, None)
    in_flight = {a.get("token_id") for a in store.load_attempts(connection)}
    for (key,) in connection.execute("SELECT key FROM runtime_state WHERE key LIKE 'copytrade:position:%'").fetchall():
        token = key[len("copytrade:position:"):]
        if token not in held and token not in in_flight:
            with connection:
                connection.execute("DELETE FROM runtime_state WHERE key = ?", (key,))
    exits: List[Trade] = []
    for token_id, holding in held.items():
        meta = copy_position(connection, token_id)
        if not meta or holding["shares"] < D("0.01"):
            continue
        name = str(meta.get("whale_name") or "whale")
        if name.lower().startswith("0x") and len(name) > 20:  # legacy unnamed profiles stored the full address
            name = f"{name[:6]}…{name[38:42]}"
        # A resolved market settles at its payout whether or not the whale ever redeems it.
        if not _has_bid(client, token_id):
            settled, _ = settle_resolved(connection, client, token_id, holding["shares"], now, name)
            if settled is not None:
                exits.append(settled)
                continue
        whale = str(meta.get("whale_address") or "").strip().lower()
        if close_untracked and tracked and whale not in tracked:
            why = "whale no longer tracked"
        else:
            cid = meta.get("condition_id")
            if not cid:
                market = _market_for_token(client, token_id)
                cid = str(getattr(market, "condition_id", "") or "") or None
                if cid:
                    meta["condition_id"] = cid
                    store.set_state(connection, f"copytrade:position:{token_id}", json.dumps(meta))
            if holds_fn(whale, token_id, cid) is not False:
                continue
            why = "whale no longer holds the token"
        row = connection.execute("SELECT question, option FROM candidates WHERE token_id=?", (token_id,)).fetchone()
        signal = Signal(
            whale_address=whale, whale_name=name, side="SELL",
            token_id=token_id, price=D("0.50"), shares=holding["shares"], tx_hash=f"reconcile:{now.isoformat()}",
            timestamp=now, market_title=(row["question"] if row else token_id), outcome=(row["option"] if row else ""),
            source="reconcile",
        )
        logger.info(f"[CopyTrade] Reconcile: closing {token_id} ({why})")
        trade = handle_whale_exit(connection, client, signal, now)
        if trade is not None:
            settled = "Market resolved" in (trade.reason or "")
            trade.reason = f"[CopyTrade:{signal.whale_name}] Mirror reconcile: {why}" + (
                f" ({trade.reason.split('] ', 1)[-1]})" if settled else "")
            exits.append(trade)
    return exits


# Per-trade two-sided guard. token -> {"cond", "group", "event_id"} (event only for negative-risk
# markets, whose outcomes are mutually exclusive); (wallet, group) -> {token: traded_at} for every
# tracked-wallet BUY seen by this process; skip counters for the lane status line.
_MARKET_GROUPS: dict = {}
_WALLET_BUYS: dict = {}
GUARD_SKIPS: Counter = Counter()
_WALLET_BUYS_KEEP = 3 * 86400


def _market_group(client, token_id: str) -> Optional[dict]:
    if token_id in _MARKET_GROUPS:
        return _MARKET_GROUPS[token_id]
    market = _market_for_token(client, token_id)
    if market is None:
        return None  # not cached: a transient lookup failure is retried next time
    cond = str(getattr(market, "condition_id", "") or "") or None
    neg = bool(getattr(getattr(market, "state", None), "neg_risk", False))
    event = next(iter(getattr(market, "events", None) or ()), None)
    event_id = getattr(event, "id", None) or (event.get("id") if isinstance(event, dict) else None)
    group = {"cond": cond, "event_id": str(event_id) if neg and event_id else None}
    group["group"] = f"e:{group['event_id']}" if group["event_id"] else (f"c:{cond}" if cond else None)
    _MARKET_GROUPS[token_id] = group
    return group


def market_exposure(client, token_id: str, holdings: List[dict]) -> Tuple[Optional[str], Decimal]:
    """(market group, our open cost basis in it): every held token of the same market as token_id
    (both outcomes of a condition; a neg-risk event is one market, as _market_group). A token whose
    market cannot be looked up counts only toward itself."""
    def key(tok):
        group = _market_group(client, tok)
        return (group or {}).get("group") or f"t:{tok}"
    mine = key(token_id)
    total = D("0")
    for h in holdings:
        if h["token_id"] == token_id or key(h["token_id"]) == mine:
            total += D(str(h["shares"])) * D(str(h["average_purchase_price"] or 0))
    return mine, total


def market_cap_room(equity: Decimal, exposure: Decimal, cap_frac) -> Optional[Decimal]:
    """USDC still allowed in one market under copy_trading.market_cap_frac (None = no cap); never negative.
    The cap only limits new buys: positions already above it are kept, not sold."""
    if cap_frac is None:
        return None
    room = D(str(cap_frac)) * equity - exposure
    return max(D("0"), room).quantize(D("0.01"), rounding=ROUND_DOWN)


def record_wallet_buys(client, signals: List[Signal]) -> None:
    """Remember which tokens each tracked wallet bought per market/event (all BUYs, copied or not)."""
    cutoff = time.time() - _WALLET_BUYS_KEEP
    for key in [k for k, v in _WALLET_BUYS.items() if max(v.values(), default=0) < cutoff]:
        _WALLET_BUYS.pop(key, None)
    for sig in signals:
        if sig.side != "BUY":
            continue
        group = _market_group(client, sig.token_id)
        if group and group["group"]:
            traded = sig.timestamp.timestamp() if sig.timestamp else time.time()
            bucket = _WALLET_BUYS.setdefault((str(sig.whale_address).lower(), group["group"]), {})
            bucket[sig.token_id] = max(bucket.get(sig.token_id, 0), traded)


# Copy BUY hot path: lookups run concurrently on this pool (never the router's book-read pool,
# so a copy never waits behind a discovery batch). Sized well above the few jobs in flight
# because a group-positions job waits on its own two position reads.
_HOT_POOL: Optional[ThreadPoolExecutor] = None
_HOT_POOL_LOCK = threading.Lock()

# One in-flight copy BUY at a time per token (stream + lane can otherwise both pass the
# pending check before either attempt is stored).
_TOKEN_LOCKS: dict = {}
_TOKEN_LOCKS_GUARD = threading.Lock()


def _token_lock(token_id: str) -> threading.Lock:
    with _TOKEN_LOCKS_GUARD:
        lock = _TOKEN_LOCKS.get(token_id)
        if lock is None:
            lock = threading.Lock()
            _TOKEN_LOCKS[token_id] = lock
        return lock


def _trade_claim_key(signal: Signal) -> str:
    return f"copytrade:trade:{trade_identity(signal)}"


def _already_copied_trade(connection, signal: Signal) -> bool:
    ident = trade_identity(signal)
    if store.get_state(connection, f"copytrade:trade:{ident}"):
        return True
    # Pre-fix rows used only copytrade:signal:<signal_id>.
    if store.get_state(connection, f"copytrade:signal:{signal.signal_id}"):
        return True
    return False


def _claim_copied_trade(connection, signal: Signal, now: datetime) -> None:
    store.set_state(connection, _trade_claim_key(signal), now.isoformat())


def _unclaim_copied_trade(connection, signal: Signal) -> None:
    with connection:
        connection.execute("DELETE FROM runtime_state WHERE key = ?", (_trade_claim_key(signal),))

# {(wallet lower, token_id): (epoch started, future of _group_positions)}: warmed by prefetch_buy
# while the stream aggregates the wallet's fills, consumed by two_sided_conflict.
_PREFETCH: dict = {}
PREFETCH_TTL_SECONDS = 10.0
# {token_id: (epoch requested, future of venue.quote)}: mirror mode only (the book's ask is no
# gate there: the limit comes from the whale's level), used when at most this old.
_PREFETCH_QUOTES: dict = {}
PREFETCH_QUOTE_MAX_AGE_SECONDS = 2.0


def _hot_pool() -> ThreadPoolExecutor:
    global _HOT_POOL
    with _HOT_POOL_LOCK:
        if _HOT_POOL is None:
            from venue import HOT_THREAD_PREFIX
            _HOT_POOL = ThreadPoolExecutor(max_workers=32, thread_name_prefix=HOT_THREAD_PREFIX)
        return _HOT_POOL


def _group_positions(client, wallet: str, token_id: str, positions_fn=None,
                     condition_id: Optional[str] = None) -> Optional[tuple]:
    """(market group, OPEN positions, CLOSED positions) of the wallet in the token's market/event;
    None without a group. The two position reads run in parallel.

    condition_id (the stream's conditionId, known before the market lookup): the market-scoped
    reads start at once, alongside the lookup, and are used when the group is that market (not a
    negative-risk event, which is read by event once the lookup names it)."""
    if positions_fn is None:
        from copytrade.tracker import wallet_group_positions as positions_fn
    pool = _hot_pool()
    read = lambda **scope: [pool.submit(positions_fn, wallet, status=st, **scope) for st in ("OPEN", "CLOSED")]
    early = read(condition_id=condition_id) if condition_id else None
    group = _market_group(client, token_id)
    if not group or not group["group"]:
        return None
    if early is not None and not group["event_id"] and str(group["cond"]).lower() == str(condition_id).lower():
        futures = early
    else:
        futures = read(**(dict(event_id=group["event_id"]) if group["event_id"] else dict(condition_id=group["cond"])))
    opened, closed = (f.result() for f in futures)
    return group, opened, closed


def prefetch_buy(client, wallet: str, token_id: str, condition_id: Optional[str] = None,
                 book: bool = False) -> bool:
    """Start a tracked wallet's BUY lookups as soon as its first fill is seen (stream aggregation
    window): market group + the wallet's positions for the two-sided guard, the venue's order
    metadata and, with book (mirror mode), the book read. Fire and forget; True when new work
    was started."""
    key = (str(wallet).lower(), str(token_id))
    clock = time.time()
    with _HOT_POOL_LOCK:
        for k in [k for k, (t, _) in _PREFETCH.items() if clock - t > PREFETCH_TTL_SECONDS]:
            _PREFETCH.pop(k, None)
        for k in [k for k, (t, _) in _PREFETCH_QUOTES.items() if clock - t > PREFETCH_QUOTE_MAX_AGE_SECONDS]:
            _PREFETCH_QUOTES.pop(k, None)
        if key in _PREFETCH:
            return False
    pool = _hot_pool()
    future = pool.submit(_group_positions, client, wallet, token_id, None, condition_id)
    from venue import quote, warm_order_metadata
    quote_future = pool.submit(quote, client, token_id) if book else None
    with _HOT_POOL_LOCK:
        _PREFETCH[key] = (clock, future)
        if quote_future is not None:
            _PREFETCH_QUOTES[str(token_id)] = (clock, quote_future)
    pool.submit(warm_order_metadata, client, token_id)
    try:
        from copytrade.wallet_nav import prefetch_if_missing
        prefetch_if_missing(wallet)
    except Exception:
        pass
    return True


def _prefetched_quote(token_id: str):
    """The book read prefetch_buy started for this token if at most PREFETCH_QUOTE_MAX_AGE_SECONDS old
    and not failed (removed either way), else None."""
    with _HOT_POOL_LOCK:
        hit = _PREFETCH_QUOTES.pop(str(token_id), None)
    if hit is None or time.time() - hit[0] > PREFETCH_QUOTE_MAX_AGE_SECONDS:
        return None
    future = hit[1]
    if future.done() and future.exception() is not None:
        return None
    return future


def keep_warm(client) -> None:
    """Fire-and-forget reads that keep the copy BUY's pooled connections open (CLOB book and
    order host, Data API positions, Gamma markets), so the next BUY never pays a new TLS setup."""
    from venue import keep_warm as venue_warm, _WARM_TOKEN
    from copytrade.tracker import keep_warm_data_api
    pool = _hot_pool()
    pool.submit(venue_warm, client)
    pool.submit(keep_warm_data_api)
    if _WARM_TOKEN:
        pool.submit(_market_for_token, client, _WARM_TOKEN)


def _prefetched(wallet: str, token_id: str):
    """The fresh prefetch future for this wallet/token (removed: one decision per prefetch), or None."""
    with _HOT_POOL_LOCK:
        hit = _PREFETCH.pop((str(wallet).lower(), str(token_id)), None)
    if hit is None or time.time() - hit[0] > PREFETCH_TTL_SECONDS:
        return None
    return hit[1]


def two_sided_conflict(client, signal: Signal, since: Optional[float], positions_fn=None) -> Optional[str]:
    """Why copying this BUY would copy one leg of a two-sided book (None = no conflict / unknown).

    Conflict: the wallet holds, or has bought since it entered the tracked list (since), another
    token of the same market (the opposite side) or, for negative-risk markets, another outcome of
    the same event. Sources: BUYs this process saw (instant, also the same batch) and the Data API
    positions (holdings and buys from before this process started), read by prefetch_buy when the
    stream saw the first fill, else now.
    """
    group = _market_group(client, signal.token_id)
    if not group or not group["group"]:
        return None
    wallet = str(signal.whale_address).lower()
    seen = _WALLET_BUYS.get((wallet, group["group"]), {})
    if any(tok != signal.token_id and (not since or ts >= float(since)) for tok, ts in seen.items()):
        return "wallet also bought another outcome of this " + ("event" if group["event_id"] else "market")
    future = _prefetched(wallet, signal.token_id) if positions_fn is None else None
    try:
        found = future.result() if future is not None else None
    except Exception:
        found = None
    if found is None:
        found = _group_positions(client, signal.whale_address, signal.token_id, positions_fn)
    if found is None:
        return None
    _, opened, closed = found
    other = lambda x: str(x.get("token_id")) != str(signal.token_id)
    num = lambda v: float(v or 0)
    if any(other(x) and num(x.get("current_size") or x.get("total_size")) > 0 for x in opened or []):
        return "wallet holds another outcome of this " + ("event" if group["event_id"] else "market")
    if since and any(other(x) and num(x.get("last_event_at")) >= float(since) for x in closed or []):
        return "wallet traded another outcome of this " + ("event" if group["event_id"] else "market") + " since tracked"
    return None


def _record_rejection(connection, signal: Signal, reason: str, now: datetime, q: Optional[dict] = None) -> None:
    """Persist a failed copy screening so the operator sees why a whale BUY was not copied."""
    logger.info(f"[CopyTrade] Rejected {signal.token_id}: {reason}")
    quote_fields = {k: q.get(k) for k in ("ask", "bid", "tick", "min_size")} if q else {}
    cand = Trade(
        token_id=signal.token_id,
        question=signal.market_title or signal.token_id,
        option=signal.outcome or "YES",
        reason=f"[CopyTrade:{signal.whale_name}] Rejected: {reason}",
        screening_result="fail",
        **quote_fields,
    )
    store.save_candidate(connection, cand, now=now)


def _log_latency(signal: Signal, t0: float, marks: dict, send) -> None:
    """One line per copy BUY sent: where the detect→POST time went (ms)."""
    def ms(a, b):
        return None if a is None or b is None else round((b - a) * 1000)
    wake = (datetime.now(timezone.utc) - signal.detected_at).total_seconds() * 1000 - (time.perf_counter() - t0) * 1000 \
        if signal.detected_at else None
    signed, sent, answered = (getattr(send, k, None) for k in ("signed", "sent", "answered"))
    started = getattr(send, "started", None)
    parts = dict(wake=None if wake is None else round(wake), guards=ms(t0, marks.get("guards")),
                 bankroll=ms(marks.get("guards"), marks.get("bankroll")),
                 two_sided=ms(marks.get("bankroll"), marks.get("two_sided")),
                 quote_wait=ms(marks.get("two_sided") or marks.get("bankroll"), marks.get("quote")),
                 size=ms(marks.get("quote"), marks.get("decided")), persist=ms(marks.get("decided"), started),
                 sign=ms(started, signed), post=ms(sent, answered), after=ms(answered, marks.get("submitted")))
    to_post = None if wake is None or sent is None else round(wake + (sent - t0) * 1000)
    to_answer = None if wake is None or answered is None else round(wake + (answered - t0) * 1000)
    print(f"[CopyTrade] latency {signal.source} {signal.token_id[:10]} detect→POST {to_post}ms, "
          f"detect→answer {to_answer}ms | " + " ".join(f"{k} {v}" for k, v in parts.items() if v is not None),
          flush=True)


def execute_copy_buy(
    connection,
    client,
    signal: Signal,
    config: dict,
    now: datetime,
    tracked_since: Optional[float] = None,
) -> Optional[Trade]:
    """Size and submit a copy BUY.

    mode "guarded": slippage/spread/drift gates, copy TP/SL and post-exit cooldown.
    mode "mirror": a GTD limit BUY at the whale's last fill level + mirror_limit_ticks, cancelled
    after mirror_order_ttl_seconds (see manage_copy_orders); it fills at the ask when the ask is at
    or below the limit. No TP/SL (the position exits only when the whale exits, see
    reconcile_copy_positions), no cooldown so a whale re-entry is mirrored.
    Both keep: pause, pending-attempt dedupe (one in-flight or unconfirmed order per token,
    serialized so a second signal cannot submit while one is still pending or unconfirmed), cash share,
    and (when size_mode is "prop") proportional sizing clipped to free cash and size_cap_frac
    of equity (min_order_mode=round_up raises a sub-minimum copy to 5 shares / $1 if cash allows);
    allow_adds copies another BUY of a token already held once the previous order
    is no longer pending and the new signal is a distinct wallet trade. Each trade id
    (or wallet+token+side+timestamp if the hash is missing) is copied at most once.
    Without allow_adds, a held token and a 300s burst window still skip.
    One book read per decision, reused by the venue pre-flight. The book read and the venue's
    order metadata run concurrently with the two-sided guard and the sizing reads; the stage
    timings go to one "[CopyTrade] latency" log line per BUY sent.
    """
    t0 = time.perf_counter()
    marks = {}
    mirror = is_mirror(config)
    if store.is_paused(connection):
        logger.info("[CopyTrade] Execution is paused by operator.")
        return None

    with _token_lock(str(signal.token_id)):
        return _execute_copy_buy_locked(connection, client, signal, config, now, tracked_since, t0, marks, mirror)


def _execute_copy_buy_locked(connection, client, signal, config, now, tracked_since, t0, marks, mirror):
    # Check post-exit cooldown
    if not mirror and store.is_cooling_down(connection, signal.token_id, now):
        logger.info(f"[CopyTrade] Token {signal.token_id} is in post-exit cooldown; skipping copy buy.")
        return None

    # One position per token unless allow_adds (copy every tracked BUY, including adds).
    allow_adds = bool(config.get("allow_adds", False))
    held = queries.holdings(connection, signal.token_id)
    if held and not allow_adds:
        logger.info(f"[CopyTrade] Already holding {signal.token_id}; skipping duplicate copy buy.")
        return None

    # Burst window only when we are not copying adds: same-token retriggers within 300s are skipped.
    if not allow_adds:
        recent_buy_key = f"copytrade:last_buy:{signal.token_id}"
        last_buy_ts = store.get_state(connection, recent_buy_key)
        if last_buy_ts:
            try:
                last_dt = datetime.fromisoformat(last_buy_ts)
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                cur_dt = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
                if (cur_dt - last_dt).total_seconds() < 300:
                    logger.info(f"[CopyTrade] Duplicate burst for {signal.token_id} within 300s; skipping.")
                    return None
            except Exception:
                pass

    pending = [a for a in store.load_attempts(connection)
               if a.get("token_id") == signal.token_id
               and a.get("phase") in ("submitting", "pending", "uncertain")]
    if pending:
        logger.info(f"[CopyTrade] Pending attempt exists for {signal.token_id}; skipping.")
        return None

    if _already_copied_trade(connection, signal):
        logger.info(f"[CopyTrade] Already copied trade {trade_identity(signal)}; skipping.")
        print(f"[CopyTrade] Skip BUY {signal.token_id} ({signal.whale_name}): already copied this trade", flush=True)
        return None

    marks["guards"] = time.perf_counter()
    from venue import quote, warm_order_metadata
    pool = _hot_pool()
    quote_future = (_prefetched_quote(signal.token_id) if mirror else None) or pool.submit(quote, client, signal.token_id)
    pool.submit(warm_order_metadata, client, signal.token_id)
    # Capital split (copy_trading.allocation_pct; the router gets the rest): read while the book loads
    alloc_pct = D(str(config.get("allocation_pct", 0.50)))
    avail_bankroll = get_available_copy_bankroll(connection, allocation_pct=alloc_pct)
    cap_frac = config.get("market_cap_frac")
    exposure_future = (pool.submit(market_exposure, client, signal.token_id, queries.holdings(connection))
                       if cap_frac is not None else None)
    marks["bankroll"] = time.perf_counter()

    if config.get("skip_two_sided", True):
        why = two_sided_conflict(client, signal, tracked_since)
        marks["two_sided"] = time.perf_counter()
        if why:
            GUARD_SKIPS["two_sided"] += 1
            print(f"[CopyTrade] Skip BUY {signal.token_id} ({signal.whale_name}): two-sided, {why}", flush=True)
            _record_rejection(connection, signal, f"two-sided: {why}", now)
            return None

    if config.get("skip_live_events", not mirror):
        market = _market_for_token(client, signal.token_id)
        if event_has_started(market, now):
            _record_rejection(connection, signal, "event already started", now)
            return None

    # Live market quote (requested above)
    try:
        q = quote_future.result()
    except Exception as e:
        logger.warning(f"[CopyTrade] Failed to get quote for {signal.token_id}: {e}")
        return None
    marks["quote"] = time.perf_counter()

    if mirror:
        tick = q["tick"]
        level = signal.last_price if signal.last_price is not None else signal.price
        passed_gate = bool(tick and tick > 0 and level is not None and level.is_finite() and D("0") < level < D("1"))
        price_bound = D("0")
        if passed_gate:
            ticks = int(config.get("mirror_limit_ticks", 1))
            price_bound = min((level / tick).to_integral_value(rounding=ROUND_UP) * tick + ticks * tick,
                              ((D("1") - tick) / tick).to_integral_value(rounding=ROUND_DOWN) * tick)
            passed_gate = D("0") < price_bound < D("1")
        reason = f"No usable whale level ({level}) or tick ({tick})"
    else:
        passed_gate, price_bound, reason = evaluate_slippage_gate(
            whale_price=signal.price,
            current_ask=q["ask"],
            tick_size=q["tick"],
            max_slippage_ticks=config.get("max_slippage_ticks", 2),
            current_bid=q.get("bid"),
            max_spread_ticks=config.get("max_spread_ticks", 3),
            max_downside_drift_ticks=config.get("max_downside_drift_ticks", 2),
        )

    if not passed_gate:
        _record_rejection(connection, signal, reason, now, q)
        return None

    # Near-certain outcomes: at most a cent of upside per share for the full downside.
    max_price = config.get("max_copy_price")
    if max_price is not None and price_bound >= D(str(max_price)):
        GUARD_SKIPS["max_price"] += 1
        print(f"[CopyTrade] Skip BUY {signal.token_id} ({signal.whale_name}): limit {price_bound} >= max_copy_price {max_price}", flush=True)
        _record_rejection(connection, signal, f"limit {price_bound} >= max_copy_price {max_price}", now, q)
        return None

    # Sizing: prop uses (wallet buy / wallet NAV) * equity, clipped to cash and size_cap_frac;
    # a missing NAV falls back to the fixed 5-share rule (and the $1 floor when min_order_mode
    # is round_up). Fixed mode is that same 5-share / $1 minimum, not the wallet's size.
    entry_shares = D(str(config.get("shares_per_trade", 5.0)))
    max_spend = D(str(config.get("max_spend_per_trade", 5.0)))
    size_mode = str(config.get("size_mode", "fixed")).lower()
    equity = queries.equity_at_cost(connection)
    if equity <= 0:
        # Shadow/live cash is usually in collateral_balance; if that row is missing, size off sleeve cash.
        equity = avail_bankroll
    # Per-market cap (market_cap_frac of equity, both outcomes / a neg-risk event together): the room
    # left is the cash this copy may use, so a buy that would cross the cap is sized down to the room
    # and dropped when the room is below the 5-share / $1 minimum. Nothing held is ever sold for it.
    market_capped = False
    if exposure_future is not None:
        try:
            group, exposure = exposure_future.result()
        except Exception as e:
            logger.warning(f"[CopyTrade] Market exposure lookup failed for {signal.token_id}: {e}; skipping.")
            return None
        room = market_cap_room(equity, exposure, cap_frac)
        cap_note = (f"${exposure:.2f} held in {group}, cap {float(cap_frac):.0%} of ${equity:.2f}, "
                    f"room ${room}")
        if room < avail_bankroll:
            avail_bankroll = room
            market_capped = True
    if size_mode == "prop":
        from copytrade.wallet_nav import get_cached_nav
        buy_usd = (signal.shares or D(0)) * (signal.price or D(0))
        nav = get_cached_nav(signal.whale_address)
        budget, shares, size_reason = calculate_prop_copy_order_size(
            price_bound=price_bound,
            min_order_size=q["min_size"],
            available_cash=avail_bankroll,
            equity=equity,
            buy_usd=buy_usd,
            nav=nav,
            cap_frac=D(str(config.get("size_cap_frac", "0.10"))),
            min_shares=D(str(config.get("min_shares", 5.0))),
            min_usd=D(str(config.get("min_copy_usd", 1.0))),
            fallback_shares=entry_shares,
            fallback_max_spend=max_spend,
            min_order_mode=str(config.get("min_order_mode", "skip")),
        )
        tok = signal.token_id[:10] + "…" if len(signal.token_id) > 10 else signal.token_id
        print(f"[CopyTrade] size {signal.whale_name} {tok}: {size_reason}", flush=True)
        if budget <= D("0") or shares <= 0:
            if market_capped:
                GUARD_SKIPS["market_cap"] += 1
                print(f"[CopyTrade] Skip BUY {signal.token_id} ({signal.whale_name}): market cap reached, {cap_note}", flush=True)
            logger.info(f"[CopyTrade] Could not size order for {signal.token_id}: {size_reason}")
            return None
    else:
        budget, shares, size_reason = calculate_copy_order_size(
            price_bound=price_bound,
            min_order_size=q["min_size"],
            available_bankroll=avail_bankroll,
            max_spend=max_spend,
            fixed_shares=entry_shares,
            min_usd=D(str(config.get("min_copy_usd", 1.0))),
            min_order_mode=str(config.get("min_order_mode", "skip")),
        )
        tok = signal.token_id[:10] + "…" if len(signal.token_id) > 10 else signal.token_id
        print(f"[CopyTrade] size {signal.whale_name} {tok}: {size_reason}", flush=True)
        if budget <= D("0") or shares <= 0:
            if market_capped:
                GUARD_SKIPS["market_cap"] += 1
                print(f"[CopyTrade] Skip BUY {signal.token_id} ({signal.whale_name}): market cap reached, {cap_note}", flush=True)
            logger.info(f"[CopyTrade] Could not size order for {signal.token_id}: {size_reason}")
            return None

    if market_capped and budget >= avail_bankroll - D("0.01"):
        print(f"[CopyTrade] market cap {signal.whale_name}: BUY {signal.token_id[:10]}… sized down to the room, {cap_note}", flush=True)

    # Autonomous TP/SL calculations (guarded mode only; mirror exits with the whale)
    sl_price = tp_price = None
    if not mirror:
        tp_ratio = D(str(config.get("take_profit_ratio", 0.25)))
        sl_ratio = D(str(config.get("stop_loss_ratio", 0.25)))
        sl_price, tp_price = calculate_copy_exits(
            price_bound, q["tick"], tp_ratio, sl_ratio, bid=q.get("bid"), ask=q.get("ask")
        )
    if not mirror and not (D("0") < sl_price < price_bound < tp_price < D("1")):
        _record_rejection(connection, signal, "stop cannot clear the bid without excessive risk", now, q)
        return None

    submitted_at = datetime.now(timezone.utc)
    detect_lag = (signal.detected_at - signal.timestamp).total_seconds()
    decide_lag = (submitted_at - signal.detected_at).total_seconds()
    if mirror:
        label = (f"Mirror limit @ {price_bound} (whale avg {signal.price:.4f}, last {level:.4f}, ask {q['ask']}; "
                 f"{signal.source} trade→detect {detect_lag:.2f}s, detect→submit {decide_lag:.2f}s)")
    else:
        label = f"Entry bound @ {price_bound:.2f} (whale @ {signal.price:.2f})"
    trade = Trade(
        token_id=signal.token_id,
        question=signal.market_title or signal.token_id,
        option=signal.outcome or "YES",
        reason=f"[CopyTrade:{signal.whale_name}] {label}",
        screening_result="pass",
        direction="BUY",
        budget=budget,
        shares=shares,
        ask=q["ask"],
        bid=q["bid"],
        tick=q["tick"],
        min_size=q["min_size"],
        price_bound=price_bound,
        sl_price=sl_price,
        tp_price=tp_price,
        phase="new",
        order_type="GTD" if mirror else "FAK",
        expires_at=submitted_at + timedelta(seconds=float(config.get("mirror_order_ttl_seconds", 45))) if mirror else None,
        copy_meta={
            "whale_address": signal.whale_address,
            "whale_name": signal.whale_name,
            "entry_price": str(price_bound),
            "sl_price": None if sl_price is None else str(sl_price),
            "tp_price": None if tp_price is None else str(tp_price),
            "mode": "mirror" if mirror else "guarded",
            "entered_at": now.isoformat(),
        },
    )

    marks["decided"] = time.perf_counter()
    store.save_candidate(connection, trade, now=now)
    _claim_copied_trade(connection, signal, now)
    import venue
    venue.LAST_SEND.started = None
    submit(trade, client, connection, now=now, require_exits=not mirror, quote=q)
    marks["submitted"] = time.perf_counter()
    if trade.phase in ("blocked", "invalid"):
        _unclaim_copied_trade(connection, signal)
        return trade  # nothing reached the venue: no burst marker, the signal may be retried
    _log_latency(signal, t0, marks, venue.LAST_SEND)
    store.set_state(connection, f"copytrade:last_buy:{signal.token_id}", now.isoformat())
    confirm(trade, client, connection)

    # Marked as soon as the order may have filled (an unresolved 'uncertain' one too): the shares
    # then never fall to the router's SL/TP. An order that ends unfilled loses the mark again
    # (manage_copy_orders / reconcile_copy_positions), never while shares are held.
    if trade.phase in ("confirmed", "recorded", "pending", "uncertain"):
        with connection:
            store.set_copy_position(connection, signal.token_id, trade.copy_meta)

    return trade


def manage_copy_orders(connection, client, now: datetime, expired_only: bool = False) -> List[Trade]:
    """Resting copy limit orders: confirm fills every pass, cancel at expires_at.

    A cancelled/expired order without fills ends as 'expired' (terminal), which frees the
    in-flight BUY slot and leaves the token unblocked; a partial fill is recorded as usual.
    expired_only: only the orders due for cancellation (the copy lane runs this before new
    signals, so released cash is there for sizing, and confirms the rest after them).
    """
    from venue import cancel
    done: List[Trade] = []
    for state in store.load_attempts(connection):
        if state.get("order_type") != "GTD" or not state.get("order_id") or state.get("phase") not in ("pending", "uncertain"):
            continue
        trade = Trade(**state)
        expires = _as_aware(trade.expires_at)
        if expired_only and (expires is None or now < expires):
            continue
        if expires is not None and now >= expires:
            cancel(client, trade.order_id)
        confirm(trade, client, connection)
        if trade.phase in ("expired", "recorded", "confirmed", "failed", "empty"):
            if trade.phase == "expired" and not queries.holdings(connection, trade.token_id):
                with connection:  # never unmark a copy position while its shares are held
                    connection.execute("DELETE FROM runtime_state WHERE key = ?", (f"copytrade:position:{trade.token_id}",))
            done.append(trade)
    return done


def process_copy_signals(
    connection,
    client,
    signals: List[Signal],
    config: dict,
    now: datetime,
    tracked_since: Optional[dict] = None,
) -> List[Trade]:
    """Process incoming signals: follow whale exits immediately and evaluate copy-buys.

    tracked_since: {wallet address (lower): epoch it entered the tracked list} for the two-sided guard.
    Every BUY of the batch is recorded first, so a wallet buying both sides at once copies neither.
    Each signal is decided once: copied, or skipped for a reason (never queued behind other orders).
    """
    executed_trades: List[Trade] = []
    if config.get("skip_two_sided", True):
        try:
            record_wallet_buys(client, signals)
        except Exception as e:
            logger.debug(f"[CopyTrade] Could not record wallet buys: {e}")

    for signal in signals:
        try:
            if signal.side == "SELL":
                exit_trade = handle_whale_exit(connection, client, signal, now)
                if exit_trade:
                    executed_trades.append(exit_trade)
            elif signal.side == "BUY":
                since = (tracked_since or {}).get(str(signal.whale_address).lower())
                buy_trade = execute_copy_buy(connection, client, signal, config, now, tracked_since=since)
                if buy_trade:
                    executed_trades.append(buy_trade)
        finally:
            try:
                store.set_state(connection, f"copytrade:signal:{signal.signal_id}", now.isoformat())
            except Exception:
                pass

    return executed_trades
