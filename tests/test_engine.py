import unittest
import pytest
from decimal import Decimal as D
from engine import Trade, screen, calculate_exits, submit, confirm, stop_price_below_bid
import store

class EngineTests(unittest.TestCase):
    def test_same_trade_receives_model_prices_and_transparent_reason(self):
        t=Trade('a', 'Who?', 'Alice', market={'outcomes':[{'token_id':'a'},{'token_id':'b'}]}, ask=D('.40'),bid=D('.39'))
        self.assertIs(screen(t,lambda market:[.6,.4]),t)
        self.assertIs(calculate_exits(t),t)
        self.assertEqual((t.sl_price,t.tp_price),(D('.22'),D('.60')))
        self.assertIn('60',t.reason)

class ExecutionTests(unittest.TestCase):
    def test_lost_response_is_durable_uncertainty_without_resubmission(self):
        class Venue:
            calls=0
            def place_market_order(self, **kwargs):
                self.calls+=1
                raise TimeoutError('lost response')
        connection=store.connect(':memory:')
        store.set_state(connection,'weekly_loss_limit',D('100'))
        trade=Trade('a',budget=D('2'),price_bound=D('.4'),screening_result='pass',sl_price=D('.2'),tp_price=D('.6'))
        venue=Venue()
        submit(trade,venue,connection,submit_order=lambda c,**k:c.place_market_order(**k))
        submit(trade,venue,connection,submit_order=lambda c,**k:c.place_market_order(**k))
        self.assertEqual((trade.phase,venue.calls),('uncertain',1))
        self.assertEqual(store.load_attempts(connection)[0]['phase'],'uncertain')

class ConfirmationTests(unittest.TestCase):
    def test_matched_is_not_confirmed_and_partial_fill_uses_actual_price(self):
        from datetime import datetime,timezone
        class Venue:
            settled=False
            def attempt_result(self,order_id,trade_ids):
                return {'terminal':True,'trades':[dict(trade_id='f',order_id=order_id,token_id='a',side='BUY',status='CONFIRMED' if self.settled else 'MATCHED',shares='2',execution_price='.39',executed_at=datetime(2026,10,1,tzinfo=timezone.utc))]}
        connection=store.connect(':memory:');venue=Venue()
        trade=Trade('a',budget=D('2'),order_id='o',phase='pending',price_bound=D('.4'),sl_price=D('.2'),tp_price=D('.6'))
        confirm(trade,venue,connection,attempt_result=lambda c,o,t:c.attempt_result(o,t))
        self.assertEqual(trade.phase,'pending')
        venue.settled=True;confirm(trade,venue,connection,attempt_result=lambda c,o,t:c.attempt_result(o,t))
        import queries
        self.assertEqual(queries.holdings(connection)[0]['average_purchase_price'],D('.39'))

class WeeklyTests(unittest.TestCase):
    def test_threshold_pause_latches_until_monday_and_resets(self):
        from datetime import datetime,timezone
        from engine import buying_allowed
        connection=store.connect(':memory:')
        t=Trade('a',order_id='b',phase='confirmed',sl_price=D('.2'),tp_price=D('.6'),fills=[dict(trade_id='f',shares=D('2'),execution_price=D('.4'),executed_at=datetime(2026,10,1,tzinfo=timezone.utc))])
        store.save_fills(connection,t)
        self.assertFalse(buying_allowed(connection,D('.8'),datetime(2026,10,1,tzinfo=timezone.utc)))
        self.assertFalse(buying_allowed(connection,D('100'),datetime(2026,10,2,tzinfo=timezone.utc)))
        self.assertTrue(buying_allowed(connection,D('.8'),datetime(2026,10,5,tzinfo=timezone.utc)))

    def test_disabled_weekly_cap_allows_buying_and_does_not_latch(self):
        from datetime import datetime,timezone
        from engine import buying_allowed, weekly_cap
        connection=store.connect(':memory:')
        t=Trade('a',order_id='b',phase='confirmed',sl_price=D('.2'),tp_price=D('.6'),fills=[dict(trade_id='f',shares=D('2'),execution_price=D('.4'),executed_at=datetime(2026,10,1,tzinfo=timezone.utc))])
        store.save_fills(connection,t)
        now=datetime(2026,10,1,tzinfo=timezone.utc)
        self.assertIsNone(weekly_cap(None))
        self.assertIsNone(weekly_cap(D('0')))
        self.assertEqual(weekly_cap(D('100')), D('100'))
        self.assertTrue(buying_allowed(connection, D('0'), now))
        self.assertTrue(buying_allowed(connection, None, now))
        self.assertIsNone(store.get_state(connection, 'buy_paused_until'))

    def test_disabled_weekly_cap_ignores_leftover_weekly_pause(self):
        from datetime import datetime,timezone
        from engine import buying_allowed
        connection=store.connect(':memory:')
        store.set_state(connection,'buy_paused_until','2026-11-16T00:00:00+00:00')
        now=datetime(2026,11,10,tzinfo=timezone.utc)
        self.assertTrue(buying_allowed(connection, D('0'), now))
        self.assertFalse(buying_allowed(connection, D('100'), now))

if __name__ == '__main__': unittest.main()

