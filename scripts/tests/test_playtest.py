import hashlib
import json

import pytest

from scripts.playtest import load_match, parse_args


@pytest.fixture
def compiled_match(tmp_path):
    project = tmp_path / "team project"
    project.mkdir()
    source = project / "strategy.py"
    source.write_text("original")
    build = tmp_path / "build"
    runtime = build / "team"
    runtime.mkdir(parents=True)
    staged = runtime / "strategy.py"
    staged.write_bytes(b"\xef\xbb\xbforiginal")
    sdk = tmp_path / "studio"
    (sdk / "brain").mkdir(parents=True)
    (sdk / "brain" / "__init__.py").touch()
    manifest = build / "match.json"
    manifest.write_text(json.dumps({
        "schema": "efc_playtest_v1",
        "factory": "efc_starter_team:create_pilot",
        "source": str(source),
        "sourceHash": hashlib.sha256(b"original").hexdigest(),
        "runtimeRoot": str(runtime),
        "sdkPath": str(sdk),
    }))
    return project, source, staged, manifest


def test_uses_the_compiled_strategy_snapshot(compiled_match):
    project, source, staged, manifest = compiled_match
    source.write_text("later editor changes")
    data, runtime, _ = load_match(manifest, project)
    assert runtime == staged.parent
    assert data["source"] == str(source)

    staged.write_text("untracked snapshot changes")
    with pytest.raises(ValueError, match="staged strategy differs"):
        load_match(manifest, project)


def test_rejects_strategy_snapshot_outside_runtime(compiled_match):
    project, source, staged, manifest = compiled_match
    staged.unlink()
    staged.symlink_to(source)
    with pytest.raises(ValueError, match="source must stay inside runtimeRoot"):
        load_match(manifest, project)


@pytest.mark.parametrize("replay", [
    ["--replay-from", "somewhere"],
    ["--replay-time", "1.5"],
    ["--replay-from", "somewhere", "--replay-time", "nan"],
])
def test_replay_requires_a_directory_and_finite_time(replay):
    with pytest.raises(SystemExit) as error:
        parse_args([
            "--team-project", "team", "--manifest", "match.json", "--session-root", "runs", *replay,
        ])
    assert error.value.code == 2
