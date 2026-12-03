from datetime import datetime, timezone
from decimal import Decimal as D
from types import SimpleNamespace as N
import discovery


def test_discovery_preserves_each_native_binary_market_and_book_facts():
    now=datetime(2026,10,1,tzinfo=timezone.utc)
    def market(question, token):
        return N(question=question,category='politics',state=N(active=True,closed=False,accepting_orders=True,end_date=now),metrics=N(volume=D('50')),outcomes=N(yes=N(token_id=token,label='Yes',price=D('.6')),no=N(token_id=token+'n',label='No',price=D('.4'))))
    client=N(list_markets=lambda **kw:N(iter_items=lambda:iter([market('A wins?', 'a'),market('B wins?', 'b')])),get_order_book=lambda **kw:N(asset_id=kw['token_id'],bids=[N(price=D('.4'),size=D('10'))],asks=[N(price=D('.5'),size=D('10'))],tick_size=D('.01'),min_order_size=D('5')))
    result=discovery.discover(client,now=now)
    assert len(result)==2 and result[0]['question']=='A wins?'
    assert [o['option'] for o in result[0]['outcomes']]==['Yes','No']
    assert result[1]['outcomes'][0]['token_id']=='b'
    assert result[0]['outcomes'][0]['ask']==D('.5')


def test_category_is_preserved_from_official_tags_when_category_missing():
    now=datetime(2026,10,1,tzinfo=timezone.utc)
    market=N(question='A wins?',category=None,tags=[N(slug='sports',label='Sports')],events=[],state=N(active=True,closed=False,accepting_orders=True,end_date=now),metrics=N(volume=D('50')),outcomes=N(yes=N(token_id='a',label='A',price=D('.6')),no=N(token_id='b',label='B',price=D('.4'))))
    client=N(list_markets=lambda **kw:N(iter_items=lambda:iter([market])),get_order_book=lambda **kw:N(asset_id=kw['token_id'],bids=[],asks=[],tick_size=D('.01'),min_order_size=D('5')))
    assert discovery.discover(client,now=now)[0]['category']=='sports'
    market.tags=[]
    res = discovery.discover(client,now=now)
    assert len(res) == 1 and res[0]['category'] == 'general'


def test_holding_market_is_fetched_outside_limited_candidate_page():
    now=datetime(2026,10,1,tzinfo=timezone.utc)
    def market(token):
        return N(question=token,category='politics',state=N(active=True,closed=False,accepting_orders=True,end_date=now),metrics=N(volume=D('50')),outcomes=N(yes=N(token_id=token,label='Yes',price=D('.6')),no=N(token_id=token+'n',label='No',price=D('.4'))))
    calls=[]
    def markets(**kw):
        calls.append(kw)
        return N(iter_items=lambda:iter([market('held')] if 'clob_token_ids' in kw else [market('candidate')]))
    client=N(list_markets=markets,get_order_book=lambda **kw:N(asset_id=kw['token_id'],bids=[],asks=[],tick_size=D('.01'),min_order_size=D('5')))
    result=discovery.discover(client,limit=1,now=now,holding_tokens=['held'])
    assert [m['question'] for m in result]==['held','candidate']
    assert dict(clob_token_ids=['held'],include_tag=True) in calls  # its own request (streams are read in parallel)


def test_discovery_supports_non_legacy_category_tags():
    now = datetime(2026, 10, 1, tzinfo=timezone.utc)
    market = N(
        question='Fed cut rates?',
        category=None,
        tags=[N(slug='finance', label='Finance')],
        events=[],
        state=N(active=True, closed=False, accepting_orders=True, end_date=now),
        metrics=N(volume=D('1000')),
        outcomes=N(yes=N(token_id='a', label='Yes', price=D('.55')), no=N(token_id='b', label='No', price=D('.45'))),
    )
    client = N(
        list_markets=lambda **kw: N(iter_items=lambda: iter([market])),
        get_order_book=lambda **kw: N(asset_id=kw['token_id'], bids=[], asks=[], tick_size=D('.01'), min_order_size=D('5')),
    )
    res = discovery.discover(client, now=now)
    assert len(res) == 1
    assert res[0]['category'] == 'finance'