def test_restart_known_order_records_once_and_lost_id_blocks_only_its_token():
    from datetime import datetime, timezone
    import queries
    class Venue:
        def attempt_result(self, order_id, trade_ids):
            return dict(terminal=True,trades=[dict(trade_id='f',order_id=order_id,token_id='a',side='BUY',status='CONFIRMED',shares='2',execution_price='.39',executed_at=datetime(2026,10,1,tzinfo=timezone.utc))])
    conn=store.connect(':memory:')
    t=Trade('a',budget=D('2'),order_id='o',phase='uncertain',price_bound=D('.4'),sl_price=D('.2'),tp_price=D('.6'))
    store.save_attempt(conn,t)
    recovered=Trade(**store.load_attempts(conn)[0]);v=Venue()
    confirm(recovered,v,conn,attempt_result=lambda c,o,t:c.attempt_result(o,t))
    confirm(recovered,v,conn,attempt_result=lambda c,o,t:c.attempt_result(o,t))
    assert queries.holdings(conn)[0]['shares']==D('2')
    uncertain=Trade('a',phase='uncertain');store.save_attempt(conn,uncertain)
    same=Trade('a',budget=D('2'),price_bound=D('.4'),screening_result='pass',sl_price=D('.2'),tp_price=D('.6'))
    submit(same,None,conn)
    assert same.phase=='blocked'
    other=Trade('b',budget=D('2'),price_bound=D('.4'),screening_result='pass',sl_price=D('.2'),tp_price=D('.6'))
    submit(other,None,conn,submit_order=lambda c,**kw:dict(ok=True,order_id='ob',trade_ids=[]))
    assert other.phase=='pending'


def test_failed_settlement_and_empty_terminal_orders_do_not_create_fills():
    import queries
    conn=store.connect(':memory:')
    t=Trade('a',order_id='o',phase='pending')
    confirm(t,None,conn,attempt_result=lambda c,o,ids:dict(terminal=True,trades=[]))
    assert t.phase=='empty' and queries.holdings(conn)==[]


def test_invalid_numeric_model_and_exit_rules_fail_closed():
    t=Trade('a',market={'outcomes':[{'token_id':'a'},{'token_id':'b'}]},ask=D('.4'),bid=D('.39'))
    screen(t,lambda m:[float('nan'),.4])
    assert t.screening_result=='fail'
    t.probability=D('.35');calculate_exits(t)
    assert t.phase=='invalid'
    t.phase='new';t.probability=D('1.0');calculate_exits(t)
    assert t.phase=='invalid'

def test_confirmed_response_survives_database_reopen_and_records_once(tmp_path):
    from datetime import datetime,timezone
    import queries
    path=tmp_path/'restart.sqlite'
    conn=store.connect(path)
    trade=Trade('a',budget=D('2'),order_id='o',phase='confirmed',sl_price=D('.2'),tp_price=D('.6'),fills=[dict(trade_id='f',shares=D('2'),execution_price=D('.4'),executed_at=datetime(2026,10,1,tzinfo=timezone.utc))])
    store.save_attempt(conn,trade);conn.close()
    conn=store.connect(path);trade=Trade(**store.load_attempts(conn)[0])
    confirm(trade,None,conn);conn.close()
    conn=store.connect(path)
    assert store.load_attempts(conn)==[]
    assert queries.holdings(conn)[0]['shares']==D('2')


def test_failed_settlement_is_terminal_without_a_purchase():
    import queries
    conn=store.connect(':memory:')
    t=Trade('a',order_id='o',phase='pending')
    confirm(t,None,conn,attempt_result=lambda c,o,ids:dict(terminal=True,trades=[dict(trade_id='f',order_id='o',token_id='a',side='BUY',status='FAILED')]))
    assert t.phase=='failed' and queries.holdings(conn)==[]


def test_non_numeric_scores_reject_instead_of_crashing():
    t=Trade('a',market={'outcomes':[{'token_id':'a'},{'token_id':'b'}]},ask=D('.4'),bid=D('.39'))
    screen(t,lambda m:['garbage',.4])
    assert t.screening_result=='fail'

def test_pre_post_restart_does_not_repeat_and_pause_still_allows_stop_loss_exit():
    from datetime import datetime,timezone
    from engine import tick
    from types import SimpleNamespace as N
    conn=store.connect(':memory:');now=datetime(2026,10,1,tzinfo=timezone.utc)
    stored=Trade('lost',phase='submitting');store.save_attempt(conn,stored)
    trade=Trade('a',order_id='buy',phase='confirmed',sl_price=D('.2'),tp_price=D('.6'),fills=[dict(trade_id='f',shares=D('2'),execution_price=D('.4'),executed_at=now)])
    store.save_fills(conn,trade)
    store.set_state(conn,'buy_paused_until','2026-10-05T00:00:00+00:00')
    calls=[]
    client=N(get_order_book=lambda **kw:N(asset_id='a',bids=[N(price=D('.19'),size=D('10'))],asks=[N(price=D('.4'),size=D('10'))],tick_size=D('.01'),min_order_size=D('1')),create_market_order=lambda **kw:kw,post_order=lambda kw:(calls.append(kw) or N(ok=False)))
    markets=[dict(question='Who?',outcomes=[dict(token_id='a',option='A',ask='.4',bid='.19',tick='.01',min_size='1'),dict(token_id='b',option='B',ask='.4',bid='.3',tick='.01',min_size='1')])]
    tick(conn,client,lambda m:[.6,.4],markets,D('2'),D('10'),now)
    assert len(calls)==1 and calls[0]['side']=='SELL' and calls[0]['min_price']=='0.19'
    assert store.load_attempts(conn)[0]['phase']=='uncertain'


def test_no_bid_and_nonstandard_ticks_are_respected():
    for step in ('.005','.0025'):
        trade=Trade('a',ask=D('.40'),bid=D('.392'),tick=D(step),probability=D('.603'))
        calculate_exits(trade)
        assert trade.tp_price % D(step)==0 and trade.sl_price % D(step)==0
    trade=Trade('a',direction='SELL',entry_price=D('.4'),ask=D('.4'),bid=D('0'),probability=D('.6'))
    calculate_exits(trade)
    assert trade.phase=='invalid'

