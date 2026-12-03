"""Live 2026-12-01: filled orders the venue no longer listed were booked as unfilled ('expired' /
'empty'), copies lost their copy marker and the router's SL/TP sold them. These pin the fixes."""
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace as N

import engine
import queries
import store
import venue
from engine import Trade, confirm, submit

UTC = timezone.utc
NOW = datetime(2026, 12, 1, 8, 42, tzinfo=UTC)


def _page(items):
    return N(iter_items=lambda: iter(list(items)))


def _fill(order_id='o1', token='tok', side='BUY', shares='14.29', price='0.07', trade_id='t1'):
    leg = N(order_id='maker', asset_id=token, side='SELL' if side == 'BUY' else 'BUY', price=D(price), matched_amount=D(shares))
    return N(id=trade_id, taker_order_id=order_id, asset_id=token, side=side, price=D(price), size=D(shares),
             status='CONFIRMED', matched_at=NOW, maker_orders=[leg])


class LiveLike:
    """get_order answers null (parse error) for matched orders; the unfiltered trade list misses
    fresh trades; trades by token and positions are readable."""
    def __init__(self, trades=(), position=D('0'), token='tok'):
        self.trades, self.position, self.token, self.queries = list(trades), position, token, []

    def get_order(self, order_id):
        raise ValueError('OpenOrder response did not match expected shape')

    def list_account_trades(self, **kw):
        self.queries.append(kw)
        if 'id' in kw:
            return _page(t for t in self.trades if t.id == kw['id'])
        if 'asset_id' in kw:
            return _page(t for t in self.trades if t.asset_id == kw['asset_id'])
        return _page([])

    def list_open_orders(self):
        return _page([])

    def list_positions(self):
        return _page([N(token_id=self.token, current_size=self.position, avg_price=D('0.07'), outcome='FlyQuest',
                        title='Map 1', status='OPEN')] if self.position > 0 else [])


def _attempt(conn, sent_ago, side='BUY', order_type='GTD', **kw):
    kw.setdefault('held_at_submit', D('0'))
    t = Trade('tok', direction=side, order_id='o1', phase='pending', order_type=order_type, shares=D('14.29'),
              budget=D('1.01'), price_bound=D('0.07'), submitted_at=datetime.now(UTC) - timedelta(seconds=sent_ago),
              expires_at=NOW if order_type == 'GTD' else None, **kw)
    store.save_attempt(conn, t)
    return t


def _hold(conn, token='tok', shares='14.29', sl=None, tp=None):
    store.save_fills(conn, Trade(token, order_id=f'b_{token}', phase='confirmed', sl_price=sl, tp_price=tp,
                                 fills=[dict(trade_id=f'f_{token}', shares=D(shares), execution_price=D('0.07'), executed_at=NOW)]))


def test_order_trades_since_reads_the_token_after_the_send():
    client = LiveLike([_fill(), _fill(order_id='other', trade_id='t2')])
    assert venue.order_trades_since(client, 'o1', 'tok', NOW) == {'t1'}
    assert client.queries[-1] == dict(asset_id='tok', after=str(int(NOW.timestamp()) - 5))
    assert venue.order_trades_since(N(), 'o1', 'tok', NOW) == set()
    assert venue.order_visible(client, 'o1') is False
    assert venue.position_size(LiveLike(position=D('5')), 'tok') == D('5')


def test_unlisted_order_stays_open_during_grace_and_blocks_a_duplicate_copy():
    conn = store.connect(':memory:')
    t = _attempt(conn, sent_ago=5)
    confirm(t, LiveLike(), conn)
    assert t.phase == 'pending' and [a['phase'] for a in store.load_attempts(conn)] == ['pending']
    again = Trade('tok', budget=D('1'), price_bound=D('0.07'), screening_result='pass', order_type='GTD',
                  expires_at=NOW, shares=D('14.29'))
    submit(again, None, conn, require_exits=False, submit_order=lambda c, **k: (_ for _ in ()).throw(AssertionError('sent')))
    assert again.phase == 'blocked'


