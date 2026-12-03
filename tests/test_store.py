from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
import queries
import store

NOW = datetime(2026, 10, 1, tzinfo=timezone.utc)


def trade(direction='BUY', order='o1', shares='2', price='.40', token='t', when=NOW):
    return SimpleNamespace(token_id=token, question='Question?', option='Yes', reason='reason',
        screening_result='ACCEPT', direction=direction, sl_price=D('.2'), tp_price=D('.8'),
        attempt_id=order, order_id=order, phase='confirmed',
        fills=[dict(trade_id='f', shares=D(shares), execution_price=D(price), executed_at=when)])


def test_confirmed_purchase_is_durable_and_precise(tmp_path):
    path = tmp_path / 'history.db'
    conn = store.connect(path)
    purchase = trade(shares='2.000000000000000001')
    store.save_candidate(conn, purchase)
    store.save_fills(conn, purchase)
    purchase.phase = 'confirmed'
    store.save_fills(conn, purchase)
    conn.close()
    conn = store.connect(path)
    assert queries.holdings(conn) == [dict(token_id='t', shares=D('2.000000000000000001'), average_purchase_price=D('.40'))]
    assert queries.purchase_lots(conn, 't')[0]['buy_fill_id'] == 'o1:f'


def test_fifo_sales_repeat_and_oversell_rollback(tmp_path):
    conn = store.connect(tmp_path / 'history.db')
    store.save_fills(conn, trade())
    store.save_fills(conn, trade(order='o2', shares='3', price='.50', when=NOW+timedelta(seconds=1)))
    sale = trade('SELL', 's1', '3', '.60', when=NOW+timedelta(seconds=2))
    store.save_fills(conn, sale)
    sale.phase = 'confirmed'
    store.save_fills(conn, sale)
    assert queries.holdings(conn) == [dict(token_id='t', shares=D('2'), average_purchase_price=D('.46'))]
    assert queries.average_purchase_price(conn, 't', remaining=True) == D('.50')
    assert len(queries.closed(conn)) == 1
    bad = trade('SELL', 'bad', '1', '.60')
    bad.fills.append(dict(trade_id='excess', shares=D('2'), execution_price=D('.6'), executed_at=NOW))
    with pytest.raises(ValueError):
        store.save_fills(conn, bad)
    assert queries.holdings(conn)[0]['shares'] == D('2')
    with pytest.raises(ValueError):
        store.save_fills(conn, trade('SELL', 'cross', '1', '.6', token='other'))
    store.save_fills(conn, trade('SELL', 's2', '2', '.7'))
    assert queries.holdings(conn) == []
    assert len(queries.closed(conn)) == 2


def test_cash_period_boundaries_and_runtime_recovery(tmp_path):
    conn = store.connect(tmp_path / 'history.db')
    buy = trade()
    store.save_fills(conn, buy)
    store.save_fills(conn, trade(order='o2', shares='3', price='.5', when=NOW+timedelta(seconds=1)))
    store.save_fills(conn, trade('SELL', 's1', '2', '.6', when=NOW+timedelta(seconds=2)))
    assert queries.cash_pnl(conn, NOW, NOW+timedelta(seconds=3)) == D('-1.1')
    assert queries.cash_pnl(conn, NOW, NOW+timedelta(seconds=2)) == D('-2.3')
    assert queries.cash_pnl(conn, NOW+timedelta(seconds=2), NOW+timedelta(seconds=3)) == D('1.2')
    assert queries.weekly_loss(conn, NOW, NOW+timedelta(seconds=3)) == D('1.1')
    pending = trade(order='pending', token='other')
    pending.phase = 'pending'
    store.save_attempt(conn, pending)
    store.set_state(conn, 'settings', {'stake': D('1.23456789')})
    assert store.get_state(conn, 'settings')['stake'] == D('1.23456789')
    assert store.load_attempts(conn)[0]['fills'][0]['executed_at'] == NOW
    assert store.load_attempts(conn)[0]['phase'] == 'pending'
    pending.phase = 'confirmed'
    store.save_fills(conn, pending)
    assert pending.phase == 'recorded'
    assert store.load_attempts(conn) == []
    assert queries.holdings(conn, 'other')[0]['shares'] == D('2')
    with pytest.raises(ValueError):
        store.save_fills(conn, trade(when=NOW.replace(tzinfo=None)))

