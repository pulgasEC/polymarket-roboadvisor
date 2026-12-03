from datetime import datetime, timezone
from decimal import Decimal
import pytest
from scripts.contract_data import SCHEMA, validate


def example(kind):
    if '|' in kind:
        return example(kind.split('|')[0])
    if kind in SCHEMA['shapes']:
        return {key: example(t) for key, t in SCHEMA['shapes'][kind].items()}
    if kind.startswith('list['):
        return [example(kind[5:-1])]
    if kind.startswith('literal:'):
        return kind[8:]
    return {'str': 'token', 'bool': True, 'int': 1, 'Decimal': Decimal('.5'),
            'decimal_text': '.5', 'datetime': datetime(2026, 10, 1, tzinfo=timezone.utc), 'None': None}[kind]


@pytest.mark.parametrize('shape', SCHEMA['shapes'])
def test_every_boundary_rejects_added_missing_and_wrong_type_fields(shape):
    record = example(shape)
    validate(shape, record)
    with pytest.raises(ValueError):
        validate(shape, {**record, 'unexpected_field': 1})
    for field in record:
        with pytest.raises(ValueError):
            validate(shape, {k: v for k, v in record.items() if k != field})
        with pytest.raises(ValueError):
            validate(shape, {**record, field: object()})


@pytest.mark.parametrize('invalid', [Decimal('NaN'), Decimal('Infinity'), 0.5, '.5'])
def test_decimal_contract_is_finite_exact_arithmetic(invalid):
    record = example('fill')
    with pytest.raises(ValueError):
        validate('fill', {**record, 'shares': invalid})


def test_timestamps_require_timezone():
    with pytest.raises(ValueError):
        validate('fill', {**example('fill'), 'executed_at': datetime(2026, 10, 1)})


def test_exit_formula_and_validity_over_decimal_grid():
    """Independent arithmetic oracle: 29,403 exact Decimal entry/probability/tick cases."""
    from engine import Trade, calculate_exits, _floor_price, stop_price_below_bid
    for tick in map(Decimal, ('.01', '.005', '.001')):
        floor = lambda x, t=tick: _floor_price(x, t)
        for e_int in range(1, 100):
            entry = Decimal(e_int) / 100
            odds_entry = entry / (Decimal('1') - entry)
            odds_entry_sq = odds_entry * odds_entry
            for p_int in range(1, 100):
                probability = Decimal(p_int) / 100
                odds_model = probability / (Decimal('1') - probability)
                odds_sl = odds_entry_sq / odds_model
                raw_sl = odds_sl / (Decimal('1') + odds_sl)
                bid = Decimal('.2')
                trade = Trade('token', ask=entry, bid=bid, tick=tick, probability=probability)
                calculate_exits(trade)
                expected_sl = stop_price_below_bid(bid, entry, tick, floor(raw_sl))
                assert trade.sl_price == expected_sl
                assert trade.tp_price == floor(probability)
                assert trade.price_bound == floor(entry)
                valid = expected_sl is not None and 0 < expected_sl < entry < floor(probability) < 1 and floor(entry) > 0
                assert (trade.phase != 'invalid') == valid
