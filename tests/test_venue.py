from datetime import datetime, timezone
from decimal import Decimal as D
from types import SimpleNamespace as N
import venue


def test_submit_uses_bounded_fak_and_normalizes_official_response():
    seen = {}
    def place(**kw):
        seen.update(kw)
        return N(ok=True,order_id='o',trade_ids=('t',))
    client=N(create_market_order=lambda **kw:kw,post_order=lambda signed:place(**signed),get_order_book=lambda **kw:N(asset_id='a',bids=[N(price=D('.4'),size=D('10'))],asks=[N(price=D('.5'),size=D('10'))],tick_size=D('.01'),min_order_size=D('5')))
    assert venue.submit(client,token_id='a',side='BUY',amount='5',max_price='.5',max_spend='5',order_type='FAK') == dict(ok=True,order_id='o',trade_ids=['t'])
    assert seen['max_price'] == '.5' and seen['order_type']=='FAK'


def test_confirmation_maps_maker_token_side_price_and_partial_fak():
    now=datetime(2026,10,1,tzinfo=timezone.utc)
    maker=N(order_id='o',asset_id='no',side='BUY',price=D('.3'),matched_amount=D('4'))
    raw=N(id='t',taker_order_id='other',asset_id='yes',side='BUY',price=D('.7'),size=D('9'),status='CONFIRMED',matched_at=now,maker_orders=[maker])
    order=N(id='o',status='MATCHED',order_type='FAK',size_matched=D('4'),original_size=D('10'),associate_trades=['t'])
    client=N(get_order=lambda **kw:order,list_account_trades=lambda **kw:N(iter_items=lambda:iter([raw])))
    result=venue.attempt_result(client,'o',['t'])
    assert result['terminal']
    assert result['trades']==[dict(trade_id='t',order_id='o',token_id='no',side='BUY',status='CONFIRMED',shares=D('4'),execution_price=D('.3'),executed_at=now)]


def test_missing_referenced_trade_is_not_zero_fill():
    order=N(id='o',status='CANCELED',order_type='FAK',size_matched=D('4'),original_size=D('10'),associate_trades=['t'])
    client=N(get_order=lambda **kw:order,list_account_trades=lambda **kw:N(iter_items=lambda:iter([])))
    assert venue.attempt_result(client,'o',['t']) == dict(terminal=False,trades=[])


def test_matched_on_chain_pending_never_becomes_confirmed():
    now=datetime(2026,10,1,tzinfo=timezone.utc)
    raw=N(id='t',taker_order_id='o',asset_id='yes',side='BUY',price=D('.5'),size=D('4'),status='MINED',matched_at=now,maker_orders=[])
    order=N(id='o',status='MATCHED',order_type='FAK',size_matched=D('4'),original_size=D('10'),associate_trades=['t'])
    client=N(get_order=lambda **kw:order,list_account_trades=lambda **kw:N(iter_items=lambda:iter([raw])))
    result=venue.attempt_result(client,'o',['t'])
    assert not result['terminal'] and result['trades'][0]['status']=='MINED'


def test_confirmed_taker_facts_and_explicit_zero_cancellation():
    now=datetime(2026,10,1,tzinfo=timezone.utc)
    raw=N(id='t',taker_order_id='o',asset_id='yes',side='SELL',price=D('.6'),size=D('4'),status='CONFIRMED',matched_at=now,maker_orders=[])
    order=N(id='o',status='MATCHED',order_type='FAK',size_matched=D('4'),original_size=D('10'),associate_trades=['t'])
    client=N(get_order=lambda **kw:order,list_account_trades=lambda **kw:N(iter_items=lambda:iter([raw])))
    result=venue.attempt_result(client,'o',['t'])
    assert result['terminal'] and result['trades'][0]['side']=='SELL'
    order.status,order.size_matched,order.associate_trades='CANCELED',D('0'),[]
    assert venue.attempt_result(client,'o',[])==dict(terminal=True,trades=[])