def test_fill_exceeding_budget_or_duplicate_trade_ids_stays_uncertain():
    from datetime import datetime,timezone
    import queries
    now=datetime(2026,10,1,tzinfo=timezone.utc)
    for records in ([dict(trade_id='f',order_id='o',token_id='a',side='BUY',status='CONFIRMED',shares='10',execution_price='.4',executed_at=now)], [dict(trade_id='f',order_id='o',token_id='a',side='BUY',status='CONFIRMED',shares='1',execution_price='.4',executed_at=now)]*2):
        conn=store.connect(':memory:');trade=Trade('a',budget=D('2'),order_id='o',phase='pending',price_bound=D('.4'))
        confirm(trade,None,conn,attempt_result=lambda c,o,ids:dict(terminal=True,trades=records))
        assert trade.phase=='uncertain' and queries.holdings(conn)==[]


def test_transaction_allocation_failure_survives_reopen(tmp_path):
    from datetime import datetime,timezone
    import pytest,queries
    path=tmp_path/'atomic.sqlite';conn=store.connect(path);now=datetime(2026,10,1,tzinfo=timezone.utc)
    buy=Trade('a',order_id='b',phase='confirmed',sl_price=D('.2'),tp_price=D('.6'),fills=[dict(trade_id='f',shares=D('2'),execution_price=D('.4'),executed_at=now)])
    store.save_fills(conn,buy)
    sale=Trade('a',direction='SELL',order_id='s',phase='confirmed',fills=[dict(trade_id='s1',shares=D('1'),execution_price=D('.6'),executed_at=now),dict(trade_id='s2',shares=D('2'),execution_price=D('.6'),executed_at=now)])
    store.save_attempt(conn,sale)
    with pytest.raises(ValueError):
        store.save_fills(conn,sale)
    conn.close();conn=store.connect(path)
    assert queries.holdings(conn)[0]['shares']==D('2')
    assert store.load_attempts(conn)[0]['phase']=='confirmed'

def test_sdk_transport_confirmation_failure_is_durable_uncertainty():
    from polymarket.errors import TransportError
    conn=store.connect(':memory:');t=Trade('a',order_id='o',phase='pending')
    def unavailable(*args):
        raise TransportError('temporarily unavailable')
    confirm(t,None,conn,attempt_result=unavailable)
    assert t.phase=='uncertain' and store.load_attempts(conn)[0]['order_id']=='o'

def test_rejected_post_is_terminal_and_not_repeated():
    conn=store.connect(':memory:');store.set_state(conn,'weekly_loss_limit',D('100'))
    trade=Trade('a',budget=D('2'),price_bound=D('.4'),screening_result='pass',sl_price=D('.2'),tp_price=D('.6'))
    calls=[]
    def rejected(client,**kw):
        calls.append(kw);return dict(ok=False,order_id=None,trade_ids=[])
    submit(trade,None,conn,submit_order=rejected)
    submit(trade,None,conn,submit_order=rejected)
    assert trade.phase=='rejected' and len(calls)==1 and store.load_attempts(conn)==[]

def test_direct_submission_rejects_invalid_exit_prices():
    conn=store.connect(':memory:')
    for sl,tp in ((D('NaN'),D('.6')),(D('.6'),D('.2')),(D('.2'),D('1'))):
        t=Trade('a',price_bound=D('.4'),sl_price=sl,tp_price=tp)
        submit(t,None,conn)
        assert t.phase=='invalid' and store.load_attempts(conn)==[]

def test_same_trade_flows_through_execution_confirmation_and_storage():
    from datetime import datetime,timezone
    conn=store.connect(':memory:');store.set_state(conn,'weekly_loss_limit',D('100'))
    t=Trade('a',market={'outcomes':[{'token_id':'a'},{'token_id':'b'}]},ask=D('.4'),bid=D('.39'),budget=D('2'))
    assert screen(t,lambda m:[.6,.4]) is t
    assert calculate_exits(t) is t
    assert submit(t,None,conn,submit_order=lambda c,**kw:dict(ok=True,order_id='o',trade_ids=['f'])) is t
    facts=dict(trade_id='f',order_id='o',token_id='a',side='BUY',status='CONFIRMED',shares='2',execution_price='.39',executed_at=datetime(2026,10,1,tzinfo=timezone.utc))
    assert confirm(t,None,conn,attempt_result=lambda c,o,ids:dict(terminal=True,trades=[facts])) is t
    assert store.save_fills(conn,t) is t
    t.phase='confirmed'
    assert store.save_fills(conn,t) is t


def test_bounded_edge_multiplier_budget_scaling():
    from datetime import datetime, timezone
    from types import SimpleNamespace as N
    from engine import tick
    now = datetime(2026, 10, 1, tzinfo=timezone.utc)

    cases = [
        # (prob, ask, expected_budget)
        (0.60, 0.50, D('1.30')),   # edge +0.10 -> 1.0 * (1 + 3 * 0.10) = 1.30
        (0.85, 0.50, D('2.00')),   # edge +0.35 -> 1.0 * min(2, 1 + 3 * 0.35) = 2.00 (ceiling cap)
        (0.51, 0.50, D('1.03')),   # edge +0.01 -> 1.0 * (1 + 3 * 0.01) = 1.03
        (0.70, 0.50, D('1.60')),   # edge +0.20 -> 1.0 * (1 + 3 * 0.20) = 1.60
    ]

    for p, ask, expected_b in cases:
        conn = store.connect(':memory:')
        submitted = []
        client = N(
            create_market_order=lambda **kw: kw,
            post_order=lambda kw: (submitted.append(kw) or N(ok=True, order_id='ord-1', trade_ids=['tr-1'])),
        )
        markets = [
            dict(
                question='Q',
                outcomes=[
                    dict(token_id='tok-yes', option='Yes', ask=str(ask), bid=str(round(ask - 0.01, 2)), tick='.01', min_size='1'),
                    dict(token_id='tok-no', option='No', ask=str(round(1 - ask, 2)), bid=str(round(1 - ask - 0.01, 2)), tick='.01', min_size='1'),
                ],
            )
        ]
        scorer = lambda m, prob=p: [prob, round(1 - prob, 4)]
        attempts = tick(conn, client, scorer, markets, D('1.0'), D('100'), now)
        assert len(attempts) == 1
        assert attempts[0].token_id == 'tok-yes'
        assert attempts[0].budget == expected_b


