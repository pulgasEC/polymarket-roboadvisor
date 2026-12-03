"""Run the real hook against disposable projects with deliberate contract drift."""
import json
import shutil
import subprocess
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('mutation', ['dictionary', 'column', 'trade_field', 'dependency', 'message'])
def test_real_post_hook_blocks_schema_drift(tmp_path, mutation):
    for path in ROOT.glob('*.py'):
        shutil.copy2(path, tmp_path / path.name)
    for path in ['contracts.json', 'pyproject.toml', 'scripts', '.codex', 'weights']:
        source = ROOT / path
        if source.is_dir():
            shutil.copytree(source, tmp_path / path, ignore=shutil.ignore_patterns('__pycache__'))
        else:
            shutil.copy2(source, tmp_path / path)
    (tmp_path / '.venv').symlink_to(ROOT / '.venv', target_is_directory=True)
    (tmp_path / 'tests').mkdir()
    for name in ['conftest.py', 'test_contracts.py', 'test_boundary_data.py', 'test_discovery.py']:
        shutil.copy2(ROOT / 'tests' / name, tmp_path / 'tests' / name)
    if mutation == 'dictionary':
        target = tmp_path / 'contracts.json'
        target.write_text(target.read_text() + '\n')
    else:
        file, before, after = {
            'column': ('store.py', 'screening_result TEXT,', 'unexpected TEXT, screening_result TEXT,'),
            'trade_field': ('engine.py', "    token_id: str", "    unexpected: str\n    token_id: str"),
            'dependency': ('bart.py', 'import json', 'import venue\nimport json'),
            'message': ('discovery.py', 'dict(question=market.question,', 'dict(unexpected=True, question=market.question,'),
        }[mutation]
        target = tmp_path / file
        text = target.read_text()
        assert before in text
        target.write_text(text.replace(before, after, 1))
    result = subprocess.run(
        ['python3', str(tmp_path / '.codex/hooks/check_contracts.py')], cwd=tmp_path,
        input=json.dumps({'hook_event_name': 'PostToolUse'}), text=True,
        capture_output=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    feedback = json.loads(result.stdout)
    assert feedback['decision'] == 'block'
    assert 'failed' in feedback['reason']
    assert '1 failed' in feedback['reason'], feedback