def test_taker_keeps_each_execution_price_instead_of_average():
    now=datetime(2026,10,1,tzinfo=timezone.utc)
    legs=[N(order_id='m1',asset_id='yes',side='SELL',price=D('.4'),matched_amount=D('2')),N(order_id='m2',asset_id='yes',side='SELL',price=D('.6'),matched_amount=D('3'))]
    raw=N(id='t',taker_order_id='o',asset_id='yes',side='BUY',price=D('.52'),size=D('5'),status='CONFIRMED',matched_at=now,maker_orders=legs)
    order=N(id='o',status='MATCHED',order_type='FAK',size_matched=D('5'),original_size=D('10'),associate_trades=['t'])
    client=N(get_order=lambda **kw:order,list_account_trades=lambda **kw:N(iter_items=lambda:iter([raw])))
    result=venue.attempt_result(client,'o',['t'])
    assert result['terminal']
    assert [(r['trade_id'],r['shares'],r['execution_price']) for r in result['trades']]==[('t:m1',D('2'),D('.4')),('t:m2',D('3'),D('.6'))]


def test_quote_rejects_nonfinite_book():
    import pytest
    client=N(get_order_book=lambda **kw:N(asset_id='a',bids=[N(price=D('NaN'),size=D('10'))],asks=[],tick_size=D('.01'),min_order_size=D('5')))
    with pytest.raises(ValueError):
        venue.quote(client,'a')


def test_sell_rounds_down_actual_submitted_shares():
    seen={}
    def place(**kw):
        seen.update(kw)
        return N(ok=True,order_id='o',trade_ids=())
    client=N(create_market_order=lambda **kw:kw,post_order=lambda signed:place(**signed),get_order_book=lambda **kw:N(asset_id='a',bids=[N(price=D('.5'),size=D('10'))],asks=[],tick_size=D('.01'),min_order_size=D('5')))
    venue.submit(client,token_id='a',side='SELL',shares='5.009',min_price='.5',order_type='FAK')
    assert seen['shares']=='5.00'


def test_official_sdk_book_contract_and_stale_snapshot():
    import pytest
    pytest.importorskip('polymarket')
    from polymarket.models.clob.order_book import OrderBook
    book=OrderBook.model_validate(dict(market='condition',asset_id='a',timestamp=str(int(datetime.now(timezone.utc).timestamp()*1000)),bids=[dict(price='.40',size='10')],asks=[dict(price='.50',size='10')],min_order_size='5',tick_size='.01',neg_risk=False,hash='book'))
    client=N(get_order_book=lambda **kw:book)
    assert venue.quote(client,'a')==dict(bid=D('.4'),ask=D('.5'),tick=D('.01'),min_size=D('5'))
    book=book.model_copy(update=dict(timestamp=datetime(2020,1,1,tzinfo=timezone.utc)))
    with pytest.raises(ValueError,match='stale'):
        venue.quote(client,'a')


def test_official_allowance_rejection_posts_only_once():
    import pytest
    pytest.importorskip('polymarket')
    from polymarket.errors import RequestRejectedError, TransportError
    calls=[]
    def post(signed):
        calls.append(signed)
        raise RequestRejectedError('allowance',status=400)
    client=N(create_market_order=lambda **kw:kw,post_order=post,get_order_book=lambda **kw:N(asset_id='a',bids=[],asks=[N(price=D('.5'),size=D('10'))],tick_size=D('.01'),min_order_size=D('5')))
    args=dict(token_id='a',side='BUY',amount='5',max_price='.5',max_spend='5',order_type='FAK')
    assert venue.submit(client,**args)==dict(ok=False,order_id=None,trade_ids=[])
    assert len(calls)==1
    def lost(signed):
        raise TransportError('lost response')
    client.post_order=lost
    with pytest.raises(TransportError):
        venue.submit(client,**args)