def test_unlisted_fill_found_by_token_is_confirmed():
    conn = store.connect(':memory:')
    t = _attempt(conn, sent_ago=120)
    confirm(t, LiveLike([_fill()], position=D('14.29')), conn)
    assert t.phase == 'recorded' and t.trade_ids == ['t1']  # fills saved
    assert queries.holdings(conn, 'tok')[0]['shares'] == D('14.29')


def test_unlisted_order_after_grace_is_recorded_when_the_position_grew_then_sync_books_it_as_a_copy():
    conn = store.connect(':memory:')
    meta = {'whale_address': '0xe2d0', 'whale_name': 'W', 'mode': 'mirror'}
    t = _attempt(conn, sent_ago=120, copy_meta=meta)
    client = LiveLike(position=D('14.29'))
    confirm(t, client, conn)
    assert t.phase == 'recorded'  # never 'expired' while the venue shows the shares; the sync books them
    engine.sync_onchain_positions(conn, client)
    assert queries.holdings(conn, 'tok')[0]['shares'] == D('14.29')
    assert store.load_attempts(conn) == []  # recorded
    from copytrade.executor import copy_position
    assert copy_position(conn, 'tok')['whale_address'] == '0xe2d0'


def test_unlisted_order_after_grace_without_position_change_is_final():
    conn = store.connect(':memory:')
    buy = _attempt(conn, sent_ago=120)
    confirm(buy, LiveLike(), conn)
    assert buy.phase == 'expired' and queries.holdings(conn) == []
    _hold(conn)
    sell = Trade('tok', direction='SELL', order_id='o2', phase='pending', shares=D('14.29'), price_bound=D('0.10'),
                 submitted_at=datetime.now(UTC) - timedelta(seconds=120), held_at_submit=D('14.29'))
    confirm(sell, LiveLike(position=D('14.29')), conn)
    assert sell.phase == 'empty'


def test_unlisted_sell_is_recorded_when_the_position_shrank():
    conn = store.connect(':memory:')
    _hold(conn)
    sell = Trade('tok', direction='SELL', order_id='o2', phase='pending', shares=D('14.29'), price_bound=D('0.10'),
                 submitted_at=datetime.now(UTC) - timedelta(seconds=120), held_at_submit=D('14.29'))
    confirm(sell, LiveLike(position=D('0')), conn)
    assert sell.phase == 'recorded'


def test_copy_buy_left_uncertain_is_still_marked_as_a_copy(monkeypatch):
    from copytrade.executor import execute_copy_buy, copy_position
    from copytrade.models import Signal
    conn = store.connect(':memory:')
    conn.execute("INSERT OR REPLACE INTO runtime_state VALUES ('collateral_balance', '100.00')")
    monkeypatch.setattr(venue, 'quote', lambda c, t: dict(bid=D('0.06'), ask=D('0.07'), tick=D('0.01'), min_size=D('5')))
    monkeypatch.setattr(venue, 'submit', lambda c, **a: dict(ok=True, order_id='o1', trade_ids=[]))
    monkeypatch.setattr(venue, 'attempt_result', lambda c, o, ids: (_ for _ in ()).throw(ValueError('complementary')))
    sig = Signal(whale_address='0xe2d0aa', whale_name='W', side='BUY', token_id='tok', price=D('0.06'),
                 shares=D('100'), tx_hash='tx1', market_title='Map 1', outcome='FlyQuest')
    cfg = {'mode': 'mirror', 'allocation_pct': 1.0, 'shares_per_trade': 5.0, 'max_spend_per_trade': 5.0, 'min_shares': 5.0,
           'min_order_mode': 'round_up', 'min_copy_usd': 1.0}
    trade = execute_copy_buy(conn, None, sig, cfg, NOW)
    assert trade.phase == 'uncertain'
    assert copy_position(conn, 'tok')['whale_address'] == '0xe2d0aa'
    assert store.load_attempts(conn)[0]['copy_meta']['whale_name'] == 'W'


