import subprocess
import sys
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from shutil import copyfile
from unittest.mock import patch

import psycopg
import pytest

from tests.integration.scenario import DB, Scenario
from tests.test_capture import OWNER, incoming

pytestmark = pytest.mark.usefixtures("database")


def copies(tmp_path: Path) -> tuple[Scenario, Path, Path]:
    server, desktop = tmp_path / "server", tmp_path / "desktop"
    server.mkdir()
    desktop.mkdir()
    app = Scenario(server)
    app.message("/task Завтра в 15:00 проверить сервер")
    (published,) = server.rglob("*.md")
    peer = copyfile(published, desktop / "Проверка.md")
    return app, published, peer


def proof(path: Path) -> str:
    return subprocess.check_output(
        [sys.executable, "-m", "second_brain.sync_proof", str(path)], text=True
    ).strip()


@pytest.mark.parametrize("confirmed", [False, True])
def test_scan_rechecks_stale_read_after_telegram_edit(
    tmp_path: Path, confirmed: bool
) -> None:
    from second_brain import task_sync
    from second_brain.task_files import documents

    app, server, peer = copies(tmp_path)
    if confirmed:
        app.message(proof(peer), 3)
    args = DB, app.vault, app.bot.id, OWNER
    task_sync.scan(*args, app.now, False)
    stale = documents(app.vault)
    # The scan read the file before the writer committed and acquired the lock after it.
    app.reschedule(app.messages[0], "На завтра")
    saved = server.read_bytes()
    assert saved != peer.read_bytes()
    now = app.now + timedelta(seconds=3)
    with patch.object(task_sync, "scheduled", return_value=stale):
        allowed, settling, warnings = task_sync.scan(*args, now, False)
    assert not warnings
    assert settling and not allowed
    assert server.read_bytes() == saved
    app.restart()
    with psycopg.connect(DB) as db:
        assert db.execute(
            "SELECT conflict,version,local_edit FROM task_heads"
        ).fetchall() == [(None, sha256(saved).hexdigest(), True)]
    assert not app.tick("2026-10-06T12:00Z")
    assert len(app.tick("2026-10-07T12:00Z")) == 1
    assert not app.tick("2026-10-07T12:01Z")


def test_rename_during_scan_keeps_other_reminder_on_time(tmp_path: Path) -> None:
    from second_brain import task_sync
    from second_brain.task_files import documents

    app, server, _ = copies(tmp_path)
    app.message("/task Завтра в 15:00 проверить почту", 3)
    assert not app.tick("2026-10-06T11:59Z")
    stale = documents(app.vault)
    app.reschedule(app.messages[0], "На завтра")
    moved = server.rename(server.with_name("Перенесено.md"))
    saved = moved.read_bytes()
    with patch.object(task_sync, "scheduled", return_value=stale):
        (signal,) = app.tick("2026-10-06T12:00Z")
    assert "почту" in signal.text
    assert not app.tick("2026-10-06T12:00:01Z")
    assert not app.tick("2026-10-06T12:00:04Z")
    assert not server.exists() and moved.read_bytes() == saved
    with psycopg.connect(DB) as db:
        assert db.execute(
            "SELECT path,conflict FROM task_heads WHERE local_edit"
        ).fetchall() == [(str(moved.relative_to(app.vault)), None)]


def test_two_copies_must_match_before_confirming_common_snapshot(
    tmp_path: Path,
) -> None:
    app, server, peer = copies(tmp_path)
    initial = peer.read_bytes()
    command = proof(peer)
    assert command == f"/sync {app.read()['id']} {sha256(initial).hexdigest()}"
    assert initial == peer.read_bytes()
    app.feed(
        incoming(
            text=command,
            **{"from": {"id": OWNER + 1, "is_bot": False, "first_name": "Test"}},
        )
    )
    assert len(app.messages) == 1
    assert "Общая версия подтверждена" in app.message(command, 3).text
    app.reschedule(app.messages[0], "На завтра")
    app.restart()
    assert "не совпадают" in app.message(command, 4).text
    copyfile(server, peer)
    assert "Общая версия подтверждена" in app.message(proof(peer), 5).text


