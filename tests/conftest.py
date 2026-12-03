"""Validate actual producer outputs across every existing integration test."""
from functools import wraps
import pytest
import discovery
import venue
import queries
import store
from scripts.contract_data import validate


@pytest.fixture(autouse=True)
def enforce_boundary_shapes(monkeypatch):
    def wrap(module, name, shape, many=False, nullable=False):
        original = getattr(module, name)
        @wraps(original)
        def checked(*args, **kwargs):
            result = original(*args, **kwargs)
            if nullable and result is None:
                return result
            if many:
                if type(result) is not list:
                    raise ValueError(f'{name}: expected list')
                for item in result:
                    validate(shape, item)
            else:
                validate(shape, result)
            if module is venue and name == 'submit':
                order = {k: v for k, v in kwargs.items() if k != 'book'}  # book: reused quote, not sent
                kind = 'limit_buy_order' if order.get('order_type') == 'GTD' else 'buy_order' if order['side'] == 'BUY' else 'sell_order'
                validate(kind, order)
            return result
        monkeypatch.setattr(module, name, checked)
    wrap(discovery, 'discover', 'market', many=True)
    wrap(venue, 'quote', 'quote')
    wrap(venue, 'submit', 'submission')
    wrap(venue, 'attempt_result', 'settlement')
    wrap(queries, 'holdings', 'holding', many=True)
    wrap(queries, 'purchase_lots', 'purchase_lot', many=True)
    wrap(queries, 'closed', 'purchase_lot', many=True)

    save_fills = store.save_fills
    def checked_fills(conn, trade):
        if trade.phase == 'confirmed':
            for fill in trade.fills:
                validate('fill', fill)
        return save_fills(conn, trade)
    monkeypatch.setattr(store, 'save_fills', checked_fills)


@pytest.fixture(autouse=True)
def isolate_copy_selection_files(monkeypatch, tmp_path):
    """Selection cache and wallet history default to ~/Library; tests must never write there."""
    try:
        from copytrade import tracker
    except ImportError:  # contract-only test copies do not ship the copy lane
        return
    monkeypatch.setitem(tracker.SELECTION_DEFAULTS, 'cache_path', str(tmp_path / 'whale_selection.json'))
    monkeypatch.setitem(tracker.SELECTION_DEFAULTS, 'history_db_path', str(tmp_path / 'wallet_history.sqlite'))

    def no_network(*args, **kwargs):  # the maker-share chain scan defaults to public RPC
        raise RuntimeError('network disabled in tests')
    monkeypatch.setattr(tracker, 'rpc_call', no_network)
    monkeypatch.setattr(tracker, 'wallet_group_positions', lambda *a, **k: None)  # two-sided guard: unknown
    from copytrade import executor
    executor._MARKET_GROUPS.clear()
    executor._WALLET_BUYS.clear()
    executor._PREFETCH.clear()
    executor._PREFETCH_QUOTES.clear()
    executor.GUARD_SKIPS.clear()