def test_expired_copy_order_keeps_the_marker_while_shares_are_held(monkeypatch):
    from copytrade.executor import manage_copy_orders, copy_position
    conn = store.connect(':memory:')
    monkeypatch.setattr(venue, 'attempt_result', lambda c, o, ids: dict(terminal=True, trades=[]))
    client = N(cancel_order=lambda order_id: N(canceled=[order_id]), get_order=lambda order_id: N(id=order_id))
    for token, held in (('held', True), ('flat', False)):
        if held:
            _hold(conn, token)
        with conn:
            store.set_copy_position(conn, token, {'whale_address': '0xw'})
        store.save_attempt(conn, Trade(token, order_id=f'o_{token}', phase='pending', order_type='GTD',
                                       shares=D('5'), price_bound=D('0.5'), expires_at=NOW))
    done = manage_copy_orders(conn, client, NOW + timedelta(seconds=1))
    assert sorted(t.phase for t in done) == ['expired', 'expired']
    assert copy_position(conn, 'held') is not None and copy_position(conn, 'flat') is None


def test_marked_copy_never_gets_model_sl_tp_in_tick():
    conn = store.connect(':memory:')
    store.set_state(conn, 'copy_trading_mode', 'mirror')
    _hold(conn, 'tok', '5', sl=D('.60'), tp=D('.72'))
    _hold(conn, 'bare', '5')
    for token in ('tok', 'bare'):
        with conn:
            store.set_copy_position(conn, token, {'whale_address': '0xw'})
    calls = []
    client = N(get_order_book=lambda **kw: N(asset_id=kw.get('token_id'), bids=[N(price=D('.75'), size=D('20'))],
                                             asks=[N(price=D('.80'), size=D('20'))], tick_size=D('.01'), min_order_size=D('5')),
               create_market_order=lambda **kw: kw, post_order=lambda kw: (calls.append(kw) or N(ok=False)))
    markets = [dict(question='Q', outcomes=[dict(token_id=t, option='Yes', ask='.80', bid='.75', tick='.01', min_size='5')
                                            for t in ('tok', 'bare')])]
    engine.tick(conn, client, lambda m: [.5, .5], markets, D('5'), D('100'), NOW)
    assert calls == []  # take profit .72 is hit, but copies exit with their wallet only
    row = conn.execute("SELECT sl_price, tp_price FROM buy_fills WHERE token_id='bare'").fetchone()
    assert tuple(row) == (None, None)  # no model exits written onto a copy
    conn.execute("DELETE FROM runtime_state WHERE key='copytrade:position:tok'")
    engine.tick(conn, client, lambda m: [.5, .5], markets, D('5'), D('100'), NOW)
    assert [c['side'] for c in calls] == ['SELL']  # an unmarked (router) holding still uses its SL/TP


def test_recovery_pass_attempts_are_logged(capsys):
    import main
    main.print_attempts([Trade('tok', direction='SELL', phase='empty'), Trade('x', direction='SELL', phase='blocked')], '')
    assert capsys.readouterr().out == 'tok SELL empty\n'


def test_backfill_marks_held_copies_from_their_newest_copy_attempt():
    from scripts.backfill_copy_markers import missing_markers, resolve_wallets
    from copytrade.models import WhaleTarget
    from copytrade.executor import copy_position
    conn = store.connect(':memory:')
    for token in ('copy', 'router', 'marked'):
        _hold(conn, token)
    store.save_attempt(conn, Trade('copy', reason='[CopyTrade:0xe2d0…7bbf] Mirror limit @ 0.07', order_id='o',
                                   phase='expired', order_type='GTD', price_bound=D('0.07'), expires_at=NOW))
    store.save_attempt(conn, Trade('router', reason='model pick', order_id='r', phase='recorded'))
    with conn:
        store.set_copy_position(conn, 'marked', {'whale_address': '0xkeep'})
    names = resolve_wallets([WhaleTarget('0xE2D0' + '0' * 30 + '7bbf', '')])
    found, skipped = missing_markers(conn, names)
    assert [(t, m['whale_address'], m['entry_price']) for t, m in found] == [('copy', '0xe2d0' + '0' * 30 + '7bbf', '0.07')]
    assert skipped == [('router', 'no copy BUY attempt')]
    with conn:
        for token, meta in found:
            store.set_copy_position(conn, token, meta, only_if_missing=True)
    assert copy_position(conn, 'copy')['mode'] == 'mirror' and copy_position(conn, 'marked') == {'whale_address': '0xkeep'}


