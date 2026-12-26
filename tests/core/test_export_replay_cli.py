import gzip
from pathlib import Path
import subprocess
import sys

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / 'launcher/export_replay.py'


@pytest.mark.parametrize('folder', ['match', 'replay'])
def test_invalid_exports_leave_recording_and_prior_outputs_intact(tmp_path, folder):
    archive = tmp_path / folder / 'analysis.json.gz'
    archive.parent.mkdir()
    damaged = gzip.compress(b'{"frames":[]}')[:-6]
    archive.write_bytes(damaged)
    existing = tmp_path / 'shared.html'
    existing.write_text('earlier export')
    for options, expected in [(['--html', existing], 'already exists'),
                              (['--html', existing, '--replace-html'], 'compressed'),
                              (['--start', '0', '--fps', '30'], 'only to --video'),
                              ([], 'compressed')]:
        result = subprocess.run([sys.executable, SCRIPT, tmp_path, *options],
                                capture_output=True, text=True)
        assert result.returncode == 2 and expected in result.stderr.lower()
        assert 'Traceback' not in result.stderr
    assert existing.read_text() == 'earlier export'
    assert archive.read_bytes() == damaged
    assert not (archive.parent / 'replay.html').exists()