def test_dictionary_example_and_later_object_mutation_leave_purchase_facts(tmp_path):
    conn=store.connect(tmp_path/'dictionary.db')
    original=trade();store.save_fills(conn,original)
    store.save_fills(conn,trade(order='o2',shares='3',price='.5',when=NOW+timedelta(seconds=1)))
    store.save_fills(conn,trade('SELL','s1','2','.6',when=NOW+timedelta(seconds=2)))
    original.fills[0]['shares']=D('999');original.direction='SELL'
    assert queries.holdings(conn)[0]['shares']==D('3')
    assert queries.average_purchase_price(conn,'t')==D('.46')
    assert queries.average_purchase_price(conn,'t',remaining=True)==D('.5')
    assert queries.cash_pnl(conn,NOW,NOW+timedelta(seconds=3))==D('-1.1')
    assert queries.purchase_lots(conn,'t')[0]['shares']==D('2')


def test_cooldown_lifecycle_and_sell_fill_recording(tmp_path):
    conn = store.connect(tmp_path / 'cooldown.db')
    now = datetime(2026, 10, 10, 10, 0, 0, tzinfo=timezone.utc)
    assert not store.is_cooling_down(conn, 'tok-cool', now)
    store.set_cooldown(conn, 'tok-cool', now + timedelta(hours=12))
    assert store.is_cooling_down(conn, 'tok-cool', now)
    assert store.is_cooling_down(conn, 'tok-cool', now + timedelta(hours=6))
    assert not store.is_cooling_down(conn, 'tok-cool', now + timedelta(hours=13))
    store.clear_cooldown(conn, 'tok-cool')
    assert not store.is_cooling_down(conn, 'tok-cool', now)

    buy = trade(order='b1', shares='5', price='.50', token='tok-cool', when=now)
    store.save_fills(conn, buy)
    sell = trade(direction='SELL', order='s1', shares='5', price='.40', token='tok-cool', when=now+timedelta(minutes=5))
    store.save_fills(conn, sell)
    assert store.is_cooling_down(conn, 'tok-cool', now + timedelta(minutes=6))


def test_record_exit_fills_closes_lots_fifo_once(tmp_path):
    from datetime import datetime, timezone
    from decimal import Decimal as D
    import engine, queries, store
    conn = store.connect(tmp_path / "exit_fills.sqlite")
    now = datetime(2026, 11, 10, tzinfo=timezone.utc)
    for i, (sh, px) in enumerate((("3", "0.20"), ("4", "0.50"))):
        store.save_fills(conn, engine.Trade(token_id="t", question="Q", option="Yes", direction="BUY", order_id=f"o{i}",
                         phase="confirmed", fills=[{"trade_id": f"f{i}", "shares": D(sh), "execution_price": D(px),
                                                    "executed_at": now}]))
    assert store.record_exit_fills(conn, "t", D("5"), D("1"), now.isoformat(), "settle") == D("5")
    assert store.record_exit_fills(conn, "t", D("5"), D("1"), now.isoformat(), "settle") == D("0")
    assert store.record_exit_fills(conn, "t", D("5"), D("1"), now.isoformat(), "settle2") == D("2")
    conn.commit()
    assert queries.holdings(conn, "t") == []


def test_save_fills_keeps_a_sold_onchain_lot_and_still_records_the_new_buy(tmp_path):
    """Replacing a sold onchain placeholder used to raise FOREIGN KEY and stick the BUY interlock."""
    conn = store.connect(tmp_path / 'onchain.db')
    onchain_id = 'onchain:t'
    conn.execute('INSERT INTO buy_fills VALUES (?,?,?,?,?,?,?,?)',
                 (onchain_id, 't', 'Yes', '5', '0.005', None, None, NOW.isoformat()))
    conn.execute('INSERT INTO sell_fills VALUES (?,?,?,?,?,?)',
                 ('sell-onchain', onchain_id, 't', '5', '0.004', NOW.isoformat()))
    conn.commit()
    official = trade(order='o-real', shares='5', price='.002', token='t', when=NOW + timedelta(days=3))
    store.save_fills(conn, official)
    assert official.phase == 'recorded'
    rows = {r[0]: r for r in conn.execute('SELECT buy_fill_id, shares, execution_price FROM buy_fills')}
    assert onchain_id in rows  # must stay: sell_fills still points at it
    assert 'o-real:f' in rows
    assert rows['o-real:f'][1:] == ('5', '0.002')
    held = queries.holdings(conn)
    assert held[0]['token_id'] == 't' and held[0]['shares'] == D('5')
    assert queries.average_purchase_price(conn, 't', remaining=True) == D('.002')