def test_discovery_supports_multicandidate_outcomes():
    now = datetime(2026, 10, 1, tzinfo=timezone.utc)
    market = N(
        question='Who wins?',
        category='politics',
        events=[],
        state=N(active=True, closed=False, accepting_orders=True, end_date=now),
        metrics=N(volume=D('5000')),
        outcomes=[
            N(token_id='t1', label='Candidate A', price=D('.50')),
            N(token_id='t2', label='Candidate B', price=D('.30')),
            N(token_id='t3', label='Candidate C', price=D('.20')),
        ],
    )
    client = N(
        list_markets=lambda **kw: N(iter_items=lambda: iter([market])),
        get_order_book=lambda **kw: N(asset_id=kw['token_id'], bids=[], asks=[], tick_size=D('.01'), min_order_size=D('5')),
    )
    res = discovery.discover(client, now=now)
    assert len(res) == 1
    assert len(res[0]['outcomes']) == 3
    assert [o['option'] for o in res[0]['outcomes']] == ['Candidate A', 'Candidate B', 'Candidate C']


def test_a_failed_request_costs_only_its_stream_or_market_not_the_whole_pass():
    import pytest
    now=datetime(2026,10,1,tzinfo=timezone.utc)
    def market(token):
        return N(question=token,category='politics',state=N(active=True,closed=False,accepting_orders=True,end_date=now),metrics=N(volume=D('50')),outcomes=N(yes=N(token_id=token,label='Yes',price=D('.6')),no=N(token_id=token+'n',label='No',price=D('.4'))))
    def broken_pages(first):
        yield market(first)
        raise ConnectionError('Server disconnected')  # the next page request fails
    def markets(**kw):
        return N(iter_items=lambda:broken_pages('held') if 'clob_token_ids' in kw else iter([market('ok'), market('nobook')]))
    def book(**kw):
        if kw['token_id'].startswith('nobook'):
            raise ConnectionError('Server disconnected')
        return N(asset_id=kw['token_id'],bids=[],asks=[],tick_size=D('.01'),min_order_size=D('5'))
    client=N(list_markets=markets,get_order_book=book)
    assert [m['question'] for m in discovery.discover(client,limit=5,now=now,holding_tokens=['held'])]==['held','ok']
    dead=N(list_markets=lambda **kw:(_ for _ in ()).throw(ConnectionError('offline')),get_order_book=book)
    with pytest.raises(ConnectionError):  # nothing found and something failed: still reported as unavailable
        discovery.discover(dead,now=now)


def test_discovery_reads_all_books_in_one_batch_request():
    now=datetime(2026,10,1,tzinfo=timezone.utc)
    def market(token):
        return N(question=token,category='politics',state=N(active=True,closed=False,accepting_orders=True,end_date=now),metrics=N(volume=D('50')),outcomes=N(yes=N(token_id=token,label='Yes',price=D('.6')),no=N(token_id=token+'n',label='No',price=D('.4'))))
    batches=[]
    def books(token_ids):
        batches.append(list(token_ids))
        return tuple(N(asset_id=t,bids=[N(price=D('.4'),size=D('5'))],asks=[N(price=D('.45'),size=D('5'))],tick_size=D('.01'),min_order_size=D('5')) for t in token_ids)
    client=N(list_markets=lambda **kw:N(iter_items=lambda:iter([market(f'm{i}') for i in range(5)])),
             get_order_books=books,get_order_book=lambda **kw:(_ for _ in ()).throw(AssertionError('no single reads')))
    result=discovery.discover(client,limit=5,now=now)
    assert [m['question'] for m in result]==[f'm{i}' for i in range(5)]
    assert len(batches)==1 and len(batches[0])==10
    assert result[0]['outcomes'][0]['bid']==D('.4') and result[0]['outcomes'][0]['ask']==D('.45')