# --- 2026-12-01 12:19 check: filled orders still booked 'expired'; 'uncertain' attempts never resolved ---

class VisibleCancelled(LiveLike):
    """Order 9099211… (10:52 CET): get_order answered at once with a stopped order, zero matched and no
    trade ids, while the order had matched; its trade was listed later."""
    def get_order(self, order_id):
        return N(id=order_id, status='CANCELED', order_type='GTD', size_matched=D('0'), original_size=D('5'),
                 associate_trades=[])


def _mint(order_id='o1', token='tok', trade_id='t1', price='0.35', shares='5'):
    """Our BUY matched against a BUY of the other outcome (a mint): maker leg on the other token."""
    leg = N(order_id='maker', asset_id='other', side='BUY', price=D('1') - D(price), matched_amount=D(shares))
    return N(id=trade_id, taker_order_id=order_id, asset_id=token, side='BUY', price=D(price), size=D(shares),
             status='CONFIRMED', matched_at=NOW, maker_orders=[leg])


def test_visible_cancelled_order_is_not_final_inside_the_grace():
    conn = store.connect(':memory:')
    t = _attempt(conn, sent_ago=0.3, held_at_submit=D('0'))
    confirm(t, VisibleCancelled(), conn)
    assert t.phase == 'pending'  # was 'expired' 0.3 s after the send


def test_visible_cancelled_order_after_grace_is_recorded_when_the_position_grew():
    conn = store.connect(':memory:')
    t = _attempt(conn, sent_ago=120, held_at_submit=D('0'))
    confirm(t, VisibleCancelled(position=D('5')), conn)
    assert t.phase == 'recorded'
    t2 = _attempt(conn, sent_ago=120, held_at_submit=D('0'))
    confirm(t2, VisibleCancelled(position=D('0')), conn)
    assert t2.phase == 'expired'  # the position never moved: final


def test_fill_the_sync_booked_first_is_not_expired():
    """Order 0x948c… on 3503115… (11:36 CET): 5 shares held before, the sync booked the new 5 at 11:36:28,
    and the old check compared the venue (10) to our books (10) and called it 'expired'."""
    conn = store.connect(':memory:')
    _hold(conn, shares='5')
    t = _attempt(conn, sent_ago=480, held_at_submit=D('5'))
    store.save_fills(conn, Trade('tok', order_id='onchain:tok', phase='confirmed',
                                 fills=[dict(trade_id='onchain:x', shares=D('5'), execution_price=D('0.47'), executed_at=NOW)]))
    confirm(t, VisibleCancelled(position=D('10')), conn)
    assert t.phase == 'recorded'
    assert queries.holdings(conn, 'tok') and _held_total(conn) == D('10')


def _held_total(conn):
    return sum((h['shares'] for h in queries.holdings(conn, 'tok')), D('0'))


def test_complementary_fill_is_confirmed_at_our_price():
    conn = store.connect(':memory:')
    t = _attempt(conn, sent_ago=120, held_at_submit=D('0'))
    confirm(t, LiveLike([_mint(price='0.07', shares='14.29')], position=D('14.29')), conn)
    assert t.phase == 'recorded' and _held_total(conn) == D('14.29')
    row = conn.execute("SELECT execution_price FROM buy_fills WHERE token_id='tok'").fetchone()
    assert D(str(row[0])) == D('0.07')


