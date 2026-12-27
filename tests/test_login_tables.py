"""The login tables carry no schema version, so every version must open a database that has them,
and an old copy of the database must not quietly let a removed device back in."""
import json
import os
import sqlite3
import subprocess
import sys
import tarfile

import pytest

from archivum_v2 import sign_out
from archivum_v2.backup import restore_backup
from archivum_v2.memory import Memory

from test_web_login import Site, new_link, sign_in

# The unmerged code that takes the next versions. Once a version is on main, any newer commit of it will do.
OTHER_VERSIONS = {
    5: "6a682c167fdd9d536674d6ca9ed520a42d8bcf85",  # session search, #98
    6: "f08121ef3d525a7c355c867c4d4bbf98af27e541",  # vault pages, #95
}
TABLES = ("web_passkeys", "web_sessions", "web_links")


def counts(path):
    with sqlite3.connect(path) as database:
        return [database.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in TABLES]


def code_at(commit, folder):
    """That commit's package. GitHub keeps pull request commits, so one missing here can be fetched."""
    if subprocess.run(["git", "cat-file", "-e", f"{commit}^{{commit}}"], capture_output=True).returncode:
        subprocess.run(["git", "fetch", "--quiet", "--depth=1", "origin", commit], check=True)
    folder.mkdir()
    archive = folder / "code.tar"
    archive.write_bytes(subprocess.run(["git", "archive", "--format=tar", commit, "archivum_v2"], check=True, capture_output=True).stdout)
    with tarfile.open(archive) as tar:
        tar.extractall(folder, filter="data")
    return folder


@pytest.fixture
def used(tmp_path):
    """A site with a passkey, two sessions, an open link and a fact."""
    site = Site(tmp_path)
    browser, passkey = site.with_passkey()
    phone = site.browser()
    sign_in(phone, passkey)
    new_link(browser)
    source = site.memory.capture("manual", "one", "one")
    site.memory.apply(source, [{"text": "The kettle is copper"}])
    site.phone, site.passkey, site.first = phone, passkey, browser
    return site


@pytest.mark.parametrize("version", OTHER_VERSIONS)
def test_other_schema_versions_open_a_database_with_login_tables(used, tmp_path, version):
    code = """
import json, sys
from archivum_v2.memory import Memory
memory = Memory(sys.argv[1])
with memory.connect() as database:
    print(json.dumps([database.execute("PRAGMA user_version").fetchone()[0], [fact["text"] for fact in memory.recall("kettle")]]))
"""
    folder = code_at(OTHER_VERSIONS[version], tmp_path / "code")
    result = subprocess.run([sys.executable, "-c", code, str(used.path)], cwd=folder, env={**os.environ, "PYTHONPATH": str(folder)}, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [version, ["The kettle is copper"]]
    assert counts(used.path) == [1, 2, 1]


def test_restoring_a_snapshot_brings_no_device_or_passkey_back(used, tmp_path, capsys):
    snapshot = tmp_path / "snapshot.sqlite"
    used.memory.backup(snapshot)
    restore_backup(snapshot, used.path)
    assert counts(used.path) == [0, 0, 0]
    assert counts(snapshot) == [1, 2, 1]  # the snapshot itself is left as it was
    assert "owner token" in capsys.readouterr().out
    assert used.phone.get("/v1/sources").status_code == 401
    assert sign_in(used.browser(), used.passkey).status_code == 401
    assert [fact["text"] for fact in Memory(used.path).recall("kettle")] == ["The kettle is copper"]


def test_the_server_command_signs_out_every_browser_at_once(used, monkeypatch, capsys):
    monkeypatch.setenv("ARCHIVUM_DB", str(used.path))
    sign_out.main([])
    assert counts(used.path) == [1, 0, 0]
    assert "2 browsers" in capsys.readouterr().out
    assert used.phone.get("/v1/sources").status_code == 401
    assert sign_in(used.phone, used.passkey).status_code == 200  # the passkey itself stays
    sign_out.main(["--passkeys"])
    assert counts(used.path) == [0, 0, 0]
    assert sign_in(used.browser(), used.passkey).status_code == 401


def test_the_server_command_is_safe_without_login_tables(tmp_path, monkeypatch, capsys):
    path = tmp_path / "old.sqlite"
    Memory(path)
    monkeypatch.setenv("ARCHIVUM_DB", str(path))
    sign_out.main(["--passkeys"])
    assert "0 browsers" in capsys.readouterr().out
    monkeypatch.setenv("ARCHIVUM_DB", str(tmp_path / "missing.sqlite"))
    with pytest.raises(SystemExit, match="does not exist"):
        sign_out.main([])
    assert not (tmp_path / "missing.sqlite").exists()


def test_the_owner_can_sign_out_everywhere(used):
    assert used.phone.delete("/v1/devices", params={"everywhere": True}).status_code == 204
    assert counts(used.path) == [1, 0, 0]
    for browser in (used.phone, used.first):
        assert browser.get("/v1/sources").status_code == 401