def test_complementary_mint_execution_is_priced_from_the_other_token():
    """Live 2026-12-01: our BUY matched a BUY of the other outcome (a mint); it used to stay 'uncertain'."""
    import pytest
    now=datetime(2026,10,1,tzinfo=timezone.utc)
    maker=N(order_id='m',asset_id='no',side='BUY',price=D('.4'),matched_amount=D('5'))
    raw=N(id='t',taker_order_id='o',asset_id='yes',side='BUY',price=D('.6'),size=D('5'),status='CONFIRMED',matched_at=now,maker_orders=[maker])
    order=N(id='o',status='MATCHED',order_type='FAK',size_matched=D('5'),original_size=D('5'),associate_trades=['t'])
    client=N(get_order=lambda **kw:order,list_account_trades=lambda **kw:N(iter_items=lambda:iter([raw])))
    result=venue.attempt_result(client,'o',['t'])
    assert result['terminal'] and [(r['token_id'],r['side'],r['shares'],r['execution_price']) for r in result['trades']]==[('yes','BUY',D('5'),D('.6'))]
    maker.side='SELL'  # a SELL of the other outcome cannot be the other side of our BUY
    with pytest.raises(ValueError,match='complementary'):
        venue.attempt_result(client,'o',['t'])


def test_signing_rejection_never_posts_and_server_failure_remains_uncertain():
    import pytest
    pytest.importorskip('polymarket')
    from polymarket.errors import SigningError, RequestRejectedError
    posted=[]
    def sign(**kw):
        raise SigningError('cancelled')
    client=N(create_market_order=sign,post_order=lambda signed:posted.append(signed),get_order_book=lambda **kw:N(asset_id='a',bids=[],asks=[N(price=D('.5'),size=D('10'))],tick_size=D('.01'),min_order_size=D('5')))
    args=dict(token_id='a',side='BUY',amount='5',max_price='.5',max_spend='5',order_type='FAK')
    assert venue.submit(client,**args)['ok'] is False and posted==[]
    client.create_market_order=lambda **kw:kw
    def server_failure(signed):
        raise RequestRejectedError('unavailable',status=503)
    client.post_order=server_failure
    with pytest.raises(RequestRejectedError):
        venue.submit(client,**args)


def _book(token, bid='.4', ask='.5'):
    return N(asset_id=token, bids=[N(price=D(bid), size=D('10'))], asks=[N(price=D(ask), size=D('10'))],
             tick_size=D('.01'), min_order_size=D('5'))


def test_quotes_batch_books_marks_missing_tokens_without_extra_reads(monkeypatch):
    calls = {'batch': [], 'single': []}
    def get_order_books(token_ids):
        calls['batch'].append(list(token_ids))
        return tuple(_book(t) for t in token_ids if t != 'gone')
    def get_order_book(token_id):
        calls['single'].append(token_id)
        raise RuntimeError('No orderbook exists')
    monkeypatch.setattr(venue, 'BOOKS_PER_REQUEST', 2)
    client = N(get_order_books=get_order_books, get_order_book=get_order_book)
    got = venue.quotes(client, ['a', 'b', 'gone', 'c', 'a'])
    assert set(got) == {'a', 'b', 'gone', 'c'}
    assert got['a'] == dict(bid=D('.4'), ask=D('.5'), tick=D('.01'), min_size=D('5'))
    assert isinstance(got['gone'], venue.NoBook) and isinstance(got['gone'], ValueError)
    assert sorted(map(tuple, calls['batch'])) == [('a', 'b'), ('gone', 'c')] and calls['single'] == []
    def failing_batch(token_ids):
        raise RuntimeError('batch down')
    got = venue.quotes(N(get_order_books=failing_batch, get_order_book=get_order_book), ['x'])
    assert isinstance(got['x'], RuntimeError) and calls['single'] == ['x']  # failed chunk: single reads


def test_quotes_without_batch_endpoint_quotes_each_token_in_parallel():
    import threading
    seen = set()
    def get_order_book(token_id):
        seen.add(threading.get_ident())
        return _book(token_id, bid='.3')
    got = venue.quotes(N(get_order_book=get_order_book), [str(i) for i in range(20)])
    assert len(got) == 20 and all(q['bid'] == D('.3') for q in got.values())
    assert venue.parallel_map(lambda x: 1 / x, [1, 0, 2])[0] == 1.0  # order kept, errors returned
    assert isinstance(venue.parallel_map(lambda x: 1 / x, [1, 0, 2])[1], ZeroDivisionError)