def test_complementary_fill_the_sync_already_booked_is_not_counted_twice():
    conn = store.connect(':memory:')
    t = _attempt(conn, sent_ago=120, held_at_submit=D('0'))
    store.save_fills(conn, Trade('tok', order_id='onchain:tok', phase='confirmed',
                                 fills=[dict(trade_id='onchain:x', shares=D('5'), execution_price=D('0.35'), executed_at=NOW)]))
    confirm(t, LiveLike([_mint()], position=D('5')), conn)
    assert t.phase == 'recorded' and _held_total(conn) == D('5')


def test_legacy_uncertain_attempt_resolves_without_double_count():
    """The 5 attempts stuck 'uncertain' on 12-01 (7987…, 3756…, 3852…, 2034…, 3943…): no send baseline,
    complementary trades, shares already booked by the sync."""
    conn = store.connect(':memory:')
    store.save_fills(conn, Trade('tok', order_id='onchain:tok', phase='confirmed',
                                 fills=[dict(trade_id='onchain:x', shares=D('5'), execution_price=D('0.39'), executed_at=NOW)]))
    t = _attempt(conn, sent_ago=3600, trade_ids=['t1'], held_at_submit=None)
    t.phase = 'uncertain'; store.save_attempt(conn, t)
    confirm(t, LiveLike([_mint(price='0.39')], position=D('5')), conn)
    assert t.phase == 'recorded' and _held_total(conn) == D('5') and store.load_attempts(conn) == []


def test_unreadable_attempt_resolves_after_the_grace():
    conn = store.connect(':memory:')
    boom = lambda c, o, ids: (_ for _ in ()).throw(ValueError('Ambiguous complementary token execution'))
    young = _attempt(conn, sent_ago=5, held_at_submit=D('0'))
    confirm(young, LiveLike(position=D('5')), conn, attempt_result=boom)
    assert young.phase == 'uncertain'
    grown = _attempt(conn, sent_ago=120, held_at_submit=D('0'))
    confirm(grown, LiveLike(position=D('5')), conn, attempt_result=boom)
    assert grown.phase == 'recorded'
    flat = _attempt(conn, sent_ago=120, held_at_submit=D('0'))
    confirm(flat, LiveLike(position=D('0')), conn, attempt_result=boom)
    assert flat.phase == 'expired'


def test_open_buy_never_blocks_a_sell_after_a_wallet_exit():
    conn = store.connect(':memory:')
    _hold(conn, shares='5')
    t = _attempt(conn, sent_ago=5)
    t.phase = 'uncertain'; store.save_attempt(conn, t)
    sent = []
    sell = Trade('tok', direction='SELL', shares=D('5'), price_bound=D('0.01'), screening_result='pass')
    submit(sell, None, conn, require_exits=False,
           submit_order=lambda c, **k: (sent.append(k) or dict(ok=True, order_id='s1', trade_ids=[])))
    assert sell.phase != 'blocked' and sent
    sell2 = Trade('tok', direction='SELL', shares=D('5'), price_bound=D('0.01'), screening_result='pass')
    submit(sell2, None, conn, require_exits=False, submit_order=lambda c, **k: (_ for _ in ()).throw(AssertionError('sent')))
    buy = Trade('tok', budget=D('1'), price_bound=D('0.07'), screening_result='pass', shares=D('14.29'))
    submit(buy, None, conn, require_exits=False, submit_order=lambda c, **k: (_ for _ in ()).throw(AssertionError('sent')))
    assert sell2.phase == 'blocked' and buy.phase == 'blocked'  # one SELL at a time; no second BUY


def _old_copy_attempt(conn, token, name, **kw):
    """A pre-fix copy BUY attempt: reason names the wallet, no copy_meta, booked 'expired'."""
    store.save_attempt(conn, Trade(token, reason=f'[CopyTrade:{name}] Mirror limit @ 0.07', order_id=f'o_{token}',
                                   phase='expired', order_type='GTD', price_bound=D('0.07'), expires_at=NOW, **kw))


