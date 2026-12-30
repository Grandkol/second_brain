"""Exercise the production tools in the internal Compose network."""

import json
import os
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest

from second_brain import backup, receiver, recovery
from second_brain.backup_tools import Repository, dump
from tests.integration.scenario import DB, Scenario
from tests.integration.test_task_import_switch import message, poll
from tests.test_capture import OWNER

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


@pytest.fixture
def installation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    vault = tmp_path / "source"
    for name in ("source", "merges", "policy", "state", "work", "config", "repo"):
        (tmp_path / name).mkdir(mode=0o700)
    for name, value in {
        "TEST_DATABASE_URL": DB,
        "TEST_VAULT_PATH": str(vault),
        "TELEGRAM_OWNER_ID": str(OWNER),
        "TELEGRAM_BOT_ID": "123456",
        "GRAPH_ARCHIVE_DIR": str(tmp_path / "merges"),
        "CHAT_RESTRICTIONS_DIR": str(tmp_path / "policy"),
        "BACKUP_WORK_DIR": str(tmp_path / "work"),
        "BACKUP_CONFIG_DIR": str(tmp_path / "config"),
        "BACKUP_REVISION": "synthetic",
        "BACKUP_STATE_DIR": str(tmp_path / "state"),
        "RESTIC_REPOSITORY": str(tmp_path / "repo"),
        "RESTIC_PASSWORD_FILE": str(tmp_path / "password"),
    }.items():
        monkeypatch.setenv(name, value)
    key = tmp_path / "password"
    key.write_text(uuid4().hex)
    key.chmod(0o600)
    app = Scenario(vault)
    assert poll(app, DB, vault, message(8, "/note secret-marker")) == [None, 9]
    (vault / ".hidden").mkdir()
    (vault / "attachment").write_bytes(os.urandom(256))
    (tmp_path / "merges" / "undo").write_bytes(b"synthetic undo")
    (tmp_path / "config" / "settings").write_text("settings")
    return tmp_path


def test_restic_round_trip_without_source(
    installation: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = installation
    state = root / "state"
    before = recovery.tree(root / "source")
    repo = Repository()
    from second_brain import versions

    history = root / "config/history"
    history.mkdir(mode=0o700)
    monkeypatch.setenv("VAULT_HISTORY_DIR", str(history))
    versions.preserve(root / "source", Path("note.md"), b"before editing")
    repo.command("init")
    backup.run(["capture"])
    assert recovery.tree(root / "work/bundle/vault") == before
    assert recovery.tree(root / "work/bundle/config/history") == recovery.tree(history)
    assert (root / "work/bundle/config/settings").read_text() == "settings"
    assert (root / "work/bundle/merges/undo").read_bytes() == b"synthetic undo"
    abandoned = repo.upload(root / "work/bundle")
    backup.run(["publish"])
    snapshots = json.loads(repo.command("snapshots", output=True))
    assert abandoned not in {item["id"] for item in snapshots}
    snapshot = json.loads((state / "latest.json").read_bytes())["snapshot"]
    receipt = json.loads((state / (snapshot + ".json")).read_bytes())
    assert receipt["seal"] and len(snapshot) == 64
    assert receipt["role"] == "test" and receipt["postgres"] // 10000 == 17
    repo.command("check", "--read-data")
    assert recovery.tree(root / "source") == before
    with psycopg.connect(DB) as db:
        assert db.execute("SELECT vault,next_update FROM polling").fetchone() == (
            str(root / "source"),
            9,
        )
    for key in (
        "TEST_DATABASE_URL",
        "TEST_VAULT_PATH",
        "TELEGRAM_OWNER_ID",
        "TELEGRAM_BOT_ID",
    ):
        monkeypatch.delenv(key)
    (root / "source").rename(root / "offline")
    (root / "work").rename(root / "closed")
    (root / "work").mkdir(mode=0o700)
    backup.run(["verify"])
    assert not list((root / "work").iterdir())
    (root / "password").write_text(uuid4().hex)
    assert backup.main(["verify", "--snapshot", snapshot]) == 2
    assert "secret-marker" not in capsys.readouterr().out


def test_changed_source_and_live_receiver_block_capture(installation: Path) -> None:
    root = installation
    with psycopg.connect(DB) as db:
        receiver.lock(db, 123456)
        with pytest.raises(ValueError, match="Receiver still running"):
            backup.run(["capture"])
    fresh = root / "work"
    (fresh / "bundle").rmdir()

    def change(dsn: str, target: Path) -> None:
        dump(dsn, target)
        (root / "source/attachment").write_bytes(b"changed")

    with (
        patch.object(backup, "dump", change),
        pytest.raises(ValueError, match="Source changed"),
    ):
        backup.run(["capture"])
    assert not (fresh / "receipt.json").exists()


def test_failed_drill_never_promotes_or_rotates(installation: Path) -> None:
    root = installation
    backup.run(["capture"])
    saved = root / "state/latest.json"
    saved.write_text("unchanged")
    with (
        patch.object(Repository, "upload", return_value="a" * 64),
        patch.object(Repository, "restore", side_effect=OSError("secret-marker")),
        patch.object(Repository, "promote") as promote,
        patch.object(Repository, "rotate") as rotate,
    ):
        assert backup.main(["publish"]) == 2
        promote.assert_not_called()
        rotate.assert_not_called()
    assert saved.read_text() == "unchanged"
    (root / "work/bundle/config/settings").write_text("different")
    with patch.object(Repository, "upload") as upload:
        assert backup.main(["publish"]) == 2
        upload.assert_not_called()


def test_registered_archive_stops_before_dump(installation: Path) -> None:
    with psycopg.connect(DB) as db:
        db.execute("CREATE TABLE archive_binding(id int)")
    with (
        patch.object(backup, "dump") as pg_dump,
        pytest.raises(ValueError, match="Archive excluded"),
    ):
        backup.run(["capture"])
    pg_dump.assert_not_called()
    assert not list((installation / "state").iterdir())