@pytest.mark.parametrize("base", ["unknown", "common", "lost"])
def test_divergent_versions_survive_restart_and_reordered_delivery(
    tmp_path: Path, base: str
) -> None:
    app, server, peer = copies(tmp_path)
    task_id = app.read()["id"]
    common = sha256(peer.read_bytes()).hexdigest()
    if base != "unknown":
        app.message(proof(peer), 3)
    app.reschedule(app.messages[0], "На завтра")
    card = app.messages[-1]
    local = server.read_bytes()
    if base == "lost":
        # Simulate a partial restore, retaining the hash but losing the shared bytes.
        with psycopg.connect(DB) as db:
            db.execute("DELETE FROM task_versions WHERE version=%s", (common,))
    peer.write_text(peer.read_text().replace("сервер", "отчёт"))
    remote = peer.read_bytes()
    copyfile(peer, server)
    app.restart()
    app.tick("2026-10-06T01:00Z")
    if base == "common":
        assert server.read_bytes() == local.replace("сервер".encode(), "отчёт".encode())
        copyfile(server, peer)
        assert not app.tick("2026-10-06T01:01Z")
        assert server.read_bytes() == peer.read_bytes()
        report = app.message(f"/sync {task_id}", 4).text
        for raw in (local, remote):
            assert sha256(raw).hexdigest() in report
        return
    assert "приостановлена" in app.messages[-1].text
    assert "нет общей версии" in app.messages[-1].text
    assert server.read_bytes() == remote
    server.write_bytes(local)
    app.restart()
    app.click(card, "Выполнено")
    assert server.read_bytes() == local
    assert not app.tick("2026-10-07T12:00Z")
    assert "Нет задач" in app.message("/tasks", 5).text
    report = app.message(f"/sync {task_id}", 4).text
    assert (
        f"Общая версия — {common if base == 'common' else 'не подтверждена'}" in report
    )
    for raw in (local, remote):
        assert sha256(raw).hexdigest() in report


def test_new_task_survives_rename_missed_events_and_deadline_change(
    tmp_path: Path,
) -> None:
    desktop, vault = tmp_path / "desktop", tmp_path / "server"
    desktop.mkdir()
    vault.mkdir()
    app = Scenario(vault)
    template = """---
type: task
source: obsidian
created: "2026-10-05T05:30:00+00:00"
status: active
private: true
project: Проект   # keep
due: "2026-10-06T15:00"
timezone: Europe/Moscow
reminders: [due]
---
Отчёт  """
    peer = desktop / "Отчёт.md"
    peer.write_bytes(template.replace("\n", "\r\n").encode())
    path = copyfile(peer, vault / peer.name)
    before = path.read_bytes()
    assert not app.tick("2026-10-06T00:31+03:00")
    assert path.read_bytes() == before
    assert not app.tick("2026-10-06T00:31:02+03:00", workers=2)
    task_id = app.read()["id"]
    assert path.read_bytes().replace(f"id: {task_id}\r\n".encode(), b"") == before
    copyfile(path, peer)
    app.message(proof(peer), 3)
    peer.write_text(
        peer.read_text().replace("Отчёт", "Доклад").replace("15:00", "16:00")
    )
    folder = vault / "Работа"
    folder.mkdir()
    moved = path.rename(folder / "Новое имя.md")
    moved.write_text("---\ntype: task\n")
    assert not app.tick("2026-10-06T11:58Z")
    copyfile(peer, moved)
    app.restart()
    assert not app.tick("2026-10-06T11:59Z")
    assert not app.tick("2026-10-06T12:00Z")
    assert app.read()["id"] == task_id
    page = app.message("/tasks", 4)
    listing = page.text
    assert listing.count("Доклад") == 1 and "16:00" in listing
    card = app.open_task(page)
    assert "Доклад" in card.text and "16:00" in card.text
    (signal,) = app.tick("2026-10-06T13:00Z")
    assert "Доклад" in signal.text
    moved.write_text(peer.read_text().replace("Доклад", "Описание"))
    app.restart()
    assert not app.tick("2026-10-06T13:01Z")
    assert not app.tick("2026-10-06T13:02Z")
    assert "Описание" in app.message("/tasks", 6).text
    app.click(card, "Выполнено")
    assert "Описание" in app.messages[-1].text
    app.click(app.messages[-1], "Выполнено")
    assert 'status: "completed"' in moved.read_text()
    assert "private: true\nproject: Проект   # keep" in moved.read_text()


@pytest.mark.parametrize("variant", ["duplicate", "conflict", "invalid", "missing_id"])
def test_uncertain_identity_stops_writes_and_signals(
    tmp_path: Path, variant: str
) -> None:
    app, path, peer = copies(tmp_path)
    task_id = app.read()["id"]
    if variant in ("duplicate", "conflict"):
        extra = path.with_name(
            "Отчёт.sync-conflict-20261006-090000-DEVICE.md"
            if variant == "conflict"
            else "Отчёт.md"
        )
        extra.write_text(path.read_text().replace("проверить", "поправить"))
    elif variant == "invalid":
        path.write_text(path.read_text().replace("15:00", "33:30"))
    else:
        path.write_text(path.read_text().replace(f"id: {task_id}\n", ""))
    before = {file: file.read_bytes() for file in app.vault.rglob("*.md")}
    app.restart()
    (warning,) = app.tick("2026-10-06T11:59Z")
    assert "Проверьте" in warning.text
    assert "подтверждена" not in app.message(proof(peer), 4).text
    assert not app.tick("2026-10-06T12:00Z")
    assert "Нет задач" in app.message("/tasks", 5).text
    app.click(app.messages[0], "Выполнено")
    assert all(file.read_bytes() == raw for file, raw in before.items())


