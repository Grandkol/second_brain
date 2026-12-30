import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from second_brain import versions
from second_brain.archive_paths import directory
from second_brain.bot import _safe_diagnostic
from second_brain.task_files import documents
from second_brain.task_write import replace_document
from second_brain.undo import remove_note


def test_conflicting_task_without_same_uuid_blocks_original(tmp_path: Path) -> None:
    original = tmp_path / "Plan.md"
    original.write_text(f"---\nid: {uuid4()}\ntype: task\nstatus: active\n---\nPlan")
    assert documents(tmp_path)[0].task
    (tmp_path / "plan.sync-conflict-20261230-000000-OTHER.md").write_text(
        "Edited without YAML"
    )
    assert documents(tmp_path)[0].problem


def test_diagnostics_drop_stack_and_unsafe_names() -> None:
    record = logging.LogRecord(
        "aiogram.event", logging.WARNING, "", 0, "secret-marker", (), None
    )
    record.stack_info = "secret-marker"
    assert _safe_diagnostic(record)
    assert "secret-marker" not in logging.Formatter().format(record)


def test_durable_history_and_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "store"
    vault.mkdir()
    folder = tmp_path / "versions"
    folder.mkdir(mode=0o700)
    monkeypatch.setenv("VAULT_HISTORY_DIR", str(folder))
    monkeypatch.setenv("TEST_VAULT_PATH", str(vault))
    path = Path("test.md")
    (vault / path).write_bytes(b"first")
    replace_document(vault, path, b"first", b"next")
    remove_note(vault, path, b"next", ".undo")
    now = datetime.now(UTC)
    versions.expire(vault, now + timedelta(days=89))
    with directory(folder) as fd:
        assert {versions.read(fd, item.name) for item in folder.iterdir()} == {
            (path, b"first"),
            (path, b"next"),
        }
    (folder / "foreign").touch()
    versions.expire(vault, now + timedelta(days=91))
    assert [item.name for item in folder.iterdir()] == ["foreign"]
    (vault / path).write_bytes(b"protected")
    for value in (vault, tmp_path / "missing"):
        monkeypatch.setenv("VAULT_HISTORY_DIR", str(value))
        with pytest.raises(OSError):
            replace_document(vault, path, b"protected", b"changed")
        assert (vault / path).read_bytes() == b"protected"


def test_conflict_blocks_replace_and_delete(tmp_path: Path) -> None:
    path = Path("test.md")
    (tmp_path / path).write_bytes(b"first")
    (tmp_path / "Test.sync-conflict-123.md").write_bytes(b"other")
    with pytest.raises(OSError):
        replace_document(tmp_path, path, b"first", b"new")
    with pytest.raises(OSError):
        remove_note(tmp_path, path, b"first", ".undo")
    assert (tmp_path / path).read_bytes() == b"first"


def test_watchdog_debounces_repeats_and_retries_delivery(tmp_path: Path) -> None:
    from unittest.mock import call, patch

    from second_brain import watchdog

    state = tmp_path / "state"
    with patch.object(watchdog, "notify") as send:
        watchdog.update(state, {"bot"}, 1, send=True)
        send.assert_not_called()
        send.side_effect = OSError("unavailable")
        with pytest.raises(OSError):
            watchdog.update(state, {"bot"}, 2, send=True)
        send.side_effect = None
        watchdog.update(state, {"bot"}, 3, send=True)
        watchdog.update(state, {"bot"}, 4, send=True)
        watchdog.update(state, {"bot"}, 3604, send=True)
        watchdog.update(state, set(), 3605, send=True)
        watchdog.update(state, {"memory"}, 3606, send=True)
        watchdog.update(state, {"memory"}, 3607, send=True)
        assert send.call_args_list == [
            call(["bot"]),
            call(["bot"]),
            call(["bot"]),
            call([]),
        ]
        watchdog.update(state, {"memory"}, 3608, send=True)
        send.assert_called_with(["memory"])


def test_watchdog_does_not_log_command_secrets(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from unittest.mock import patch

    from second_brain import watchdog

    with patch.object(watchdog, "probe", side_effect=ValueError("secret-marker")):
        assert watchdog.main() == 2
    assert "secret-marker" not in capsys.readouterr().out


def test_watchdog_alert_contains_only_known_codes() -> None:
    import json
    from unittest.mock import patch

    from second_brain import watchdog

    with (
        patch.dict(
            "os.environ",
            {
                "TELEGRAM_OWNER_ID": "123",
                "TELEGRAM_BOT_TOKEN": "test",
                "OTHER": "secret-marker",
            },
        ),
        patch("http.client.HTTPSConnection") as https,
    ):
        client = https.return_value
        client.getresponse.return_value.status = 200
        client.getresponse.return_value.read.return_value = b'{"ok":true}'
        watchdog.notify(["database"])
        data = json.loads(client.request.call_args.args[2])
        assert data == {
            "chat_id": 123,
            "text": "Second Brain · Проверьте стенд\n" + watchdog.LABELS["database"],
        }


def test_probe_survives_missing_vault_and_stopped_bot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import patch

    from second_brain import watchdog

    monkeypatch.setenv("BACKUP_STATE", str(tmp_path))
    monkeypatch.delenv("MONITOR_HEARTBEAT_URL", raising=False)
    with (
        patch.object(watchdog, "VAULT", tmp_path / "absent"),
        patch.object(watchdog, "unit", return_value="inactive"),
        patch.object(watchdog, "output", side_effect=OSError("unavailable")),
    ):
        assert {"vault", "bot", "sync", "backup"} <= watchdog.probe(0)


def test_changed_incident_is_not_recovery(tmp_path: Path) -> None:
    from unittest.mock import call, patch

    from second_brain import watchdog

    state = tmp_path / "state"
    with patch.object(watchdog, "notify") as send:
        for i, issue in enumerate(["database", "database", "bot", "bot"]):
            watchdog.update(state, {issue}, i, send=True)
        assert send.call_args_list == [call(["database"]), call(["bot"])]


def test_corrupt_history_does_not_block_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "store"
    vault.mkdir()
    folder = tmp_path / "versions"
    folder.mkdir(mode=0o700)
    monkeypatch.setenv("VAULT_HISTORY_DIR", str(folder))
    monkeypatch.setenv("TEST_VAULT_PATH", str(vault))
    path = Path("test.md")
    versions.preserve(vault, path, b"first")
    versions.preserve(vault, path, b"second")
    damaged = next(folder.iterdir())
    damaged.write_bytes(b"corrupt")
    versions.expire(vault, datetime.now(UTC) + timedelta(days=91))
    assert list(folder.glob("*.sbv")) == [damaged]
    assert not versions.healthy(vault)
