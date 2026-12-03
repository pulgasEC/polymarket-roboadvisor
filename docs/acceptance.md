# V3 acceptance evidence

Source: the six historical planning tickets in the supplied polymarket-v3-plan. This file maps requirements to executable evidence; contracts below were explicitly confirmed by the user in this session.

| Ticket | Required behavior | Executable evidence |
|---|---|---|
| 01 BART | Preserve nine features, native outcome order, recursive trees and legacy stumps; no fallback model or invented model explanation | Known V2 distribution fixture; tree routes; missing/invalid weights; named multioption snapshot |
| 02 Trade | One mutable Trade crosses screening, pricing, submission, confirmation and storage; fills remain independent | Identity test and mutation-after-recording test; custom class inventory |
| 03 Attempts | Persist before POST; one submission; recover known orders; uncertain lost response blocks new attempts | Before-POST restart, lost response, saved response, duplicate confirmation, matched/failed/confirmed settlement, partial FAK and rollback scenarios |
| 04 Fills | Permanent positive-share fills; exact amounts; idempotent FIFO allocation; query accounting | Dictionary example: 5 purchased, 3 remaining, averages .46/.50, cash P&L -1.10; cross-lot sale, repeated sales, duplicate callback, over-allocation, multiple tokens, temporal bounds |
| 05 Exits/pause | Explicit approved BART transformation; bounds/ticks; partial-fill facts; latched week pause; sales and confirmation continue | Missing model, invalid exit, current bid below SL, no executable bids, equality, rollover, delayed confirmation while paused |
| 06 Completion | Separate offline V3; official venue interface; minimal modules and classes | Test runner, compilation, configured lint/types, actual diff; dependency diagram, joins, documented live-validation limitation |

## Confirmed human decisions

- Public seams: Trade flow, store functions, queries and engine orchestration.
- Internal durable runtime state in SQLite, FIFO sale allocation and Decimal text storage.
- Reporting week timezone and exact BART-to-exit rule.

No live order or V2 modification is required for this evidence.

User selected TP=p; SL=2*entry-p; refresh before sales using remaining-share cost; sale floor=current bid rounded to venue tick; reject invalid outputs. FIFO, internal SQLite state, Monday UTC weeks, one Trade, current workspace and all listed public test seams approved.

## Verified result

42 tests pass using `.venv/bin/python -m pytest -q`; compilation/import checks, Ruff F lint and `git diff --check` pass. The offline main check passes without credentials or orders. Tests are named in `tests/test_bart.py`, `test_engine.py`, `test_store.py`, `test_venue.py`, `test_discovery.py` and `test_main.py`.

- 01: native four-option fixture, recursive/stump parity, missing/incompatible weights.
- 02: `test_same_trade_receives_model_prices_and_transparent_reason`, permanent accounting example and duplicate callback history.
- 03: durable lost response, pre-POST restart, known-order restart, confirmed-response DB reopen, partial confirmation, FAILED settlement, allocation rollback after DB reopen.
- 04: exact .46/.50/-1.10 dictionary example, FIFO across lots, two sales against one purchase, duplicate callbacks, oversell rollback, token isolation and period boundaries.
- 05: exact .40/.60 -> SL .20 TP .60 rule; no bid, .005/.0025 ticks, invalid model/rules, equality/week rollover, paused stop-loss SELL, confirmation during discovery failure.
- 06: sole production custom class Trade; official polymarket-client 0.12.0 method signatures inspected; create/sign then exactly one post bypasses SDK automatic allowance retry; offline runner, configured checks, dependency diagram and joins documented.

No live requests or orders were used. Dafny 4.11.0 is present; executable SQLite/venue tests provide evidence, without a formal proof claim. No type checker is configured.

Held outcomes are fetched separately from the bounded candidate page and prioritized; the absent-page holding scenario is covered by discovery tests.
