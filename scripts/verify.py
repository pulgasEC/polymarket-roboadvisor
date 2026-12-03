#!/usr/bin/env python3
"""Run the complete offline coding gate from any working directory."""
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def verify(root=ROOT, run=subprocess.run):
    python = root / '.venv/bin/python'
    ruff = root / '.venv/bin/ruff'
    if not python.is_file() or not ruff.is_file():
        print('Missing development tools. Install the README dev dependencies.', flush=True)
        return 1
    sources = sorted(str(path.relative_to(root)) for path in root.glob('*.py'))
    commands = [
        ('Tests and frozen contracts', [str(python), '-m', 'pytest', '-q']),
        ('Compilation', [str(python), '-m', 'compileall', '-q', *sources, 'scripts', 'tests', 'research', '.codex/hooks']),
        ('Lint', [str(ruff), 'check', '.']),
        ('Whitespace', ['git', 'diff', '--check']),
        ('Review diff', ['git', 'diff', '--stat']),
    ]
    for label, command in commands:
        print(label, flush=True)
        try:
            result = run(command, cwd=root, timeout=900)
        except (OSError, subprocess.TimeoutExpired) as error:
            print(f'{label} could not finish: {type(error).__name__}', flush=True)
            return 1
        if result.returncode:
            return result.returncode
    print('Offline verification passed. Review untracked files with git status --short.', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(verify())
