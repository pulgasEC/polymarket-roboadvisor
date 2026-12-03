# Engine strategy validation plan — frozen before results

Created 2026-10-05. Target: 30–50% monthly return on the whole unleveraged simulated account, after costs. This is a search target, not an assumed achievable result. No live orders or production model changes are authorized by this research.

## Cohort and information

Use all usable price histories in the existing V2 research database, without final volume or category filters. Daily UTC 00:00 decision grid; features use only price points at or before the decision. One-day price-movement target; observations older than two hours excluded. Price, past 1h/6h/24h changes, variability and observation counts over the preceding 24h are the fixed features. Final resolution, final volume, text and revised metadata are not model features. End timestamps are retrospective censoring only and remain a disclosed limitation. No sampled price is evidence of a fill.

Pre-result amendment: raw source audit found every legacy history is at most approximately seven days long (median 3.54 days). The original 14-day features plus seven-day target produced zero examples. The horizon and lags were shortened on coverage evidence before fitting or inspecting any strategy returns. A separate longer-history source can support different horizons in a separately registered experiment.

The broad Pancake archive is downloaded separately with checksums. Enforce its released_at availability gate; audit whether historical backfills leave enough genuine historical availability for training. Its synthetic tape cannot validate wallet copying. Preserve production contracts and accounting tables.

## Selection and time separation

Development: dates before 2025-10-01. Validation: 2025-10-01 through 2026-02-28. Final OOT: 2026-03-01 onward, through observed coverage. OOT means later dates not used to fit or select this run. These dates overlap previous work, so this is not a never-seen historical holdout; a prospective holdout remains necessary.

Fit only examples whose labels are available before each boundary, with a seven-day embargo. Exclude validation/test market families from model training. Conservative slug family grouping is a proxy, not guaranteed true event mapping. Compare fixed momentum/reversion heuristics, ridge regression and shallow XGBoost. Predeclare limited configurations; choose using validation returns, then freeze one configuration before evaluating OOT. Record all trials. Do not refit after OOT inspection and call the reused period untouched.

## Account simulation and robustness

Start with $1,000; no borrowing. Invest at most 50% of available account equity per daily batch, at most 5% per market and 10% per inferred family. No overlapping position in the same market. Simulate buying YES or NO shares, never naked shorts. Entry adds cost and exit subtracts cost from price; test 1, 2 and 4 cents per share per side as combined spread/slippage/fee scenarios. This is a cost sensitivity analysis, not historical fee reconstruction. Shares use the account's available cash; cash is released only at the observed exit timestamp. Report monthly marked portfolio equity, drawdown and trade count. Missing executable quotes, depth, minimums and transport latency prevent claims of execution-validated returns.

Show the median/geometric monthly return, worst month, positive month fraction and drawdown. Cluster uncertainty by inferred event family and block-bootstrap monthly account returns. Compare cash/no-trade and fixed heuristics. Report performance removing the largest 1% of winning trades by replaying the cash ledger. This is a robustness diagnostic, not permission to delete losing trades or alter reported primary P&L. Apply multiplicity correction across the finite trial count; confidence bounds from few months remain weak. A high single month does not meet the target.

## Acceptance

No claim of a statistically validated 30–50% monthly strategy unless performance persists over multiple OOT months after costs, survives outlier and higher-cost checks, and uncertainty supports the target. Price-only retrospective screens cannot satisfy execution validation. Report negative results and source gaps plainly. Repeatedly searching the same OOT period cannot eliminate overfitting; further searches must disclose adaptive reuse and use fresh data for final confirmation.
