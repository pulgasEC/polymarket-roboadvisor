# Offline engine research

This directory is separate from the frozen production modules and trade ledger. It reads history, creates research examples, trains candidate predictors and simulates an account. It never sends orders. Read [the registered validation plan](../docs/research/validation-plan.md) before interpreting results.

Install optional research libraries with the project's Python environment and `research/requirements.txt`. The production runtime does not import these libraries.

Run from the repository root:

```sh
.venv/bin/python -m research.build_examples
.venv/bin/python -m research.validate_models
```

The legacy source database is opened with SQLite `mode=ro`. Examples and raw archives live under ignored `work/research-data/`; experiment output lives under ignored `work/research-results/`. Source code, validation rules and the concise report belong in version control. No credentials are required for the price-only experiment.

## Meaning of the results

OOT (out of time) means the test dates occur after training and selection dates. It does not mean that the period has never been examined in earlier work. A frozen later-date test reduces some forms of overfitting; it cannot prove that a model is free of overfitting.

Returns are measured on the entire simulated account, including idle cash. A large gain on one low-priced share is not a large monthly account return. Cost scenarios are assumptions until historical executable quotes and depth are available. No retrospective price-only result establishes live profitability.

The imported Pancake history requires attribution: **Data sourced from Polymarket via Pancake (usepancake.com)**. Its historical release timestamps were audited against receive timestamps: many backfilled records were received years after the claimed release time. Treat them as reconstructed history, not independently proven contemporaneous availability. Synthetic trades are not exchange executions.

The provider's LICENSE and manifests declare a commercial-use restriction despite their CC BY 4.0 label. This archive is being inspected for research; commercial reuse needs the provider's terms clarified. The separate TimeSeventeen archive is the preferred broad economic trade source.
