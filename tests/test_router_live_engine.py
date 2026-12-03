"""Tests for live engine router integration and scoring options."""

from decimal import Decimal
from pathlib import Path

import main


def test_main_offline_supports_all_scoring_options(tmp_path):
    db_path = str(tmp_path / "offline.sqlite")

    for scorer in ["blend", "router", "bart"]:
        code = main.main(
            [
                "--amount-per-buy", "10",
                "--weekly-loss-limit", "100",
                "--database", db_path,
                "--scorer", scorer,
            ]
        )
        assert code == 0


def test_make_scorer_returns_valid_distribution():
    from bart import load_weights

    weights = load_weights(Path("weights/multinomial_bart.json"))
    router_weights = Path("weights/hierarchical_router.joblib")

    from datetime import datetime, timezone, timedelta
    now_utc = datetime(2026, 10, 6, 12, 0, 0, tzinfo=timezone.utc)

    market = {
        "question": "Will BTC reach $100k?",
        "category": "Crypto",
        "volume": Decimal("50000"),
        "updated_at": now_utc,
        "end_time": now_utc + timedelta(days=30),
        "outcomes": [
            {"token_id": "tok-yes", "option": "Yes", "price": Decimal("0.55")},
            {"token_id": "tok-no", "option": "No", "price": Decimal("0.45")},
        ],
    }

    # Test blend scorer
    blend_fn = main._make_scorer("blend", weights, router_weights)
    probs = blend_fn(market)
    assert len(probs) == 2
    assert abs(sum(probs) - 1.0) < 1e-4
    assert all(0 < p < 1 for p in probs)

    # Test router scorer
    router_fn = main._make_scorer("router", weights, router_weights)
    r_probs = router_fn(market)
    assert len(r_probs) == 2
    assert abs(sum(r_probs) - 1.0) < 1e-4

    # Test bart scorer
    bart_fn = main._make_scorer("bart", weights, router_weights)
    b_probs = bart_fn(market)
    assert len(b_probs) == 2
    assert abs(sum(b_probs) - 1.0) < 1e-4