def test_venue_minimum_share_sizing_caps_budget_to_min_size():
    from datetime import datetime, timezone
    from types import SimpleNamespace as N
    from engine import tick
    now = datetime(2026, 10, 1, tzinfo=timezone.utc)

    # 1. At price 0.705 with min_size 5, budget should be 5 * 0.705 = 3.53 (not flat $5.00)
    conn = store.connect(':memory:')
    client = N(
        create_market_order=lambda **kw: kw,
        post_order=lambda kw: N(ok=True, order_id='ord-1', trade_ids=['tr-1']),
    )
    markets = [
        dict(
            question='Ceasefire?',
            outcomes=[
                dict(token_id='tok-yes', option='Yes', ask='0.705', bid='0.70', tick='.005', min_size='5'),
                dict(token_id='tok-no', option='No', ask='0.295', bid='0.29', tick='.005', min_size='5'),
            ],
        )
    ]
    scorer = lambda m: [0.72, 0.28]
    attempts = tick(conn, client, scorer, markets, D('5.0'), D('100'), now)
    assert len(attempts) == 1
    assert attempts[0].token_id == 'tok-yes'
    assert attempts[0].budget == D('3.53')
    assert attempts[0].budget / attempts[0].price_bound >= D('5')

    # 2. At price 0.95 with min_size 5, high probability bet is unlocked up to amount_per_buy ($5.0)
    conn2 = store.connect(':memory:')
    markets2 = [
        dict(
            question='High prob?',
            outcomes=[
                dict(token_id='tok-high', option='Yes', ask='0.95', bid='0.94', tick='.01', min_size='5'),
                dict(token_id='tok-low', option='No', ask='0.05', bid='0.04', tick='.01', min_size='5'),
            ],
        )
    ]
    scorer2 = lambda m: [0.97, 0.03]
    attempts2 = tick(conn2, client, scorer2, markets2, D('5.0'), D('100'), now)
    assert len(attempts2) == 1
    assert attempts2[0].token_id == 'tok-high'
    assert attempts2[0].budget == D('4.75')
    assert attempts2[0].budget / attempts2[0].price_bound >= D('5')


def test_logit_exit_bracket_properties_and_tail_protection():
    # 1. Large edge outlier that previously caused negative linear SL (2*0.4 - 0.9 = -0.1)
    t1 = Trade('a', ask=D('.40'), bid=D('.39'), tick=D('.01'), probability=D('.90'))
    calculate_exits(t1)
    assert t1.phase == 'new'
    assert t1.sl_price == D('.04')
    assert t1.tp_price == D('.90')

    # 2. Longshot underdog with high edge (entry 0.25, p 0.75 -> previously 2*0.25 - 0.75 = -0.25)
    t2 = Trade('b', ask=D('.25'), bid=D('.24'), tick=D('.01'), probability=D('.75'))
    calculate_exits(t2)
    assert t2.phase == 'new'
    assert t2.sl_price == D('.03')
    assert t2.tp_price == D('.75')

    # 3. Symmetric midpoint (entry 0.50, p 0.55 -> identical to linear: SL = 0.45, TP = 0.55)
    t3 = Trade('c', ask=D('.50'), bid=D('.49'), tick=D('.01'), probability=D('.55'))
    calculate_exits(t3)
    assert t3.phase == 'new'
    assert t3.sl_price == D('.45')
    assert t3.tp_price == D('.55')

    # 4. Tail underdog where raw SL falls below minimum tick size -> fails closed safely
    t4 = Trade('d', ask=D('.01'), bid=D('.01'), tick=D('.01'), probability=D('.99'))
    calculate_exits(t4)
    assert t4.phase == 'invalid'


def test_screen_quantizes_probability_to_tick_and_rejects_sub_tick_floating_point_epsilon():
    market = {
        'outcomes': [
            {'token_id': 'tok-yes', 'option': 'Yes'},
            {'token_id': 'tok-no', 'option': 'No'},
        ]
    }
    # Case 1: Tail contract at 0.1 cents (ask=0.001) where float epsilon produces prob 0.0010000000000000002
    t1 = Trade('tok-yes', ask=D('0.001'), bid=D('0.000'), tick=D('0.001'), market=market)
    scorer1 = lambda m: [0.0010000000000000002, 0.9989999999999999]
    screen(t1, scorer1)
    # Quantized to tick size 0.001 -> 0.001 == ask -> strictly fails screening
    assert t1.screening_result == 'fail'
    assert t1.probability == D('0.001')

    # Case 2: Genuine edge of at least 1 tick (0.002 vs ask 0.001) passes screening
    t2 = Trade('tok-yes', ask=D('0.001'), bid=D('0.000'), tick=D('0.001'), market=market)
    scorer2 = lambda m: [0.002, 0.998]
    screen(t2, scorer2)
    assert t2.screening_result == 'pass'
    assert t2.probability == D('0.002')


