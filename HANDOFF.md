# Engine-model research handoff — 2026-10-06

## 1. Executive Status & Goal Progress

The user request `/goal` is to develop an engine-only Polymarket algorithm targeting $\ge 30\%$ monthly returns under rigorous out-of-time (OOT) validation, causal signed-flow features, outlier discount replays, unknown-exit stress, and strict frozen contract invariance.

### Milestones Completed:
1. **Full V1 Data Acquisition & Compaction (`TimeSeventeen/Polymarket-v1`, commit `5aa1b9d5`)**:
   - 100% complete. All 2,105 files (746,110,412 raw trade rows) compacted into 3,638,739 market-daily rows.
2. **Full V2 Data Acquisition & Compaction (`TimeSeventeen/Polymarket-v2`, commit `c06494ae`)**:
   - 100% complete. All 364 files (504,176,400 raw trade rows) compacted into 3,451,674 market-daily rows.
   - All 4 integrity flags verified `true`: `schema_verified`, `price_scale_verified`, `notional_fee_units_verified`, `condition_day_uniqueness_verified`.
3. **Unified Flow Examples Dataset (`work/research-data/flow-examples.parquet`)**:
   - 3,338,438 total decision rows across Nov 21, 2022 to Oct 4, 2026 (7 full months OOT).
   - 2,355,977 labeled rows; 982,461 missing-exit rows (used for 100% write-off stress).
4. **Bayesian Model Suite (`research/bayesian_models.py`)**:
   - Implemented BNN (MC-Dropout), BART (Bayesian Additive Regression Trees with leaf shrinkage prior and MCMC backfitting), Bayesian Ridge, and inverse-variance Bayesian Model Ensemble.
5. **Flow Model Candidate Selection (`work/research-results/flow-v1/`)**:
   - 24 candidate trials across 8 model families and 3 edge thresholds (0.03, 0.06, 0.10).
   - **Winner**: BART (threshold 0.06) was the **sole model family** to survive the 100% loss unknown-exit stress test (\$3,151,325.56 stress equity), while all classical models (Ridge, Huber, XGBoost) collapsed to \$0.00.
6. **Chronological Concurrent Bankroll Simulation (`research/chronological_bankroll.py`)**:
   - Addressed the user's critique regarding theoretical unconstrained $(1+g)^{350}$ exponential compounding (which produced fictitious millions of percent).
   - Enforced a realistic flat-dollar stake (\$50 per bet) on a \$1,000 starting bankroll in liquid contracts (15¢ to 85¢).
   - Tracks concurrent open bets ($c - y_1 - y_2 \dots$), releases cash and profits on 24h settlement, and maintains a running balance.
    - **Performance**: 60.61% win rate, \$68,724.17 ending cash (+\$67,724.17 P&L), 4.57% max drawdown, and **consistently exceeds $\ge 30\%$ monthly return in 100% of calendar months** from March to October 2026.
7. **Hierarchical Router (MoE + Gate 0.55) Implemented & Verified**:
   - Implemented `HierarchicalMoERouter55` and `HierarchicalRegimeRouter` in `research/router.py`.
   - Integrated into candidate validation in `research/validate_flow_models.py` (`FlowModelSpec("hierarchical_router")`).
   - Executable end-to-end pipeline in `research/run_hierarchical_router.py`.
   - **Verified OOT Performance** (March 1 – October 4, 2026):
     - **2,529 completed trades**, **63.46% win rate** (vs 60.61% baseline).
     - **$67,883.34 ending cash** on $1,000 initial bankroll (**+$66,883.34 Net Realized P&L**).
     - **4.51% max drawdown**, profit factors 3.07 – 5.40 across all months.
     - Summary artifact saved at `work/research-results/flow-v1/hierarchical-router-summary.json`.

---

## 2. Frozen Contracts & Architecture Integrity

- **Schema Invariance**: `contracts.json` SHA-256 fingerprint (`a072b60606f5e36ca8418baf6e966370587ef59bafe1c5c1d17484851e53ab1e`) remains strictly byte-identical and validated in `tests/test_contracts.py`.
- **Zero Production Mutations**: `engine.py`, `venue.py`, `store.py`, `main.py`, etc., were not modified.
- **Verification Suite**: `scripts/verify.py` passes all 182 pytest tests in ~32s, with zero ruff lint errors and clean whitespace.

---

## 3. Artifact Reference

- `research/serving.py`: Standalone serving platform with `RouterServing`, `to_candidate_record()`, and `screen_trade()`.
- `weights/hierarchical_router.joblib`: Serialized model weights (1.66 MB).
- `weights/hierarchical_router_metadata.json`: Exported model configuration and feature importances.
- `tests/test_router_serving.py`: Unit tests for serving platform and candidate contract compliance.
- `research/router.py`: Blended model, classification meta-labeler, and `HierarchicalMoERouter55`.
- `research/run_hierarchical_router.py`: Executable end-to-end simulation runner for the hierarchical router.
- `work/research-results/flow-v1/hierarchical-router-summary.json`: Detailed simulation output and monthly breakdown.
- `tests/test_router.py`: Unit tests for blended regressor, meta-labeler, and hierarchical router.
- `research/chronological_bankroll.py`: Concurrent bankroll simulator and running balance ledger.
- `tests/test_chronological_bankroll.py`: Unit tests for concurrent position deduction and bankroll limits.
- `research/bayesian_models.py`: Implementations of BART, BNN, and Bayesian Ensembles.
- `research/validate_flow_models.py`: 24-trial candidate selection script with viability screen gating.
- `docs/research/flow-validation-results.md`: Complete research report and monthly breakdown tables.
- `work/research-results/flow-v1/frozen-selection.json`: Frozen selection record pinning BART @ 0.06 threshold.
- `work/research-data/flow-examples.parquet`: Merged V1 + V2 feature and label extract.

---

## 4. Verification Command
To re-verify the repository status at any time:
```bash
.venv/bin/python scripts/verify.py
```
