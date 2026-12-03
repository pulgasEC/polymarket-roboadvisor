# Polymarket V3 roboadvisor

Separate Python bot implementing the approved minimal plan. Offline checks are the default. V2 remains a read-only reference; no live trading validation was performed.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python main.py --amount-per-buy 2 --weekly-loss-limit 10
```

The two numeric arguments are user settings, not recommended amounts. The offline check loads weights and storage without credentials or network. Explicit `--execute` runs the bot repeatedly; `--once` runs one cycle. Credentials come only from `POLYMARKET_PRIVATE_KEY` and optional `POLYMARKET_WALLET` environment variables. An interrupted attempt is recovered on the next cycle or restart. An order with a lost response and no known venue ID remains uncertain and blocks another purchase; it is never automatically resubmitted.

## Approved behavior

A single mutable `Trade` flows through ordinary functions. Genuine V2 BART mathematics supplies native outcome probabilities; the reason is a transparent score/quote summary, not model-generated explanatory text. Missing or incompatible weights reject screening. Discovery keeps native binary markets separate; the scorer also supports supplied native multioption snapshots.

For selected probability `p` and entry cost `e`, TP is `p` and SL is `2e-p`, rounded down to the venue tick. Purchases use the current ask; refreshed sales use the average cost of remaining shares. Every sale recalculates its triggers; the minimum acceptable sale price is the current bid rounded down to tick. Invalid rules (including `p<=e`, `p>=2e`, no bids, or collapsed tick-rounded triggers) produce no submission. This rule is deterministic and does not infer price paths or guarantee a stop-loss execution. Actual fill prices and purchase-time trigger values remain permanent history.

All submissions are bounded FAK. Orders are created/signed locally, then posted exactly once; the SDK convenience method with automatic allowance retry is bypassed. Only CONFIRMED settlement produces fills; MATCHED/MINED/RETRYING remain pending. Internal SQLite state is written before submission. Fill insertion, FIFO sale allocation and recorded-attempt state commit together. Purchase records are never reduced. Quantities/prices use Decimal text storage; holdings, averages, closure and cash P&L are queries.

Weekly cash loss counts purchases immediately and sale proceeds on their own execution dates. At equality with the configured limit, new buys pause until Monday 00:00 UTC. This pause stays latched even if sales later improve cash P&L. Sales and pending confirmation continue. Another buy cannot begin while any earlier attempt is unresolved.

```mermaid
flowchart LR
  main --> discovery
  main --> engine
  engine --> bart
  engine --> venue
  engine --> store
  engine --> queries
  main --> credentials
```

The sole custom production class is `Trade`. SDK-owned objects stay at the venue seam. Public tables contain exactly the dictionary's 19 columns: `candidates.token_id → buy_fills.token_id`; `buy_fills.buy_fill_id → sell_fills.buy_fill_id`. Sales are aggregated per purchase before calculating remaining shares. Cash totals read purchases and sales independently, avoiding join multiplication. A fourth internal `runtime_state` table holds settings, pause and unfinished attempts, without credentials.

## Verification

Coding agents follow [the repository workflow](docs/coding-agent.md). Run the
complete offline development gate with `python3 scripts/verify.py`.

```sh
.venv/bin/python -m pytest -q
.venv/bin/python -m compileall -q bart.py engine.py store.py queries.py venue.py credentials.py discovery.py main.py
.venv/bin/ruff check .
git diff --check
```

These deterministic checks verify local contracts using SQLite and source-shaped fake venue responses. They do not prove authenticated connectivity, allowances, live liquidity, model calibration or profitability. Dafny is available; no formal proof is claimed for SQLite/venue effects. No type checker is configured. Ticket evidence is in [docs/acceptance.md](docs/acceptance.md), with the approved plan preserved in [docs/plan/map.md](docs/plan/map.md).

## Frozen data contracts

See [the data dictionary](docs/data-dictionary.md) for the central schema, exact
message shapes and module boundaries. `contracts.json` is pinned independently
by contract tests. Project post-tool and completion hooks run the offline tests;
Codex requires review and trust of their definition before automatic execution.