def test_confirm_quantizes_execution_price_and_cash_spend_to_cent_precision():
    from datetime import datetime, timezone
    import queries
    now = datetime(2026, 10, 1, tzinfo=timezone.utc)
    conn = store.connect(':memory:')
    # Real-world Polymarket scenario: budget is $1.02, 44.347827 shares matched at 0.0229999995264706 (float32 tick 0.023)
    # Raw product is 1.0200000000000000893862, which exceeds 1.02 by 8e-17 without cent quantization.
    trade = Trade(
        'tok-yes',
        budget=D('1.02'),
        order_id='order-1',
        phase='pending',
        tick=D('0.001'),
        price_bound=D('0.023'),
        sl_price=D('0.017'),
        tp_price=D('0.031'),
    )
    records = [
        dict(
            trade_id='trade-leg-1',
            order_id='order-1',
            token_id='tok-yes',
            side='BUY',
            status='CONFIRMED',
            shares=D('44.347827'),
            execution_price=D('0.0229999995264706'),
            executed_at=now,
        )
    ]
    confirm(trade, None, conn, attempt_result=lambda c, o, ids: dict(terminal=True, trades=records))
    assert trade.phase == 'recorded'
    assert trade.fills[0]['execution_price'] == D('0.023')
    assert len(queries.holdings(conn)) == 1
    assert queries.holdings(conn)[0]['shares'] == D('44.347827')


def test_held_position_exits_at_stored_stop_loss_when_model_probability_drops_below_entry():
    from datetime import datetime, timezone
    from engine import tick
    from types import SimpleNamespace as N
    conn = store.connect(':memory:')
    now = datetime(2026, 10, 1, tzinfo=timezone.utc)
    trade = Trade(
        'tok-held', order_id='buy-1', phase='confirmed',
        sl_price=D('.20'), tp_price=D('.60'),
        fills=[dict(trade_id='f1', shares=D('10'), execution_price=D('.40'), executed_at=now)]
    )
    store.save_fills(conn, trade)
    calls = []
    client = N(
        get_order_book=lambda **kw: N(asset_id='tok-held', bids=[N(price=D('.19'), size=D('20'))], asks=[N(price=D('.40'), size=D('20'))], tick_size=D('.01'), min_order_size=D('1')),
        create_market_order=lambda **kw: kw,
        post_order=lambda kw: (calls.append(kw) or N(ok=False)),
    )
    markets = [
        dict(
            question='Will Team A win?',
            outcomes=[
                dict(token_id='tok-held', option='Yes', ask='.40', bid='.19', tick='.01', min_size='1'),
                dict(token_id='tok-other', option='No', ask='.60', bid='.55', tick='.01', min_size='1'),
            ]
        )
    ]
    scorer = lambda m: [0.25, 0.75]
    attempts = tick(conn, client, scorer, markets, D('5'), D('100'), now)
    assert len(calls) == 1
    assert calls[0]['side'] == 'SELL'
    assert calls[0]['min_price'] == '0.19'
    sell_attempts = [a for a in attempts if a.direction == 'SELL']
    assert len(sell_attempts) == 1
    assert sell_attempts[0].token_id == 'tok-held'
    assert sell_attempts[0].sl_price == D('.20')


def test_unhandled_held_token_exits_at_stop_loss():
    from datetime import datetime, timezone
    from engine import tick
    from types import SimpleNamespace as N
    conn = store.connect(':memory:')
    now = datetime(2026, 10, 1, tzinfo=timezone.utc)
    trade = Trade(
        'tok-unhandled', order_id='buy-2', phase='confirmed',
        sl_price=D('.20'), tp_price=D('.60'),
        fills=[dict(trade_id='f2', shares=D('10'), execution_price=D('.40'), executed_at=now)]
    )
    store.save_fills(conn, trade)
    calls = []
    client = N(
        get_order_book=lambda **kw: N(asset_id='tok-unhandled', bids=[N(price=D('.18'), size=D('20'))], asks=[N(price=D('.40'), size=D('20'))], tick_size=D('.01'), min_order_size=D('1')),
        create_market_order=lambda **kw: kw,
        post_order=lambda kw: (calls.append(kw) or N(ok=False)),
    )
    markets = []
    scorer = lambda m: []
    attempts = tick(conn, client, scorer, markets, D('5'), D('100'), now)
    assert len(calls) == 1
    assert calls[0]['side'] == 'SELL'
    assert calls[0]['min_price'] == '0.18'
    sell_attempts = [a for a in attempts if a.direction == 'SELL']
    assert len(sell_attempts) == 1
    assert sell_attempts[0].token_id == 'tok-unhandled'
    assert sell_attempts[0].sl_price == D('.20')


def test_sub_5_shares_held_token_exits_at_take_profit():
    from datetime import datetime, timezone
    from engine import tick
    from types import SimpleNamespace as N
    conn = store.connect(':memory:')
    now = datetime(2026, 10, 1, tzinfo=timezone.utc)
    # Holding 4.92 shares (less than Polymarket's 5 share buy minimum)
    trade = Trade(
        'tok-small', order_id='buy-small', phase='confirmed',
        sl_price=D('.60'), tp_price=D('.72'),
        fills=[dict(trade_id='f-small', shares=D('4.92'), execution_price=D('.67'), executed_at=now)]
    )
    store.save_fills(conn, trade)
    calls = []
    # Market specifies min_order_size=5 (or min_size=5), but bid is .75 (>= tp .72)
    client = N(
        get_order_book=lambda **kw: N(asset_id='tok-small', bids=[N(price=D('.75'), size=D('20'))], asks=[N(price=D('.80'), size=D('20'))], tick_size=D('.01'), min_order_size=D('5')),
        create_market_order=lambda **kw: kw,
        post_order=lambda kw: (calls.append(kw) or N(ok=False)),
    )
    markets = [dict(question='Skin cancer?', outcomes=[dict(token_id='tok-small', option='No', ask='.80', bid='.75', tick='.01', min_size='5')])]
    attempts = tick(conn, client, lambda m: [.5], markets, D('5'), D('100'), now)
    assert len(calls) == 1
    assert calls[0]['side'] == 'SELL'
    assert calls[0]['shares'] == '4.92'
    assert calls[0]['min_price'] == '0.75'
    sell_attempts = [a for a in attempts if a.direction == 'SELL']
    assert len(sell_attempts) == 1
    assert sell_attempts[0].token_id == 'tok-small'
    assert sell_attempts[0].shares == D('4.92')


