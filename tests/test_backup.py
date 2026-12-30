import fcntl
import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from second_brain import backup, recovery
from second_brain.archive_paths import directory
from second_brain.backup_tools import Repository


def test_private_state_and_archive_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    work.mkdir(mode=0o700)
    monkeypatch.setenv("BACKUP_WORK_DIR", str(work))
    monkeypatch.setenv("BACKUP_STATE_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="Overlapping"):
        backup.run(["capture"])
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    monkeypatch.setenv("BACKUP_STATE_DIR", str(state))
    with directory(state) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(BlockingIOError):
            backup.run(["capture"])
    state.chmod(0o755)
    with pytest.raises(ValueError, match="Private"):
        backup.run(["capture"])
    monkeypatch.setenv("ARCHIVE_DATABASE_URL", "forbidden")
    with pytest.raises(ValueError, match="scope"):
        backup.run(["capture"])


def test_separate_journal_cannot_regress(tmp_path: Path) -> None:
    initial = {"id": "one", "revision": 5, "blocked": ["a"], "erased": ["b"]}
    with directory(tmp_path) as folder:
        backup.save_journal(tmp_path, folder, initial)
        invalid: list[dict[str, object]] = [
            {"id": "other"},
            {"revision": 4},
            {"blocked": []},
            {"revision": 6, "erased": []},
        ]
        for changes in invalid:
            with pytest.raises(ValueError):
                backup.save_journal(tmp_path, folder, initial | changes)
        assert json.loads((tmp_path / "journal.json").read_bytes()) == initial


def test_staging_rejects_links(tmp_path: Path) -> None:
    vault = tmp_path / "source"
    vault.mkdir()
    external = tmp_path / "private"
    external.write_bytes(b"secret-marker")
    link = vault / "link"
    link.symlink_to(external)
    with pytest.raises(ValueError):
        recovery.tree(vault, copy_to=tmp_path / "stage")
    assert not list((tmp_path / "stage").iterdir())
    link.unlink()
    link.hardlink_to(external)
    with pytest.raises(ValueError):
        recovery.tree(vault, copy_to=tmp_path / "again")


def test_s3_and_retention_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    password = tmp_path / "key"
    password.touch(mode=0o600)
    monkeypatch.setenv("RESTIC_PASSWORD_FILE", str(password))
    monkeypatch.setenv("TEST_DATABASE_URL", "forbidden")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "synthetic")
    for address in (
        "s3:http://example.invalid/bucket",
        "s3:https://user@example.invalid/bucket",
        "relative",
    ):
        monkeypatch.setenv("RESTIC_REPOSITORY", address)
        with pytest.raises(ValueError):
            Repository()
    monkeypatch.setenv("RESTIC_REPOSITORY", "s3:https://example.invalid/bucket")
    repo = Repository()
    assert (
        "TEST_DATABASE_URL" not in repo.env
        and repo.env["AWS_SECRET_ACCESS_KEY"] == "synthetic"
    )
    with patch.object(repo, "command", return_value=b"[]") as command:
        repo.rotate()
        args = command.call_args.args
        assert args[:7] == (
            "forget",
            "--host",
            "second-brain-test",
            "--tag",
            "second-brain-verified",
            "--group-by",
            "host",
        )
        assert args[7:] == (
            "--keep-hourly",
            "24",
            "--keep-daily",
            "14",
            "--keep-weekly",
            "8",
            "--keep-monthly",
            "12",
            "--prune",
        )
    password.chmod(0o644)
    with pytest.raises(ValueError, match="Unsafe"):
        Repository()


@pytest.mark.parametrize(
    "failure",
    ["none", "inactive", "capture", "publish", "resume", "overlap", "link", "missing"],
)
def test_timer_resumes_before_upload(tmp_path: Path, failure: str) -> None:
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    log = tmp_path / "calls"
    for name in ("systemctl", "docker"):
        binary = tmp_path / name
        binary.write_text("""#!/bin/bash
echo "$*" >> "$CALLS"
echo secret-marker >&2
case "$*" in
    *" ps "*) [[ $FAILURE == inactive ]] || echo running ;;
    *" start bot") [[ $FAILURE != resume ]] ;;
    *" capture") [[ $FAILURE != capture ]] ;;
    *" publish") [[ $FAILURE != publish ]] ;;
esac
""")
        binary.chmod(0o700)
    variables = {
        f"BACKUP_{name}": "synthetic"
        for name in [
            "IMAGE",
            "KEY",
            "STATE",
            "SECRETS",
            "DB_NETWORK",
            "VAULT",
            "JOURNAL",
            "JOURNAL_PATH",
            "MERGES",
            "MERGES_PATH",
            "CONFIG",
            "REVISION",
        ]
    }
    for name in (
        "STATE",
        "SECRETS",
        "VAULT",
        "JOURNAL",
        "MERGES",
        "CONFIG",
        "REPOSITORY_DIR",
    ):
        host = tmp_path / name
        host.mkdir(mode=0o700)
        variables["BACKUP_" + name] = str(host)
    for kind in ("source", "repository"):
        (tmp_path / "SECRETS" / f"{kind}.env").touch(mode=0o600)
    variables["BACKUP_VAULT_PATH"] = "/different"
    key = tmp_path / "key"
    key.touch(mode=0o600)
    variables["BACKUP_KEY"] = str(key)
    if failure == "overlap":
        variables["BACKUP_KEY"] = str(key.rename(tmp_path / "REPOSITORY_DIR/key"))
    if failure == "link":
        link = tmp_path / "symlink"
        link.symlink_to(tmp_path / "VAULT")
        variables["BACKUP_VAULT"] = str(link)
    if failure == "missing":
        variables["BACKUP_STATE"] = str(tmp_path / "secret-marker")
    result = subprocess.run(
        ["bash", "scripts/backup.sh"],
        check=False,
        env=variables
        | {
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "BACKUP_SPOOL": str(spool),
            "BACKUP_UID": str(os.getuid()),
            "FAILURE": failure,
            "CALLS": str(log),
        },
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == (failure == "none")
    assert "secret-marker" not in result.stderr + result.stdout
    assert not list(spool.iterdir())
    if failure in ("overlap", "link", "missing"):
        assert not log.exists()
        assert json.loads(result.stderr)["stage"] == "preflight"
        return
    calls = log.read_text()
    if failure == "inactive":
        assert "stop" not in calls and "start" not in calls
        return
    assert (
        calls.index("stop syncthing")
        < calls.index("stop -t")
        < calls.index(" capture")
        < calls.index("start bot")
        < calls.index("start syncthing")
    )
    assert "dst=/different,readonly" in calls
    if failure in ("capture", "resume"):
        assert " publish" not in calls
    else:
        assert calls.index("start syncthing") < calls.index(" publish")
        publish = calls.split("start syncthing")[-1]
        assert "source.env" not in publish and "/vault" not in publish
