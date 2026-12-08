"""Run the real offline registration pipeline outside pytest's identity shims."""

import os
import subprocess
import sys
from pathlib import Path


def test_offline_registration_contract(tmp_path):
    root = tmp_path / 'isolated'
    root.mkdir()
    env = dict(os.environ, QT_QPA_PLATFORM='offscreen', PYTHONIOENCODING='utf8')
    env.pop('SMM_TEST_DB', None)
    result = subprocess.run(
        [sys.executable, '-B', '-m', 'tests.helpers.offline_registration_case', str(root)],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        encoding='utf8',
        capture_output=True,
        timeout=70,
    )
    assert result.returncode == 0, result.stdout + result.stderr