def test_exited_position_enters_cooldown_and_blocks_immediate_rebuy():
    from datetime import datetime, timezone, timedelta
    from engine import tick
    from types import SimpleNamespace as N
    conn = store.connect(':memory:')
    now = datetime(2026, 10, 1, tzinfo=timezone.utc)
    store.set_cooldown(conn, 'tok-cool', now + timedelta(hours=12))

    calls = []
    client = N(
        get_order_book=lambda **kw: N(asset_id='tok-cool', bids=[N(price=D('.40'), size=D('20'))], asks=[N(price=D('.42'), size=D('20'))], tick_size=D('.01'), min_order_size=D('1')),
        create_market_order=lambda **kw: kw,
        post_order=lambda kw: (calls.append(kw) or N(ok=False)),
    )
    markets = [
        dict(
            question='Test Match?',
            outcomes=[
                dict(token_id='tok-cool', option='Yes', ask='.42', bid='.40', tick='.01', min_size='1'),
                dict(token_id='tok-other', option='No', ask='.58', bid='.56', tick='.01', min_size='1'),
            ]
        )
    ]
    attempts = tick(conn, client, lambda m: [.70, .30], markets, D('5'), D('100'), now)
    assert not any(a.direction == 'BUY' for a in attempts)
    assert len(calls) == 0
    row = conn.execute("SELECT screening_result, reason FROM candidates WHERE token_id = 'tok-cool'").fetchone()
    assert row[0] == 'fail'
    assert 'cooldown' in row[1]


def test_invalid_candidate_with_none_price_bound_skips_without_crashing():
    from datetime import datetime, timezone
    from decimal import Decimal as D
    from engine import tick
    import store

    now = datetime(2026, 10, 19, 12, 0, 0, tzinfo=timezone.utc)
    conn = store.connect(':memory:')
    calls = []
    client = type('N', (), {
        'get_order_book': lambda **kw: type('Book', (), {'asset_id': 'tok-bad', 'bids': [], 'asks': [], 'tick_size': D('.01'), 'min_order_size': D('5')})(),
        'create_market_order': lambda **kw: kw,
        'post_order': lambda kw: (calls.append(kw) or type('Res', (), {'ok': False})()),
    })()
    # ask >= 1.0 makes calculate_exits mark trade.phase = 'invalid' without setting price_bound
    markets = [
        dict(
            question='Invalid Candidate Market?',
            outcomes=[
                dict(token_id='tok-bad', option='Yes', ask='1.0', bid='0.5', tick='.01', min_size='5'),
            ]
        )
    ]
    # Scorer outputs 0.99 (passes screening)
    attempts = tick(conn, client, lambda m: [0.99], markets, D('5'), D('100'), now)
    assert not any(a.direction == 'BUY' for a in attempts)
    assert len(calls) == 0


def test_stored_take_profit_is_not_chased_when_model_probability_rises():
    from datetime import datetime, timezone
    from engine import tick
    from types import SimpleNamespace as N
    conn = store.connect(':memory:')
    now = datetime(2026, 10, 1, tzinfo=timezone.utc)
    trade = Trade(
        'tok-tp', order_id='buy-tp', phase='confirmed',
        sl_price=D('.20'), tp_price=D('.60'),
        fills=[dict(trade_id='ftp', shares=D('10'), execution_price=D('.40'), executed_at=now)]
    )
    store.save_fills(conn, trade)
    calls = []
    client = N(
        get_order_book=lambda **kw: N(asset_id='tok-tp', bids=[N(price=D('.70'), size=D('20'))], asks=[N(price=D('.71'), size=D('20'))], tick_size=D('.01'), min_order_size=D('1')),
        create_market_order=lambda **kw: kw,
        post_order=lambda kw: (calls.append(kw) or N(ok=False)),
    )
    markets = [dict(question='Held market?', outcomes=[
        dict(token_id='tok-tp', option='Yes', ask='.71', bid='.70', tick='.01', min_size='1'),
        dict(token_id='tok-other', option='No', ask='.30', bid='.29', tick='.01', min_size='1'),
    ])]
    # Model now thinks this is a 90% outcome; stored TP of 0.60 must still fire.
    attempts = tick(conn, client, lambda m: [0.90, 0.10], markets, D('5'), D('100'), now)
    assert len(calls) == 1
    sell_attempts = [a for a in attempts if a.direction == 'SELL']
    assert len(sell_attempts) == 1
    assert sell_attempts[0].tp_price == D('.60')
    assert sell_attempts[0].sl_price == D('.20')


def test_force_close_stays_armed_until_sell_is_recorded():
    from datetime import datetime, timezone
    from engine import tick
    from types import SimpleNamespace as N
    conn = store.connect(':memory:')
    now = datetime(2026, 10, 1, tzinfo=timezone.utc)
    trade = Trade(
        'tok-fc', order_id='buy-fc', phase='confirmed',
        sl_price=D('.20'), tp_price=D('.60'),
        fills=[dict(trade_id='ffc', shares=D('10'), execution_price=D('.40'), executed_at=now)]
    )
    store.save_fills(conn, trade)
    store.set_state(conn, 'force_close:tok-fc', 'true')
    client = N(
        get_order_book=lambda **kw: N(asset_id='tok-fc', bids=[N(price=D('.40'), size=D('20'))], asks=[N(price=D('.41'), size=D('20'))], tick_size=D('.01'), min_order_size=D('1')),
        create_market_order=lambda **kw: kw,
        post_order=lambda kw: N(ok=False),
    )
    markets = [dict(question='Force close me?', outcomes=[
        dict(token_id='tok-fc', option='Yes', ask='.41', bid='.40', tick='.01', min_size='1'),
    ])]
    tick(conn, client, lambda m: [0.50], markets, D('5'), D('100'), now)
    assert store.is_force_closed(conn, 'tok-fc') is True


