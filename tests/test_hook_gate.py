"""The hook fails closed on missing guards, failing tests, and timeouts."""
import importlib.util
import io
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('contract_hook', ROOT / '.codex/hooks/check_contracts.py')
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)


@pytest.mark.parametrize('ok', [True, False])
@pytest.mark.parametrize('event', ['PostToolUse', 'Stop'])
def test_lifecycle_gate_emits_correct_protocol(monkeypatch, capsys, event, ok):
    monkeypatch.setattr(hook, 'run_checks', lambda: (ok, 'verification evidence'))
    monkeypatch.setattr(hook.sys, 'argv', ['check_contracts.py'])
    monkeypatch.setattr(hook.sys, 'stdin', io.StringIO(json.dumps({'hook_event_name': event})))
    assert hook.main() == 0
    result = json.loads(capsys.readouterr().out)
    if ok:
        assert 'passed' in result['systemMessage']
    else:
        assert result['decision'] == 'block'
        assert 'verification evidence' in result['reason']


def test_real_checker_invocation_and_failure(monkeypatch):
    calls = []
    def failed(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=1, stdout='schema drift', stderr='')
    monkeypatch.setattr(hook.subprocess, 'run', failed)
    assert hook.run_checks() == (False, 'schema drift')
    assert calls[0][0] == [str(ROOT / '.venv/bin/python'), '-m', 'pytest', '-q', '-x']
    assert calls[0][1]['cwd'] == ROOT


def test_timeout_is_a_failure(monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired('pytest', 90)
    monkeypatch.setattr(hook.subprocess, 'run', timeout)
    assert hook.run_checks()[0] is False


def test_missing_environment_blocks(tmp_path):
    assert hook.run_checks(tmp_path)[0] is False


def test_hooks_are_registered_for_edits_and_completion():
    config = json.loads((ROOT / '.codex/hooks.json').read_text())
    assert set(config['hooks']) == {'PostToolUse', 'Stop'}
    for event in config['hooks'].values():
        assert event[0]['hooks'][0]['type'] == 'command'
        assert 'check_contracts.py' in event[0]['hooks'][0]['command']