def test_venue_synced_copy_lot_gets_its_marker_and_never_the_router_sl_tp():
    """Live 2026-12-01 09:47-10:06 CET: filled copy BUYs booked 'expired' became `onchain:` lots with
    router SL/TP and no marker; the router then sold them. The sync restores the marker from the
    copy attempt (reason or copy_meta) and the router leaves the position alone."""
    from copytrade.executor import copy_position
    conn = store.connect(':memory:')
    store.set_state(conn, 'copy_trading_mode', 'mirror')
    # the wallet's address is known from a newer attempt that carried copy_meta
    store.save_attempt(conn, Trade('other', reason='[CopyTrade:W] Mirror limit @ 0.5', order_id='o_other', phase='recorded',
                                   copy_meta={'whale_address': '0xwallet', 'whale_name': 'W', 'mode': 'mirror'}))
    _old_copy_attempt(conn, 'tok', 'W')
    store.save_attempt(conn, Trade('router_tok', reason='Model probability 70%', order_id='r', phase='recorded',
                                   sl_price=D('.60'), tp_price=D('.72')))
    pos = lambda tok: N(token_id=tok, current_size=D('5'), avg_price=D('0.07'), outcome='Yes', title='Q', status='OPEN')
    client = N(list_positions=lambda: _page([pos('tok'), pos('router_tok')]),
               list_account_trades=lambda **kw: _page([]), get_balance_allowance=lambda **kw: N(balance='1000000'))
    engine.sync_onchain_positions(conn, client)
    assert queries.holdings(conn, 'tok')[0]['shares'] == D('5')
    assert copy_position(conn, 'tok')['whale_address'] == '0xwallet'
    assert copy_position(conn, 'router_tok') is None  # a router holding keeps its SL/TP
    # the booked lot carries SL/TP from the router attempt only for the router token, none for the copy
    row = conn.execute("SELECT sl_price, tp_price FROM buy_fills WHERE token_id='tok'").fetchone()
    assert tuple(row) == (None, None)


def test_held_copy_without_a_marker_is_healed_on_every_sync_and_skips_sl_tp():
    from copytrade.executor import copy_position, heal_copy_markers
    conn = store.connect(':memory:')
    store.set_state(conn, 'copy_trading_mode', 'mirror')
    _hold(conn, 'tok', '5', sl=D('.60'), tp=D('.72'))  # an `onchain:` style lot with router exits, no marker
    _hold(conn, 'router', '5', sl=D('.60'), tp=D('.72'))
    store.save_attempt(conn, Trade('tok', reason='[CopyTrade:W] Mirror limit @ 0.07', order_id='o', phase='expired',
                                   order_type='GTD', expires_at=NOW, copy_meta={'whale_address': '0xw', 'whale_name': 'W',
                                                                                'mode': 'mirror', 'entry_price': '0.07'}))
    assert heal_copy_markers(conn) == ['tok']
    assert copy_position(conn, 'tok')['whale_name'] == 'W' and copy_position(conn, 'router') is None
    assert heal_copy_markers(conn) == []  # nothing left to heal: idempotent
    calls = []
    client = N(get_order_book=lambda **kw: N(asset_id=kw.get('token_id'), bids=[N(price=D('.75'), size=D('20'))],
                                             asks=[N(price=D('.80'), size=D('20'))], tick_size=D('.01'), min_order_size=D('5')),
               create_market_order=lambda **kw: kw, post_order=lambda kw: (calls.append(kw) or N(ok=False)))
    markets = [dict(question='Q', outcomes=[dict(token_id=t, option='Yes', ask='.80', bid='.75', tick='.01', min_size='5')
                                            for t in ('tok', 'router')])]
    engine.tick(conn, client, lambda m: [.5, .5], markets, D('5'), D('100'), NOW)
    assert [c.get('token_id') for c in calls] == ['router']  # only the router holding hit its take profit


def test_copy_attempt_with_an_unresolvable_wallet_is_left_alone():
    from copytrade.executor import heal_copy_markers, missing_markers
    conn = store.connect(':memory:')
    _hold(conn, 'tok', '5')
    _old_copy_attempt(conn, 'tok', 'Nobody')
    assert heal_copy_markers(conn) == []
    assert missing_markers(conn)[1] == [('tok', "wallet 'Nobody' not in the tracked list")]