def test_tight_stop_is_pushed_below_the_bid():
    # Model edge is tiny, so the raw logit SL sits on the bid (immediate stop-out).
    t = Trade('tok', ask=D('.53'), bid=D('.52'), tick=D('.01'), probability=D('.54'))
    calculate_exits(t)
    assert t.phase == 'new'
    # margin = max(1 tick, spread + 1 tick) = 0.02; cap = floor(0.52 - 0.02) = 0.50
    assert t.sl_price == D('.50')
    assert t.sl_price < t.bid
    assert t.tp_price == D('.54')


def test_already_wide_stop_is_not_widened_further():
    t = Trade('tok', ask=D('.50'), bid=D('.49'), tick=D('.01'), probability=D('.55'))
    calculate_exits(t)
    assert t.phase == 'new'
    assert t.sl_price == D('.45')  # already 4 ticks below the bid


def test_wide_spread_invalidates_entry_when_stop_cannot_clear_the_bid():
    t = Trade('tok', ask=D('.50'), bid=D('.10'), tick=D('.01'), probability=D('.55'))
    calculate_exits(t)
    assert t.phase == 'invalid'


def test_stop_price_below_bid_leaves_wider_stops_unchanged():
    tick = D('.01')
    wide = stop_price_below_bid(D('.39'), D('.40'), tick, D('.22'))
    assert wide == D('.22')
    tight = stop_price_below_bid(D('.52'), D('.53'), tick, D('.52'))
    assert tight == D('.50')


def test_preflight_failure_is_rejected_not_uncertain_and_post_send_errors_stay_uncertain(tmp_path):
    from datetime import datetime as _dt, timezone as _tz
    from decimal import Decimal as _D
    import store as _store
    import venue as _venue
    from engine import Trade as _Trade, submit as _submit
    from types import SimpleNamespace as _N
    conn = _store.connect(tmp_path / "preflight.sqlite")
    now = _dt(2026, 11, 10, 12, 0, tzinfo=_tz.utc)

    def sell():
        return _Trade("tok", "Q", "Yes", direction="SELL", shares=_D("5"), price_bound=_D("0.58"),
                      sl_price=_D("0.01"), tp_price=_D("0.99"), phase="new")

    def bid_moved(client, **kw):
        raise _venue.PreflightError("Order below minimum or outside available book")

    t = _submit(sell(), None, conn, submit_order=bid_moved, now=now)
    assert t.phase == "rejected" and "pre-flight" in t.reason
    assert _store.load_attempts(conn) == []  # terminal: never blocks the next exit

    def network_after_send(client, **kw):
        raise ConnectionError("reset after post")
    assert _submit(sell(), None, conn, submit_order=network_after_send, now=now).phase == "uncertain"

    # venue.submit classifies its own checks: bid below the SELL bound, and no book at all.
    book = _N(asset_id="tok", bids=[_N(price=_D(".57"), size=_D("10"))], asks=[_N(price=_D(".58"), size=_D("10"))],
              tick_size=_D(".01"), min_order_size=_D("5"), timestamp=None)
    client = _N(get_order_book=lambda **kw: book)
    import pytest
    with pytest.raises(_venue.PreflightError):
        _venue.submit(client, token_id="tok", side="SELL", shares="5", min_price="0.58", order_type="FAK")
    dead = _N(get_order_book=lambda **kw: (_ for _ in ()).throw(RuntimeError("No orderbook exists")))
    with pytest.raises(_venue.PreflightError):
        _venue.submit(dead, token_id="tok", side="SELL", shares="5", min_price="0.58", order_type="FAK")


def test_force_close_waits_without_a_bid_and_dust_is_not_reported(tmp_path, monkeypatch):
    from datetime import datetime as _dt, timezone as _tz
    from decimal import Decimal as _D
    from types import SimpleNamespace as _N
    import engine as _engine
    import store as _store
    import queries as _queries
    import venue as _venue
    conn = _store.connect(tmp_path / "force.sqlite")
    now = _dt(2026, 11, 10, 12, 0, tzinfo=_tz.utc)
    for tok, shares in (("tok_dead", "5"), ("tok_dust", "0.004")):
        _store.save_fills(conn, _engine.Trade(token_id=tok, question="Q", option="Yes", direction="BUY", order_id=f"b_{tok}",
                          phase="confirmed", sl_price=_D("0.30"), tp_price=_D("0.60"),
                          fills=[{"trade_id": f"f_{tok}", "shares": _D(shares), "execution_price": _D("0.40"), "executed_at": now}]))
    _store.set_state(conn, "force_close:tok_dead", "true")
    sent = []
    monkeypatch.setattr(_venue, "submit", lambda c, **kw: (sent.append(kw), dict(ok=True, order_id="o", trade_ids=[]))[1])
    quotes = {"tok_dust": dict(bid=_D("0.10"), ask=_D("0.11"), tick=_D("0.01"), min_size=_D("1"))}

    def quote(client, tok):
        if tok not in quotes:
            raise ValueError("No orderbook exists for the requested token id")
        return quotes[tok]
    monkeypatch.setattr(_venue, "quote", quote)
    client = _N(get_order_book=lambda **kw: (_ for _ in ()).throw(RuntimeError("No orderbook exists")))
    attempts = _engine.tick(conn, client, lambda t: None, [], _D("5"), _D("0"), now)
    assert sent == [] and attempts == []      # dead book waits; dust SL hit is never sent nor printed
    assert _store.is_force_closed(conn, "tok_dead") and _queries.holdings(conn, "tok_dead")
    quotes["tok_dead"] = dict(bid=_D("0"), ask=_D("0.01"), tick=_D("0.01"), min_size=_D("1"))
    assert _engine.tick(conn, client, lambda t: None, [], _D("5"), _D("0"), now) == [] and sent == []
    quotes["tok_dead"] = dict(bid=_D("0.20"), ask=_D("0.21"), tick=_D("0.01"), min_size=_D("1"))
    _engine.tick(conn, client, lambda t: None, [], _D("5"), _D("0"), now)
    assert sent and sent[0]["token_id"] == "tok_dead" and sent[0]["min_price"] == "0.20"


