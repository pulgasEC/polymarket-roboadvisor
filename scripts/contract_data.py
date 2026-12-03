"""Exact boundary validation against the frozen dictionary; used by contract tests."""
import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path

SCHEMA = json.loads((Path(__file__).resolve().parents[1] / 'contracts.json').read_text())


def validate_type(kind, value, path):
    if '|' in kind:
        for choice in kind.split('|'):
            try:
                validate_type(choice, value, path)
                return
            except ValueError:
                pass
        raise ValueError(f'{path}: expected {kind}')
    if kind.startswith('list['):
        if type(value) is not list:
            raise ValueError(f'{path}: expected list')
        for index, item in enumerate(value):
            validate_type(kind[5:-1], item, f'{path}[{index}]')
        return
    if kind in SCHEMA['shapes']:
        validate(kind, value, path)
        return
    valid = False
    if kind.startswith('literal:'):
        valid = value == kind[8:] and type(value) is str
    elif kind == 'None':
        valid = value is None
    elif kind == 'Decimal':
        valid = isinstance(value, Decimal) and value.is_finite()
    elif kind == 'decimal_text':
        try:
            valid = type(value) is str and Decimal(value).is_finite()
        except ArithmeticError:
            valid = False
    elif kind == 'datetime':
        valid = isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None
    elif kind in ('str', 'bool', 'int'):
        valid = type(value) is {'str': str, 'bool': bool, 'int': int}[kind]
    if not valid:
        raise ValueError(f'{path}: expected {kind}, got {type(value).__name__}')


def validate(shape, value, path=None):
    path = path or shape
    expected = SCHEMA['shapes'][shape]
    if type(value) is not dict or set(value) != set(expected):
        raise ValueError(f'{path}: expected exactly {list(expected)}')
    for field, kind in expected.items():
        validate_type(kind, value[field], f'{path}.{field}')
    return value
