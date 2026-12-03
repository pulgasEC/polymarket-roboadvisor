# First engine experiment: target not established

Run on 2026-10-05. The first registered price-only experiment did **not** establish a robust 30–50% monthly strategy. The best configuration selected on the earlier validation interval was standardized ridge regression (alpha 10), entering only when its predicted one-day price movement exceeded 10 cents in absolute value. No production model was replaced.

## Actual later-date account results

Start: $1,000, no borrowing, daily investment and market/family caps. Later-date test: March–August 2026 (six complete months), with September 1–9 reported separately as a partial period. Costs below are spread/slippage/fee assumptions per share per side, not reconstructed executable quotes.

| Assumed cost per side | Geometric monthly account return | Worst month | Maximum observed drawdown | Monthly return after removing largest winner |
|---|---:|---:|---:|---:|
| 1 cent | 23.10% | -4.13% | 38.47% | 4.99% |
| 2 cents | 15.08% | -12.69% | 37.56% | 1.71% |
| 4 cents | 5.47% | -24.41% | 37.42% | -3.02% |

The selected configuration made 41 trades across 39 inferred families, including partial September. Removing the largest 1% of winning trades removes one trade. Replay preserves the cash constraints and can take replacement signals; it does not simply subtract the winner's cash profit.

The dominant winner bought the complementary NO exposure in `iran-closes-its-airspace-by-may-29` at a synthetic reference price of 1.4 cents before costs on May 23. The sampled YES price dropped from 0.986 to 0.199 over the following day. The legacy trade subset starts after that entry and cannot establish the actual historical NO quote or available quantity. The sampled price is evidence of a price observation, not a fill. This is precisely why the outlier diagnostic and executable-price qualification matter.

At the 2-cent assumption, the monthly median-return confidence interval with the finite-trial adjustment spans approximately -3.55% to +58.45%. Only six months are available, and the family-level trade-return interval also includes losses. These intervals do not support a dependable return floor. Trade-return uncertainty is not the same quantity as monthly account-return uncertainty.

## Scope and reproducibility

The read-only source has 38,615 resolved markets and 2,927,171 price observations. After causal feature, stale-price and horizon checks, the experiment used 69,547 examples across 18,361 markets. Development had 34,621 examples, validation 14,991 after the test-boundary label purge, and OOT 18,581. Family exclusion and seven-day label embargo left 32,949 fitting examples for validation and 48,634 for the frozen test fit.

Fifteen configurations were recorded: momentum, reversion, ridge, and XGBoost depths 2/3, each at 3/6/10-cent predicted-movement thresholds. The model/threshold were selected using validation account equity at 2 cents per share per side. The selected specification was written and hashed before later-date evaluation; its hash is `9d020e194617347375009d8b46e97f492e1a89ed0f7164a3447772cb571ecfa4`. All losing trials remain in the ledger.

The [registered plan](validation-plan.md) records the coverage-driven change from a fourteen-day lookback/seven-day target to a one-day target **before** strategy results were observed. The [source audit](historical-data-sources.md) explains retrospective metadata, incomplete historical availability and coverage. This historical test interval overlaps earlier chats' work, so it is not a never-seen holdout. The confidence checks reduce some overfitting risks; they cannot guarantee zero overfitting.

Run `.venv/bin/python -m research.build_examples`, then `.venv/bin/python -m research.validate_models --output-dir work/research-results/legacy-price-v1`. Full metrics, equity paths, all trials and the frozen selection are saved in the ignored output directory. The next experiment will use the broader on-chain trade-derived data; this first period's reuse must remain disclosed.