def test_only_explicit_task_documents_are_imported(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    digest = tmp_path / "Сводки" / "Задачи.md"
    digest.parent.mkdir()
    header = "---\ntype: task\nstatus: active\n---\nКопия"
    digest.write_text(header)
    (tmp_path / "note.md").write_text("- [ ] Поручение")
    (tmp_path / "sample.md").write_text(header.replace("type: task", "type: digest"))
    (tmp_path / "Отчёт.sync-conflict-20261006-090000-DEVICE.md").write_text(header)
    before = {file: file.read_bytes() for file in tmp_path.rglob("*.md")}
    app.restart()
    app.tick("2026-10-06T11:50Z")
    assert "Нет задач" in app.message("/tasks", 5).text
    assert all(file.read_bytes() == raw for file, raw in before.items())


@pytest.mark.parametrize("scope", ["vault", "folder"])
def test_outage_pauses_delivery_without_forgetting_tasks(
    tmp_path: Path, scope: str
) -> None:
    app, path, _ = copies(tmp_path)
    app.message("/task Завтра в 15:00 позвонить", 3)
    root = path.parent if scope == "folder" else app.vault
    away = root.rename(tmp_path / "offline")
    (warning,) = app.tick("2026-10-06T07:00Z")
    assert "недоступ" in warning.text and "Сводка" not in warning.text
    app.restart()
    assert not app.tick("2026-10-06T11:59Z")
    away.rename(root)
    (recovered,) = app.tick("2026-10-06T11:59:40Z")
    assert (
        recovered.text.count("проверить сервер") == 1
        and recovered.text.count("позвонить") == 1
    )
    assert not app.tick("2026-10-06T11:59:41Z")
    cards = app.tick("2026-10-06T12:00Z")
    assert len(cards) == 2 and all("Сейчас · 15:00" in card.text for card in cards)
    assert sum("позвонить" in card.text for card in cards) == 1
    assert sum("проверить сервер" in card.text for card in cards) == 1
    assert not app.tick("2026-10-06T12:00:20Z")


def test_deletion_wins_over_stale_button_and_late_copy(tmp_path: Path) -> None:
    app, path, peer = copies(tmp_path)
    path.unlink()
    app.restart()
    assert not app.tick("2026-10-06T11:59Z")
    app.click(app.messages[0], "Перенести срок")
    assert not path.exists()
    copyfile(peer, path)
    app.restart()
    app.tick("2026-10-06T11:59:30Z")
    assert "удален" in app.messages[-1].text
    assert not app.tick("2026-10-06T12:00Z")
    app.click(app.messages[0], "Перенести срок")
    assert path.read_bytes() == peer.read_bytes()


@pytest.mark.parametrize("status", ["cancelled", "completed"])
def test_offline_close_before_deadline(tmp_path: Path, status: str) -> None:
    app, path, peer = copies(tmp_path)
    peer.write_text(peer.read_text().replace("status: active", f"status: {status}"))
    copyfile(peer, path)
    app.restart()
    assert not app.tick("2026-10-06T11:59Z")
    assert "Нет задач" in app.message("/tasks", 3).text
    assert not app.tick("2026-10-06T12:00Z")


def test_uuid_requires_write_access_and_keeps_previous_version(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    path = tmp_path / "Защищено.md"
    raw = b"---\ntype: task\nstatus: active\n---\nTest"
    path.write_bytes(raw)
    path.chmod(0o400)
    app.restart()
    app.tick("2026-10-06T11:58Z")
    assert path.read_bytes() == raw
    assert "Проверьте" in app.messages[-1].text
    path.chmod(0o600)
    app.tick("2026-10-06T11:59Z")
    task_id = app.read()["id"]
    assert sha256(raw).hexdigest() in app.message(f"/sync {task_id}", 3).text


def test_offline_deletion_conflicts_with_unshared_move(tmp_path: Path) -> None:
    app, server, peer = copies(tmp_path)
    task_id = app.read()["id"]
    common = sha256(peer.read_bytes()).hexdigest()
    app.message(proof(peer), 3)
    peer.unlink()
    app.reschedule(app.messages[0], "На завтра")
    card = app.messages[-1]
    assert app.read()["due"] == "2026-10-07T15:00"
    moved = sha256(server.read_bytes()).hexdigest()
    server.unlink()
    app.restart()
    (warning,) = app.tick("2026-10-06T11:59Z")
    assert "удаление и правку" in warning.text and f"/sync {task_id}" in warning.text
    app.click(card, "Выполнено")
    app.restart()
    report = app.message(f"/sync {task_id}", 4).text
    assert common in report and moved in report
    assert "Нет задач" in app.message("/tasks", 5).text
    assert not app.tick("2026-10-06T12:00Z")
    assert not app.tick("2026-10-07T12:00Z")
    assert not server.exists() and not peer.exists()


def test_uuid_collision_with_note_blocks_edit_and_proof(tmp_path: Path) -> None:
    app, server, peer = copies(tmp_path)
    (server.parent / "note.md").write_text(f"---\nid: {app.read()['id']}\n---\nЗаметка")
    app.click(app.messages[0], "Выполнено")
    assert server.read_bytes() == peer.read_bytes()
    assert "Проверьте UUID" in app.message(proof(peer), 4).text
    app.tick("2026-10-06T01:00Z")
    assert "повтор UUID" in app.tick("2026-10-06T01:01Z")[0].text
