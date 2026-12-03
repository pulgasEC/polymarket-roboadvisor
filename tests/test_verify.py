import importlib.util
from pathlib import Path
from types import SimpleNamespace

spec = importlib.util.spec_from_file_location('verify', Path(__file__).resolve().parents[1] / 'scripts/verify.py')
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)


def tools(root):
    directory = root / '.venv/bin'
    directory.mkdir(parents=True)
    for name in ('python', 'ruff'):
        (directory / name).touch()


def test_gate_runs_all_checks_at_repository_root(tmp_path):
    tools(tmp_path)
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0)

    assert verify.verify(tmp_path, run) == 0
    assert len(calls) == 5
    assert calls[0][0][-2:] == ['pytest', '-q']
    assert calls[1][0][2] == 'compileall'
    assert calls[2][0][-2:] == ['check', '.']
    assert calls[3][0] == ['git', 'diff', '--check']
    assert all(kwargs['cwd'] == tmp_path for _, kwargs in calls)


def test_gate_stops_on_failure(tmp_path):
    tools(tmp_path)
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=7)

    assert verify.verify(tmp_path, run) == 7
    assert len(calls) == 1


def test_missing_tools_fail_without_running_commands(tmp_path):
    assert verify.verify(tmp_path, lambda *a, **kw: (_ for _ in ()).throw(AssertionError())) == 1


def test_runner_error_fails_closed(tmp_path):
    tools(tmp_path)

    def run(*args, **kwargs):
        raise OSError('unavailable')

    assert verify.verify(tmp_path, run) == 1