def test_confirm_marks_attempt_failed_when_save_fills_raises(tmp_path, monkeypatch):
    import queries
    conn = store.connect(tmp_path / 'fail_fills.sqlite')
    now = __import__('datetime').datetime(2026, 10, 1, tzinfo=__import__('datetime').timezone.utc)
    trade = Trade('a', budget=D('2'), order_id='o', phase='confirmed', sl_price=D('.2'), tp_price=D('.6'),
                  fills=[dict(trade_id='f', shares=D('2'), execution_price=D('.4'), executed_at=now)],
                  reason='mirror fill')
    store.save_attempt(conn, trade)

    def boom(connection, t):
        raise sqlite_err()

    class sqlite_err(Exception):
        def __str__(self):
            return 'FOREIGN KEY constraint failed'

    monkeypatch.setattr(store, 'save_fills', boom)
    confirm(trade, None, conn)
    assert trade.phase == 'failed'
    assert 'save_fills failed' in trade.reason
    assert store.load_attempts(conn) == []  # failed is terminal: interlock is free
    assert queries.holdings(conn) == []


def test_tick_survives_a_confirmed_attempt_whose_save_fills_fails(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from engine import tick
    conn = store.connect(tmp_path / 'tick_fail.sqlite')
    now = datetime(2026, 10, 1, tzinfo=timezone.utc)
    trade = Trade('stuck', budget=D('0.01'), order_id='shadow-ord-1', phase='confirmed', sl_price=D('.2'), tp_price=D('.6'),
                  fills=[dict(trade_id='f', shares=D('5'), execution_price=D('.002'), executed_at=now)])
    store.save_attempt(conn, trade)

    def boom(connection, t):
        raise RuntimeError('FOREIGN KEY constraint failed')

    monkeypatch.setattr(store, 'save_fills', boom)
    attempts = tick(conn, None, lambda m: [], [], D('5'), D('0'), now)
    assert store.get_state(conn, 'attempt:' + trade.attempt_id)['phase'] == 'failed'
    assert store.load_attempts(conn) == []
    other = Trade('b', budget=D('2'), price_bound=D('.4'), screening_result='pass', sl_price=D('.2'), tp_price=D('.6'))
    submit(other, None, conn, now=now)
    assert other.phase != 'blocked'
    # tick itself must not raise; the returned attempts list is for the router pass (empty markets)
    assert attempts == []


def test_confirm_still_records_a_buy_when_the_onchain_lot_was_already_sold(tmp_path):
    from datetime import datetime, timezone
    import queries
    now = datetime(2026, 10, 1, tzinfo=timezone.utc)
    conn = store.connect(tmp_path / 'onchain_sold.sqlite')
    conn.execute('INSERT INTO buy_fills VALUES (?,?,?,?,?,?,?,?)',
                 ('onchain:tok', 'tok', 'YES', '5', '0.005', None, None, now.isoformat()))
    conn.execute('INSERT INTO sell_fills VALUES (?,?,?,?,?,?)',
                 ('s1', 'onchain:tok', 'tok', '5', '0.004', now.isoformat()))
    conn.commit()
    trade = Trade('tok', budget=D('0.01'), order_id='o', phase='confirmed', option='YES',
                  fills=[dict(trade_id='f', shares=D('5'), execution_price=D('.002'), executed_at=now)])
    confirm(trade, None, conn)
    assert trade.phase == 'recorded'
    assert store.load_attempts(conn) == []
    held = queries.holdings(conn)
    assert held[0]['token_id'] == 'tok' and held[0]['shares'] == D('5')
    assert queries.average_purchase_price(conn, 'tok', remaining=True) == D('.002')


def test_tick_scores_each_market_once_and_uses_the_batch_scorer():
    from engine import score_markets, _cached_scorer
    calls = []
    def scorer(m):
        calls.append(m['question'])
        if m['question'] == 'bad':
            raise ValueError('Invalid outcome distribution')
        return [0.6, 0.4]
    markets = [dict(question='a', outcomes=[{}, {}]), dict(question='bad', outcomes=[{}, {}])]
    cached = _cached_scorer(scorer, score_markets(scorer, markets))
    assert cached(markets[0]) == [0.6, 0.4] and cached(markets[0]) == [0.6, 0.4]
    with pytest.raises(ValueError):
        cached(markets[1])
    assert calls == ['a', 'bad']                       # once per market, not per outcome
    batched = []
    scorer.batch = lambda ms: batched.append(len(ms)) or [[0.7, 0.3] for _ in ms]
    assert _cached_scorer(scorer, score_markets(scorer, markets))(markets[1]) == [0.7, 0.3]
    assert batched == [2] and calls == ['a', 'bad']    # one batch call, no per-market calls
