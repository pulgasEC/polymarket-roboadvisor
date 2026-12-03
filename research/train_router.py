"""Manual training script for Hierarchical Router (MoE + Gate 0.55).

Trains base experts (BART, Ridge, XGBoost) and the secondary classification meta-labeler
on historical Polymarket tape data, validates performance, and exports serialized weights
and metadata to disk for the serving platform.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import joblib
import pandas as pd

from research.router import HierarchicalMoERouter55, ROUTER_FEATURE_NAMES
from research.validate_flow_models import (
    FEATURES,
    OOT_START,
    STATUS,
    TARGET,
    _all_decisions_for_version,
    _training_rows,
    _utc,
)


def train_and_export_router(
    parquet_path: Path = Path("work/research-data/flow-examples.parquet"),
    weights_path: Path = Path("weights/hierarchical_router.joblib"),
    metadata_path: Path = Path("weights/hierarchical_router_metadata.json"),
    threshold: float = 0.06,
    confidence_gate: float = 0.55,
    cost_per_side: float = 0.02,
) -> tuple[HierarchicalMoERouter55, dict[str, Any]]:
    """Train Hierarchical Router on pre-OOT dataset and export weights and metadata."""
    print(f"Loading training data from {parquet_path}...")
    raw = pd.read_parquet(parquet_path)
    if "source_version" not in raw:
        raw["source_version"] = raw["market_slug"].astype(str).str.extract(r"@([a-z0-9]+)$")[0].fillna("v1")
    df = _all_decisions_for_version(_utc(raw))

    oot_all = df.loc[df["decision_ts"] >= OOT_START].copy()
    oot_groups = set(oot_all["event_family"].astype(str))
    oot_train_base = df.loc[(df["decision_ts"] < OOT_START) & df[STATUS].eq("labeled")]
    oot_train = _training_rows(oot_train_base, OOT_START, oot_groups)

    print(f"Training dataset: {len(oot_train)} rows across {len(oot_groups)} event groups.")

    print(f"Training HierarchicalMoERouter55 (threshold={threshold}, gate={confidence_gate})...")
    router = HierarchicalMoERouter55(
        threshold=threshold,
        confidence_gate=confidence_gate,
        cost_per_side=cost_per_side,
        random_state=0,
    )
    router.fit(oot_train[FEATURES], oot_train[TARGET].to_numpy(dtype=float))

    # Extract feature importances from meta-labeler if fitted
    feature_importances: dict[str, float] = {}
    if getattr(router.meta_labeler, "is_fitted_", False):
        importances = router.meta_labeler.classifier.feature_importances_
        feature_cols = [*ROUTER_FEATURE_NAMES, "raw_prediction"]
        for name, imp in zip(feature_cols, importances):
            feature_importances[name] = round(float(imp), 4)

    metadata: dict[str, Any] = {
        "model_name": "HierarchicalMoERouter55",
        "description": "Two-stage Mixture-of-Experts with Classification Gating",
        "threshold": threshold,
        "confidence_gate": confidence_gate,
        "cost_per_side": cost_per_side,
        "liquidity_regime_median_log_notional": router.med_notional_,
        "feature_names": ROUTER_FEATURE_NAMES,
        "training_samples": len(oot_train),
        "target": TARGET,
        "meta_labeler_fitted": getattr(router.meta_labeler, "is_fitted_", False),
        "meta_labeler_feature_importances": feature_importances,
    }

    weights_path.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(router, weights_path)
    print(f"Exported model weights to {weights_path} ({weights_path.stat().st_size:,} bytes)")

    metadata_path.parent.mkdir(parents=True, exist_ok=True)
    metadata_path.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    print(f"Exported model metadata to {metadata_path}")

    return router, metadata


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--examples", type=Path, default=Path("work/research-data/flow-examples.parquet"))
    parser.add_argument("--output-weights", type=Path, default=Path("weights/hierarchical_router.joblib"))
    parser.add_argument("--output-metadata", type=Path, default=Path("weights/hierarchical_router_metadata.json"))
    parser.add_argument("--threshold", type=float, default=0.06)
    parser.add_argument("--confidence-gate", type=float, default=0.55)
    parser.add_argument("--cost-per-side", type=float, default=0.02)
    args = parser.parse_args()

    train_and_export_router(
        parquet_path=args.examples,
        weights_path=args.output_weights,
        metadata_path=args.output_metadata,
        threshold=args.threshold,
        confidence_gate=args.confidence_gate,
        cost_per_side=args.cost_per_side,
    )


if __name__ == "__main__":
    main()
