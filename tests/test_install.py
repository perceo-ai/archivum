import json

import pytest

from archivum_v2.install import configure


def test_install_and_uninstall_preserve_existing_hooks(tmp_path):
    path = tmp_path / "hooks.json"
    original = {"other": True, "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "other-hook"}]}]}}
    path.write_text(json.dumps(original))
    configure(path, "codex", "/some/python", install=True)
    configure(path, "codex", "/some/python", install=True)
    installed = json.loads(path.read_text())
    assert len(installed["hooks"]["Stop"]) == 2
    assert len(installed["hooks"]["SessionStart"]) == 1
    configure(path, "codex", "/some/python", install=False)
    assert json.loads(path.read_text()) == original


def test_invalid_settings_are_never_overwritten(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("not json")
    with pytest.raises(ValueError):
        configure(path, "claude", "/python", install=True)
    assert path.read_text() == "not json"


def test_reinstall_replaces_hooks_from_old_python_path(tmp_path):
    path = tmp_path / "settings.json"
    configure(path, "claude", "/repo/v2/.venv/bin/python", install=True)
    configure(path, "claude", "/repo/.venv/bin/python", install=True)
    installed = json.loads(path.read_text())
    for event in ("SessionStart", "Stop"):
        assert len(installed["hooks"][event]) == 1
        assert installed["hooks"][event][0]["hooks"][0]["command"].startswith("/repo/.venv/bin/python ")
    configure(path, "claude", "/elsewhere/python", install=False)
    assert "hooks" not in json.loads(path.read_text())
