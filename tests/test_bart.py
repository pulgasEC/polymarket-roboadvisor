import unittest
from datetime import datetime, timedelta, timezone
from bart import load_weights, predict

class BartTests(unittest.TestCase):
    def test_reuses_native_four_option_distribution(self):
        now = datetime(2026, 10, 1, tzinfo=timezone.utc)
        market = dict(outcomes=[dict(token_id=str(i), price=p) for i,p in enumerate([.4,.3,.2,.1])], category='politics', volume=20000, end_time=now+timedelta(hours=24), updated_at=now)
        probabilities = predict(market, load_weights('weights/multinomial_bart.json'))
        self.assertAlmostEqual(probabilities[0], .35730, places=5)
        self.assertAlmostEqual(sum(probabilities), 1)

if __name__ == '__main__': unittest.main()

def test_missing_and_invalid_model_do_not_fall_back(tmp_path):
    import json,pytest
    with pytest.raises(FileNotFoundError):
        load_weights(tmp_path/'missing.json')
    path=tmp_path/'wrong.json';path.write_text(json.dumps({'feature_names':[],'stumps':[]}))
    with pytest.raises(ValueError):
        load_weights(path)


def test_recursive_tree_and_legacy_stumps_share_the_same_scoring_seam():
    now=datetime(2026,10,1,tzinfo=timezone.utc)
    market=dict(outcomes=[dict(token_id='a',price=.4),dict(token_id='b',price=.6)],category='politics',volume=0,end_time=now,updated_at=now)
    legacy={'stumps':[dict(feature_idx=0,threshold=.5,mu_left=.2,mu_right=-.2)]}
    recursive={'trees':[dict(feature_idx=0,threshold=.5,left=dict(mu=.2),right=dict(mu=-.2))]}
    assert predict(market,legacy)==predict(market,recursive)
    assert predict(market,legacy)[0] > .4

def test_model_rejects_naive_clock_and_nonfinite_features():
    import pytest
    now=datetime(2026,10,1)
    market=dict(outcomes=[dict(token_id='a',price=.4)],category='politics',volume=0,end_time=now,updated_at=now)
    with pytest.raises(ValueError):
        predict(market,{'stumps':[]})
    now=now.replace(tzinfo=timezone.utc);market.update(updated_at=now,end_time=now,volume=float('nan'))
    with pytest.raises(ValueError):
        predict(market,{'stumps':[]})
