"""V2 BART mathematics, without runtime imports or implicit fallback weights."""
import json
import math
from pathlib import Path

FEATURE_NAMES = ['implied_price', 'hours_to_end', 'n_outcomes', 'outcome_idx_norm', 'is_sports', 'is_crypto', 'is_politics', 'is_weather', 'log_volume']


def load_weights(path):
    weights = json.loads(Path(path).read_text())
    nodes = weights.get('stumps', weights.get('trees'))
    if weights.get('feature_names') != FEATURE_NAMES or not isinstance(nodes, list) or not nodes:
        raise ValueError('Unavailable or incompatible BART weights')
    def validate(node):
        if not isinstance(node, dict):
            raise ValueError('Invalid BART node')
        for key in ('threshold', 'mu', 'mu_left', 'mu_right'):
            if key in node and not math.isfinite(float(node[key])):
                raise ValueError('Nonfinite BART weight')
        index = node.get('feature_idx')
        if index is not None and (type(index) is not int or not 0 <= index < 9):
            raise ValueError('Invalid BART feature')
        if 'mu_left' in node:
            if index is None or not {'threshold', 'mu_right'} <= node.keys():
                raise ValueError('Invalid BART stump')
        elif 'left' in node or 'right' in node:
            if index is None or not {'left', 'right', 'threshold'} <= node.keys():
                raise ValueError('Invalid BART tree')
            validate(node['left']); validate(node['right'])
        elif 'mu' not in node:
            raise ValueError('Missing BART leaf value')
    for node in nodes:
        validate(node)
    return weights


def predict(market, weights, now=None):
    outcomes = market['outcomes']
    if not outcomes:
        return []
    clock = now or market['updated_at']
    if any(value.tzinfo is None or value.utcoffset() is None for value in (clock,market['end_time'])):
        raise ValueError('BART snapshot timestamps must be aware')
    if not math.isfinite(float(market['volume'])) or any(not math.isfinite(float(o['price'])) for o in outcomes):
        raise ValueError('Nonfinite BART features')
    hours = max(0, min(168, (market['end_time'] - clock).total_seconds()/3600))
    category = market['category'].lower()
    def value(node, features):
        if 'mu_left' in node:
            return float(node['mu_left'] if features[node['feature_idx']] <= node['threshold'] else node['mu_right'])
        if 'left' not in node:
            return float(node['mu'])
        return value(node['left'] if features[node['feature_idx']] <= node['threshold'] else node['right'], features)
    logits = []
    for i, outcome in enumerate(outcomes):
        price = float(outcome['price'])
        features = [min(.99, max(.01, price)), hours, len(outcomes), i/len(outcomes), *(float(category == c) for c in ('sports', 'crypto', 'politics', 'weather')), math.log1p(max(0, float(market['volume'])))]
        logits.append(math.log(min(.999999, max(.000001, price))) + sum(value(node, features) for node in weights.get('stumps', weights.get('trees', []))))
    exponents = [math.exp(logit-max(logits)) for logit in logits]
    return [value/sum(exponents) for value in exponents]
