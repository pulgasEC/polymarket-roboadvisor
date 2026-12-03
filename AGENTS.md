# Frozen module contracts

For coding tasks, follow [the coding agent workflow](docs/coding-agent.md).
The LLM's role is repository development only. Run `python3 scripts/verify.py`
for the complete offline gate; inspect the full diff and new files before completion.

For every implementation change, read [the data dictionary](docs/data-dictionary.md).
`contracts.json` is the central contract; its SHA-256 is pinned independently in
`tests/test_contracts.py`. Preserve both when implementing features. Change a
contract or its frozen digest only when the user explicitly requests that change.

Use Clover's specify → implement → verify → repair loop. After each implementation
cycle inspect the actual diff and run `.venv/bin/python -m pytest -q`, compilation,
Ruff, and `git diff --check`. Repair failures before reporting completion. Tests
sample behavior; they do not formally prove venue or SQLite effects.

The project PostToolUse and Stop hooks run fresh tests and return blocking feedback
on failures. Review and trust `.codex/hooks.json` through Codex's hook controls
before relying on automatic execution. Run `python3 .codex/hooks/check_contracts.py
--check` manually if the lifecycle hook has not loaded.