def test_save_fills_still_replaces_an_unsold_onchain_placeholder(tmp_path):
    conn = store.connect(tmp_path / 'onchain_open.db')
    conn.execute('INSERT INTO buy_fills VALUES (?,?,?,?,?,?,?,?)',
                 ('onchain:t', 't', 'Yes', '5', '0.50', None, None, NOW.isoformat()))
    conn.commit()
    official = trade(order='o-real', shares='5', price='.40', token='t')
    store.save_fills(conn, official)
    ids = [r[0] for r in conn.execute('SELECT buy_fill_id FROM buy_fills')]
    assert ids == ['o-real:f']
    assert queries.holdings(conn)[0]['shares'] == D('5')


def test_load_attempts_decodes_only_open_attempts_in_key_order(tmp_path):
    from decimal import Decimal as Dec
    import engine
    conn = store.connect(tmp_path / 'open.sqlite')
    phases = ['recorded', 'pending', 'expired', 'uncertain', 'blocked', 'submitting', 'failed']
    for i, phase in enumerate(phases):
        store.save_attempt(conn, engine.Trade(f'tok{i}', budget=Dec('2'), phase=phase, attempt_id=f'{i:02d}'))
    store.set_state(conn, 'attemptx', {'phase': 'pending'})   # not an attempt key
    open_ = store.load_attempts(conn)
    assert [(a['attempt_id'], a['phase']) for a in open_] == [('01', 'pending'), ('03', 'uncertain'), ('05', 'submitting')]
    assert open_[0]['budget'] == Dec('2')


def test_accounting_reads_are_a_constant_number_of_queries(tmp_path):
    """holdings / sleeve_headroom read each table once, not once per token or lot (each
    sqlite call is a GIL hand-off the copy lane pays while the router thread runs)."""
    from datetime import datetime, timezone
    from decimal import Decimal as Dec
    import engine, queries
    conn = store.connect(tmp_path / 'acct.sqlite')
    now = datetime(2026, 11, 1, tzinfo=timezone.utc)
    for i in range(30):
        store.save_fills(conn, engine.Trade(f't{i}', direction='BUY', order_id=f'b{i}', phase='confirmed',
                                            fills=[dict(trade_id=f'f{i}', shares=Dec('5'), execution_price=Dec('0.4'), executed_at=now)]))
    calls = []
    conn.set_trace_callback(calls.append)
    assert len(queries.holdings(conn)) == 30
    queries.sleeve_headroom(conn, Dec('100'), Dec('0.5'), copy_sleeve=True)
    assert len(calls) <= 6


def test_open_only_lots_keep_exact_holdings_and_averages(tmp_path):
    from datetime import datetime, timezone
    from decimal import Decimal as Dec
    import engine, queries
    conn = store.connect(tmp_path / 'open_lots.sqlite')
    now = datetime(2026, 11, 1, tzinfo=timezone.utc)

    def buy(token, oid, shares, price):
        store.save_fills(conn, engine.Trade(token, direction='BUY', order_id=oid, phase='confirmed',
                                            fills=[dict(trade_id=oid, shares=Dec(shares), execution_price=Dec(price), executed_at=now)]))

    buy('gone', 'g1', '5', '0.40')
    buy('part', 'p1', '5', '0.20')
    buy('part', 'p2', '3.000001', '0.60')
    with conn:
        store.record_exit_fills(conn, 'gone', Dec('5'), Dec('0.5'), now.isoformat(), 'x')
        store.record_exit_fills(conn, 'part', Dec('5'), Dec('0.5'), now.isoformat(), 'x')   # p1 closed, p2 open
    held = queries.holdings(conn)
    assert [h['token_id'] for h in held] == ['part'] and held[0]['shares'] == Dec('3.000001')
    # The average still weighs every lot of a held token, closed ones included.
    assert held[0]['average_purchase_price'] == (Dec('5') * Dec('0.20') + Dec('3.000001') * Dec('0.60')) / Dec('8.000001')
    assert held == queries.holdings(conn, 'part')
    assert queries.sleeve_headroom(conn, Dec('10'), Dec('1'), copy_sleeve=False) == Dec('10')
    assert len(queries.closed(conn)) == 2
