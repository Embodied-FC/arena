"""Policy factory lookup without a motion runtime."""

import pytest

from efc_arena.integrations.team_plugins import load_pilot_factory


def test_factory_import_is_explicit(tmp_path, monkeypatch):
    (tmp_path / "local_policy.py").write_text(
        "def factory(context):\n    return context\nnot_a_factory = 5\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    assert load_pilot_factory("local_policy:factory")("robot_id") == "robot_id"
    for spec in ("local_policy", "nonexistent_efc_test:factory", "local_policy:not_a_factory"):
        with pytest.raises(ValueError, match="policy"):
            load_pilot_factory(spec)
