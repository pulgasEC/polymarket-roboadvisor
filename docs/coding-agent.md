# Coding agent workflow

The LLM is a contributor to this repository. Its work is source changes, tests,
and documentation. The deployed advisor continues to use its existing models
and deterministic trading rules.

## Find the relevant code

Read `docs/data-dictionary.md` before implementation. It defines the frozen
boundaries and allowed imports. Read `contracts.json` and the relevant tests
when changing a boundary consumer; preserve the independent digest.

| Task | Start here |
| --- | --- |
| Market snapshots | `discovery.py`, `tests/test_discovery.py` |
| Probability calculations | `bart.py`, `tests/test_bart.py` |
| Screening, exits, risk, recovery | `engine.py`, `tests/test_engine.py` |
| Orders and settlement | `venue.py`, `tests/test_venue.py` |
| Durable attempts and fills | `store.py`, `tests/test_store.py` |
| Accounting | `queries.py`, `tests/test_store.py` |
| Application wiring | `main.py`, `tests/test_main.py` |
| Historical evaluation | `research/README.md`, `research/` |

## Make a change

1. Inspect `git status --short` and the existing diff. Preserve unrelated work.
2. State the requested behavior and a check that can demonstrate it. Use offline
   fixtures for venue interactions and temporary SQLite databases for storage.
3. Implement the smallest change that satisfies the behavior. Keep SDK objects
   at their existing boundaries and retain the single mutable `Trade`.
4. Run `python3 scripts/verify.py`. A nonzero exit means repair and rerun.
5. Inspect `git diff` and any new files listed by `git status --short`. Finish
   only when the change matches the request and all checks pass.
6. Report changed behavior, verification evidence, and remaining limitations.
   Offline checks establish local behavior; live execution requires separate
   authorization and evidence.

The verification command needs no model or wallet credentials. It runs tests,
compilation, lint, whitespace checks, and a diff summary. It works from any
working directory. It is a manual gate: it does not install or activate hooks.
Existing Codex hooks check tests only and require review/trust in the app before
their automatic execution can be relied on. Instructions and editable checks
do not prevent an agent with unrestricted filesystem access from bypassing them.

## Existing coding tools

[Aider](https://github.com/Aider-AI/aider) provides repository-aware LLM pair
programming with Git integration and test/lint repair loops.
[Codex](https://github.com/openai/codex) is an open-source coding agent.
These are development tools, separate from the advisor's runtime dependencies.
This repository can supply its contracts and verification command to either.
