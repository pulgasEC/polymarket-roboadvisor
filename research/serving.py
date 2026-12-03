"""Serving platform for Hierarchical Router (MoE + Gate 0.55).

Loads pre-trained weights without retraining, analyzes candidate market trades,
evaluates the two-stage decision boundary (MoE routing + classification confidence gating),
and outputs explicit bet/pass recommendations and diagnostics.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

import joblib
import numpy as np
import pandas as pd

from research.router import HierarchicalMoERouter55, ROUTER_FEATURE_NAMES

DEFAULT_WEIGHTS_PATH = Path("weights/hierarchical_router.joblib")
DEFAULT_METADATA_PATH = Path("weights/hierarchical_router_metadata.json")


@dataclass
class TradeAnalysis:
    # Authoritative candidates contract fields (contracts.json tables.candidates)
    token_id: str
    screening_result: str  # Strictly 'pass' or 'fail'
    question: str
    option: str
    reason: str

    # Serving & Execution Diagnostics
    should_bet: bool
    recommended_side: str  # 'YES', 'NO', 'PASS'
    predicted_edge: float  # Expected price movement
    confidence_win_prob: float  # P(Net PnL > 0) from classification meta-labeler
    regime: str  # 'HIGH_LIQUIDITY_BLEND' or 'LOW_LIQUIDITY_BART'
    entry_price: float
    expected_exit_price: float
    feature_values: dict[str, float]
    diagnostics: dict[str, Any]

    def to_candidate_record(self) -> dict[str, str]:
        """Return the exact 5-field dictionary conforming to contracts.json candidates table schema."""
        return {
            "token_id": self.token_id,
            "screening_result": self.screening_result,
            "question": self.question,
            "option": self.option,
            "reason": self.reason,
        }

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def load_router(weights_path: Path | str = DEFAULT_WEIGHTS_PATH) -> HierarchicalMoERouter55:
    """Load serialized router weights without retraining."""
    path = Path(weights_path)
    if not path.exists():
        raise FileNotFoundError(
            f"Weights file not found at {path}. Run 'python -m research.train_router' first to train and export weights."
        )
    model = joblib.load(path)
    if not isinstance(model, HierarchicalMoERouter55):
        raise TypeError(f"Loaded object from {path} is {type(model)}, expected HierarchicalMoERouter55")
    return model


class RouterServing:
    """Serving engine for real-time Polymarket trade candidate analysis."""

    def __init__(
        self,
        weights_path: Path | str = DEFAULT_WEIGHTS_PATH,
        metadata_path: Path | str | None = DEFAULT_METADATA_PATH,
    ) -> None:
        self.weights_path = Path(weights_path)
        self.router = load_router(self.weights_path)
        self.metadata: dict[str, Any] = {}
        if metadata_path is not None and Path(metadata_path).exists():
            try:
                self.metadata = json.loads(Path(metadata_path).read_text(encoding="utf-8"))
            except Exception:
                pass

    def _extract_feature_vector(self, data: dict[str, Any] | pd.Series) -> dict[str, float]:
        """Extract and normalize the 11 frozen flow features with fallback defaults."""
        d = dict(data) if isinstance(data, (dict, pd.Series)) else {}

        # Price extraction
        price = float(d.get("price", d.get("implied_price", d.get("ask", 0.5))))
        price = max(0.01, min(0.99, price))

        # Volume extraction
        log_notional = float(d.get("log_notional", d.get("log_volume", 5.0)))
        if "volume" in d and "log_notional" not in d:
            vol = float(d["volume"])
            log_notional = float(np.log1p(max(0.0, vol)))

        # Flow ratio
        signed_flow_ratio = float(d.get("signed_flow_ratio", 0.0))

        # Intraday momentum & range
        change_1d = float(d.get("change_1d", 0.0))
        range_1d = float(d.get("range_1d", 0.05))

        # Previous anchors
        p_close_prev = float(d.get("p_close_prev", price))
        change_prev_close = float(d.get("change_prev_close", 0.0))
        has_prev_close = float(d.get("has_prev_close", 1.0 if "p_close_prev" in d else 0.0))

        # Trade activity counts
        log_trade_count = float(d.get("log_trade_count", max(1.0, log_notional - 2.0)))
        log_maker_count = float(d.get("log_maker_count", max(0.5, log_notional - 3.0)))
        log_taker_count = float(d.get("log_taker_count", max(0.5, log_notional - 3.0)))

        features = {
            "price": price,
            "p_close_prev": p_close_prev,
            "change_1d": change_1d,
            "range_1d": range_1d,
            "signed_flow_ratio": signed_flow_ratio,
            "log_notional": log_notional,
            "log_trade_count": log_trade_count,
            "log_maker_count": log_maker_count,
            "log_taker_count": log_taker_count,
            "change_prev_close": change_prev_close,
            "has_prev_close": has_prev_close,
        }
        return features

    def analyze_trade(self, input_data: dict[str, Any] | pd.Series) -> TradeAnalysis:
        """Evaluate a trade candidate against the two-stage hierarchical decision boundary."""
        feats = self._extract_feature_vector(input_data)
        df_feats = pd.DataFrame([feats], columns=ROUTER_FEATURE_NAMES)

        # 1. Regime routing
        is_high_liq = feats["log_notional"] > self.router.med_notional_
        regime_label = "HIGH_LIQUIDITY_BLEND" if is_high_liq else "LOW_LIQUIDITY_BART"

        # 2. Raw expected price change and classification confidence
        routed_preds, probs, approved_mask = self.router.predict_routed_signals(df_feats)
        raw_pred = float(routed_preds[0])
        win_prob = float(probs[0])
        model_approved = bool(approved_mask[0])

        price = feats["price"]
        # Extract metadata for candidates contract table
        d_raw = dict(input_data) if isinstance(input_data, (dict, pd.Series)) else {}
        side = "YES" if raw_pred > 0 else "NO"
        side_entry = price if side == "YES" else 1.0 - price
        exit_yes = min(0.99, max(0.01, price + raw_pred))
        expected_exit = exit_yes if side == "YES" else 1.0 - exit_yes

        token_id = str(d_raw.get("token_id", d_raw.get("market_slug", "unknown_token")))
        question = str(d_raw.get("question", ""))
        option = str(d_raw.get("option", "YES" if side == "YES" else "NO"))

        # 3. Liquidity and contract constraints
        liquid_price = 0.001 <= side_entry <= 0.999
        edge_pass = abs(raw_pred) >= self.router.threshold
        gate_pass = win_prob >= self.router.confidence_gate
        should_bet = model_approved and liquid_price
        screening_result = "pass" if should_bet else "fail"

        recommended_side = side if should_bet else "PASS"

        # 4. Formulate transparent decision reason conforming to engine quote & score summary
        model_prob = min(0.99, max(0.01, price + raw_pred))
        if should_bet:
            reason = (
                f"Model probability {model_prob:.0%}; available purchase price {price:.0%}. "
                f"Approved {side} entry (edge {raw_pred:+.1%}, win probability {win_prob:.1%} >= {self.router.confidence_gate:.1%} gate) in {regime_label} regime."
            )
        elif not edge_pass:
            reason = (
                f"Model probability {model_prob:.0%}; available purchase price {price:.0%}. "
                f"Pass: Predicted edge {raw_pred:+.1%} below minimum threshold {self.router.threshold:.1%}."
            )
        elif not gate_pass:
            reason = (
                f"Model probability {model_prob:.0%}; available purchase price {price:.0%}. "
                f"Pass: Filtered by decision boundary (win probability {win_prob:.1%} < gate {self.router.confidence_gate:.1%})."
            )
        else:
            reason = (
                f"Model probability {model_prob:.0%}; available purchase price {price:.0%}. "
                f"Pass: Side entry price {side_entry:.1%} outside valid market bounds (0.1%, 99.9%)."
            )

        diagnostics = {
            "raw_prediction": raw_pred,
            "threshold": self.router.threshold,
            "confidence_gate": self.router.confidence_gate,
            "cost_per_side": self.router.cost_per_side,
            "regime_cutoff_median_log_notional": self.router.med_notional_,
            "passes_edge_screen": edge_pass,
            "passes_confidence_gate": gate_pass,
            "passes_price_liquidity": liquid_price,
        }

        return TradeAnalysis(
            token_id=token_id,
            screening_result=screening_result,
            question=question,
            option=option,
            reason=reason,
            should_bet=should_bet,
            recommended_side=recommended_side,
            predicted_edge=raw_pred,
            confidence_win_prob=win_prob,
            regime=regime_label,
            entry_price=side_entry,
            expected_exit_price=expected_exit,
            feature_values=feats,
            diagnostics=diagnostics,
        )

    def analyze_batch(self, batch_df: pd.DataFrame) -> list[TradeAnalysis]:
        """Analyze a collection of trade candidates."""
        return [self.analyze_trade(row) for _, row in batch_df.iterrows()]

    def screen_market(self, market: dict[str, Any]) -> list[TradeAnalysis]:
        """Screen all outcomes in a Polymarket market and return Candidate contract records."""
        outcomes = market.get("outcomes", [])
        question = market.get("question", "")
        vol = float(market.get("volume", 0.0))
        analyses = []
        for o in outcomes:
            cand_input = {
                "token_id": o.get("token_id", ""),
                "question": question,
                "option": o.get("option", ""),
                "price": float(o.get("price", o.get("ask", 0.5))),
                "ask": float(o.get("ask", 0.5)),
                "bid": float(o.get("bid", 0.5)),
                "volume": vol,
            }
            analyses.append(self.analyze_trade(cand_input))
        return analyses

    def screen_trade(self, trade: Any) -> Any:
        """Screen an engine.Trade instance directly according to the candidates contract.

        Evaluates the trade's market and outcome, and populates:
        - trade.probabilities: list of Decimal outcome probabilities
        - trade.probability: Decimal probability for trade.token_id
        - trade.screening_result: 'pass' or 'fail'
        - trade.reason: transparent explanation text
        """
        from decimal import Decimal
        scorer = self.as_engine_scorer()
        probs = scorer(trade.market)
        values = [Decimal(str(round(p, 6))) for p in probs]
        diff = Decimal("1") - sum(values)
        if values:
            values[0] += diff

        tokens = [o["token_id"] for o in trade.market["outcomes"]]
        index = tokens.index(trade.token_id)
        trade.probabilities = values
        trade.probability = values[index]

        analysis = self.analyze_trade({
            "token_id": trade.token_id,
            "question": trade.question,
            "option": trade.option,
            "price": float(trade.ask) if trade.ask > 0 else float(trade.bid),
            "volume": float(trade.market.get("volume", 0)),
        })

        trade.screening_result = analysis.screening_result
        trade.reason = analysis.reason
        return trade

    def score_markets(self, markets: list[dict[str, Any]]) -> list[list[float] | Exception]:
        """Outcome probabilities for many markets with ONE router call over every outcome row.

        Per market: each outcome price is moved by the predicted edge when the model approves it
        (the analyze_trade decision), then softmax-normalized. A market that cannot be scored gets
        its exception in place of the probabilities, so one bad market never fails the others.
        """
        results: list[list[float] | Exception | None] = [None] * len(markets)
        rows: list[dict[str, float]] = []
        spans: list[tuple[int, list[float], int]] = []  # (market index, outcome prices, first row)
        for i, market in enumerate(markets):
            try:
                outcomes = market.get("outcomes", [])
                if not outcomes:
                    raise ValueError("Market contains no outcomes")
                prices = [float(o.get("price", 0.5)) for o in outcomes]
                log_vol = float(np.log1p(max(0.0, float(market.get("volume", 1000.0)))))
                feats = [self._extract_feature_vector({
                    "price": p,
                    "log_notional": log_vol,
                    "signed_flow_ratio": 0.0,
                    "change_1d": 0.0,
                    "range_1d": 0.05,
                }) for p in prices]
            except Exception as error:
                results[i] = error
                continue
            spans.append((i, prices, len(rows)))
            rows.extend(feats)
        if rows:
            try:
                routed_preds, _probs, approved_mask = self.router.predict_routed_signals(
                    pd.DataFrame(rows, columns=ROUTER_FEATURE_NAMES))
            except Exception as error:
                if len(spans) == 1:
                    results[spans[0][0]] = error
                else:  # keep a model error to the market that caused it
                    for i, _prices, _first in spans:
                        results[i] = self.score_markets([markets[i]])[0]
                return results  # type: ignore[return-value]
            for i, prices, first in spans:
                adjusted_logits = []
                for k, p in enumerate(prices):
                    raw_pred = float(routed_preds[first + k])
                    price = rows[first + k]["price"]
                    side_entry = price if raw_pred > 0 else 1.0 - price
                    should_bet = bool(approved_mask[first + k]) and 0.001 <= side_entry <= 0.999
                    edge = raw_pred if should_bet else 0.0
                    adjusted_p = max(0.001, min(0.999, p + edge))
                    adjusted_logits.append(np.log(adjusted_p))
                # Softmax normalization
                max_l = max(adjusted_logits)
                exps = [np.exp(l - max_l) for l in adjusted_logits]
                tot = sum(exps)
                results[i] = [float(e / tot) for e in exps]
        return results  # type: ignore[return-value]

    def as_engine_scorer(self) -> Callable[[dict[str, Any]], list[float]]:
        """Return a scorer function compatible with engine.screen(trade, scorer).

        For multi-outcome Polymarket markets, evaluates outcome price adjustments
        and returns normalized probability distributions strictly summing to 1.0.
        scorer.batch(markets) scores a whole cycle in one model call (engine.score_markets).
        """
        def scorer(market: dict[str, Any]) -> list[float]:
            result = self.score_markets([market])[0]
            if isinstance(result, Exception):
                raise result
            return result

        scorer.batch = self.score_markets  # type: ignore[attr-defined]
        return scorer


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--weights", type=Path, default=DEFAULT_WEIGHTS_PATH)
    parser.add_argument("--metadata", type=Path, default=DEFAULT_METADATA_PATH)
    parser.add_argument("--analyze", type=str, help="JSON string representing a trade candidate")
    parser.add_argument("--contract-only", action="store_true", help="Output strictly the 5 candidates contract table fields")
    parser.add_argument("--status", action="store_true", help="Display loaded model serving status")
    args = parser.parse_args()

    serving = RouterServing(weights_path=args.weights, metadata_path=args.metadata)

    if args.status:
        print("=" * 60)
        print("HIERARCHICAL ROUTER SERVING PLATFORM STATUS")
        print("=" * 60)
        print(f"Weights file:     {serving.weights_path}")
        print(f"Threshold:        {serving.router.threshold:.3f}")
        print(f"Confidence Gate:  {serving.router.confidence_gate:.3f}")
        print(f"Regime Notional:  {serving.router.med_notional_:.3f}")
        if serving.metadata:
            print(f"Model Name:       {serving.metadata.get('model_name')}")
            print(f"Training Samples: {serving.metadata.get('training_samples'):,}")
            print("\nMeta-Labeler Feature Importances:")
            for k, v in serving.metadata.get("meta_labeler_feature_importances", {}).items():
                print(f"  - {k:<20} {v * 100:5.1f}%")
        print("=" * 60)
        return

    if args.analyze:
        try:
            trade_dict = json.loads(args.analyze)
        except json.JSONDecodeError as exc:
            print(f"Error parsing trade JSON: {exc}")
            return
        result = serving.analyze_trade(trade_dict)
        if args.contract_only:
            print(json.dumps(result.to_candidate_record(), indent=2))
        else:
            print(json.dumps(result.to_dict(), indent=2))
        return

    parser.print_help()


if __name__ == "__main__":
    main()
