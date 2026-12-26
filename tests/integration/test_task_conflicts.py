from hashlib import sha256
from pathlib import Path
from shutil import copyfile

import pytest

from tests.disk import fail_directory_sync
from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_obsidian import copies, proof
from tests.test_capture import OWNER, incoming

pytestmark = pytest.mark.usefixtures("database")


def reschedule(app: Scenario, date: str) -> None:
    app.reschedule(app.messages[0], "Выбрать дату")
    app.feed(
        incoming(
            text=date,
            message_id=7,
            reply_to_message=incoming(message_id=100 + len(app.messages)).message,
        )
    )
    app.click(app.messages[-1], "Применить")


@pytest.mark.parametrize("first", ["telegram", "obsidian"])
def test_identical_move_preserves_description_and_properties(
    tmp_path: Path, first: str
) -> None:
    app, path, peer = copies(tmp_path)
    app.message(proof(peer), 3)

    def edit() -> None:
        peer.write_text(
            peer.read_text()
            .replace("T15:00", "T16:00")
            .replace("status: active", "project: Первый   # keep\nstatus: active")
            + "\nОписание  "
        )

    if first == "obsidian":
        edit()
    reschedule(app, "2026-10-06 16:00")
    if first == "telegram":
        edit()
    copyfile(peer, path)
    app.restart()
    assert not app.tick("2026-10-06T01:00Z")
    assert path.read_bytes() == peer.read_bytes()
    assert not app.tick("2026-10-06T12:00Z")
    (card,) = app.tick("2026-10-06T13:00Z")
    assert "Описание" in card.text


def dispute(
    tmp_path: Path, at: str = "2026-10-06 16:00"
) -> tuple[Scenario, Path, Path, bytes]:
    app, path, peer = copies(tmp_path)
    app.message(proof(peer), 3)
    reschedule(app, at)
    local = path.read_bytes()
    peer.write_text(
        peer.read_text()
        .replace("T15:00", "T14:00")
        .replace("status: active", "project: Первый   # keep\nstatus: active")
        + "\nОписание  "
    )
    copyfile(peer, path)
    app.restart()
    return app, path, peer, local


def test_disputed_times_warn_once_before_explicit_later_choice(tmp_path: Path) -> None:
    app, path, peer, local = dispute(tmp_path)
    task_id = app.read()["id"]
    (prompt,) = app.tick("2026-10-06T01:00Z")
    assert all(
        value in prompt.text
        for value in ("Telegram", "16:00", "Obsidian", "14:00", "Конфликт")
    )
    app.restart()
    assert not app.tick("2026-10-06T10:59Z")
    (warning,) = app.tick("2026-10-06T11:00Z", workers=2)
    assert "Конфликт" in warning.text and "14:00" in warning.text
    assert not app.tick("2026-10-06T11:01Z")
    app.click(prompt, "Оставить Telegram", sender=OWNER + 1)
    assert path.read_bytes() == peer.read_bytes()
    app.click(warning, "Оставить Telegram")
    assert "16:00" in app.messages[-1].text
    remote = peer.read_bytes()
    assert "project: Первый   # keep" in path.read_text()
    assert path.read_text().endswith("Описание  ")
    assert app.read()["due"] == "2026-10-06T16:00"
    copyfile(path, peer)
    app.click(prompt, "Оставить Obsidian")
    assert path.read_bytes() == peer.read_bytes()
    report = app.message(f"/sync {task_id}", 8).text
    for raw in (remote, local):
        assert sha256(raw).hexdigest() in report
    assert not app.tick("2026-10-06T12:00Z")
    (card,) = app.tick("2026-10-06T13:00Z", workers=2)
    assert "Сейчас · 16:00" in card.text and "16:00" in card.text
    assert not app.tick("2026-10-06T13:01Z")


@pytest.mark.parametrize(
    ("button", "label", "choice"),
    [
        ("Выполнено", "выполнена", "Telegram"),
        ("Отменить задачу", "отменена", "Obsidian"),
    ],
    ids=["completed", "cancelled"],
)
def test_closure_and_move_require_precise_choice(
    tmp_path: Path, button: str, label: str, choice: str
) -> None:
    app, path, peer = copies(tmp_path)
    app.message(proof(peer), 3)
    app.click(app.messages[0], button)
    if button == "Отменить задачу":
        app.click(app.messages[-1], "Подтвердить отмену")
    peer.write_text(peer.read_text().replace("T15:00", "T16:00") + "\nНовые данные")
    copyfile(peer, path)
    app.restart()
    (prompt,) = app.tick("2026-10-06T01:00Z")
    assert all(value in prompt.text for value in (label, "активна", "16:00"))
    app.click(app.messages[0], "Выполнено")
    assert path.read_bytes() == peer.read_bytes()
    (warning,) = app.tick("2026-10-06T12:00Z")
    assert "Конфликт" in warning.text
    app.click(prompt, "Оставить " + choice)
    assert path.read_text().endswith("Новые данные")
    if choice == "Telegram":
        assert (
            app.read()["status"] == "completed"
            and app.read()["due"] == "2026-10-06T15:00"
        )
        assert not app.tick("2026-10-06T13:00Z")
    else:
        assert app.read()["status"] == "active"
        (signal,) = app.tick("2026-10-06T13:00Z")
        assert "Сейчас · 16:00" in signal.text


@pytest.mark.parametrize("choice", ["Telegram", "Obsidian"])
def test_description_as_one_field_keeps_independent_user_properties(
    tmp_path: Path, choice: str
) -> None:
    app, path, peer = copies(tmp_path)
    app.message(proof(peer), 3)
    path.write_text(
        path.read_text().replace(
            "status: active",
            "department: Проект  # keep\npriority: высокая\nstatus: active",
        )
        + "\nРабота"
    )
    app.restart()
    app.tick("2026-10-06T01:00Z")
    app.click(app.messages[0], "Выполнено")
    app.reschedule(app.messages[-1], "На завтра")
    peer.write_text(
        peer.read_text().replace(
            "status: active", "tags: [метка]   # keep\npriority: низкая\nstatus: active"
        )
        + "\nДом"
    )
    copyfile(peer, path)
    app.restart()
    (prompt,) = app.tick("2026-10-06T01:01Z")
    assert all(value in prompt.text for value in ("Работа", "Дом", "высокая", "низкая"))
    app.click(prompt, "Оставить " + choice)
    assert "department: Проект  # keep" in path.read_text()
    assert "tags: [метка]   # keep" in path.read_text()
    assert app.read()["priority"] == ("высокая" if choice == "Telegram" else "низкая")
    assert app.read()["body"] == "Завтра в 15:00 проверить сервер\n" + (
        "Работа" if choice == "Telegram" else "Дом"
    )
    assert app.read()["due"] == "2026-10-07T15:00"
    copyfile(path, peer)
    assert not app.tick("2026-10-06T12:00Z")
    assert len(app.tick("2026-10-07T12:00Z")) == 1


@pytest.mark.parametrize(
    "event", ["third_edit", "moved", "ambiguous", "readonly", "crash"]
)
def test_choice_checks_both_versions_and_recovers_publication(
    tmp_path: Path, event: str
) -> None:
    app, path, peer, _ = dispute(tmp_path)
    (prompt,) = app.tick("2026-10-06T01:00Z")
    if event == "third_edit":
        path.write_text(path.read_text().replace("T14:00", "T17:00"))
    if event == "moved":
        path = path.rename(path.with_name("Другая.md"))
    if event == "ambiguous":
        copyfile(peer, path.with_name("Дубликат.md"))
    if event == "readonly":
        path.chmod(0o400)
    before = path.read_bytes()
    if event == "crash":
        with fail_directory_sync(path.parent, OSError()):
            app.click(prompt, "Оставить Telegram")
        assert "Не удалось" in app.messages[-1].text
        assert app.read()["due"] == "2026-10-06T16:00"
        inode = path.stat().st_ino
        app.restart()
        app.restart()
        assert path.stat().st_ino == inode
        assert not app.tick("2026-10-06T11:00Z")
        assert len(app.tick("2026-10-06T13:00Z")) == 1
        return
    app.click(
        prompt, "Оставить Obsidian" if event == "readonly" else "Оставить Telegram"
    )
    assert path.read_bytes() == before
    assert "Не удалось" in app.messages[-1].text
    if event == "third_edit":
        app.restart()
        (fresh,) = app.tick("2026-10-06T01:01Z")
        assert "17:00" in fresh.text
        app.click(fresh, "Оставить Obsidian")
        assert app.read()["due"] == "2026-10-06T17:00"
        assert not app.tick("2026-10-06T13:00Z")
        assert len(app.tick("2026-10-06T14:00Z")) == 1


def test_date_without_hour_warns_at_owner_digest_time(tmp_path: Path) -> None:
    app, _, _, _ = dispute(tmp_path, "2026-10-06")
    app.message("/settings 09:30 Europe/Moscow", 9)
    (prompt,) = app.tick("2026-10-06T01:00Z")
    assert "Конфликт" in prompt.text
    assert not app.tick("2026-10-06T06:29Z")
    messages = app.tick("2026-10-06T06:30Z")
    assert len([m for m in messages if "Конфликт" in m.text]) == 1
    assert not app.tick("2026-10-06T11:00Z")


def test_late_conflict_remains_for_missed_summary(tmp_path: Path) -> None:
    app, _, _, _ = dispute(tmp_path)
    (missed,) = app.tick("2026-10-06T11:00:20Z", workers=2)
    assert all(
        value in missed.text for value in ("Пропущенные", "Конфликт", "14:00", "16:00")
    )
    app.restart()
    assert not app.tick("2026-10-06T11:01Z")
    app.click(missed, "Оставить Telegram")
    (normal,) = app.tick("2026-10-06T13:00Z")
    assert "16:00" in normal.text and "Конфликт" not in normal.text


def test_delayed_server_copy_cannot_undo_merged_offline_change(tmp_path: Path) -> None:
    app, path, peer = copies(tmp_path)
    app.message(proof(peer), 3)
    peer.write_text(peer.read_text().replace("сервер", "отчёт"))
    reschedule(app, "2026-10-06 16:00")
    delayed = path.read_bytes()
    copyfile(peer, path)
    path.chmod(0o400)
    app.restart()
    (warning,) = app.tick("2026-10-06T01:00Z")
    assert "прав" in warning.text and path.read_bytes() == peer.read_bytes()
    path.chmod(0o600)
    assert not app.tick("2026-10-06T01:01Z")
    copyfile(path, peer)
    assert "отчёт" in path.read_text() and app.read()["due"] == "2026-10-06T16:00"
    agreed = app.read()
    path.write_bytes(delayed)
    app.restart()
    assert not app.tick("2026-10-06T01:02Z")
    assert app.read() == agreed
    copyfile(path, peer)
    assert "подтверждена" in app.message(proof(peer), 8).text
    inode = path.stat().st_ino
    assert not app.tick("2026-10-06T01:03Z")
    assert path.stat().st_ino == inode


def test_matching_edit_after_dispute_restores_schedule(tmp_path: Path) -> None:
    app, path, _, _ = dispute(tmp_path)
    (prompt,) = app.tick("2026-10-06T01:00Z")
    path.write_text(path.read_text().replace("T14:00", "T16:00"))
    app.tick("2026-10-06T01:01Z")
    assert not app.tick("2026-10-06T01:02Z")
    app.click(prompt, "Оставить Obsidian")
    assert "16:00" in visible(app.message("/today"))
    assert not app.tick("2026-10-06T11:00Z")
    assert len(app.tick("2026-10-06T13:00Z")) == 1


@pytest.mark.parametrize("same", [True, False], ids=["dispute", "independent"])
def test_series_moves_merge_by_original_date(tmp_path: Path, same: bool) -> None:
    from tests.integration.test_task_series import monday

    vault = tmp_path / "server"
    vault.mkdir()
    app = monday(vault)
    app.click(app.message("/task Каждый понедельник в 09:00 отчёт"), "Накопить все")
    app.click(app.messages[-1], "Выполнено")
    (path,) = vault.rglob("*.md")
    peer = copyfile(path, tmp_path / "peer.md")
    app.message(proof(peer), 3)
    app.tick("2026-10-10T01:00Z")
    app.reschedule(app.open_task(app.message("/week", 4)), "Выбрать дату")
    app.feed(
        incoming(
            text="2026-10-12 16:00",
            message_id=6,
            reply_to_message=incoming(message_id=100 + len(app.messages)).message,
        )
    )
    app.click(app.messages[-1], "Применить")
    assert "2026-10-12T09:00 moved" in path.read_text()
    day = 12 if same else 19
    peer.write_text(
        peer.read_text().replace(
            "]",
            ' , "2026-10-' + str(day) + "T09:00 moved 2026-10-" + str(day) + 'T14:00"]',
            1,
        )
    )
    copyfile(peer, path)
    app.restart()
    messages = app.tick("2026-10-10T01:02Z")
    if same:
        assert "Конфликт" in messages[0].text and "Пропущенные" not in messages[0].text
        assert not app.tick("2026-10-12T06:00Z")
        (warn,) = app.tick("2026-10-12T11:00Z")
        assert "Конфликт" in warn.text
        app.click(warn, "Оставить Telegram")
    else:
        assert not messages
        assert "2026-10-19T14:00" in path.read_text()
    assert "2026-10-12T16:00" in path.read_text()
    assert len(app.tick("2026-10-12T13:00Z")) == 1


def test_rejected_choice_prompt_survives_restart_without_deadline(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_outages import UnreliableTelegram

    app = UnreliableTelegram(tmp_path)
    old = app.message("/task Архив")
    (path,) = tmp_path.rglob("*.md")
    app.message(proof(path), 3)
    initial = path.read_text()
    path.write_text(initial + " Работа")
    app.tick("2026-10-06T01:00Z")
    app.tick("2026-10-06T01:01Z")
    app.click(old, "Выполнено")
    app.click(app.messages[-1], "Выполнено")
    path.write_text(initial + " Дом")
    app.restart()
    app.failure = "rejected"
    assert "Конфликт" in app.tick("2026-10-06T01:02Z")[0].text
    app.failure = ""
    app.restart()
    assert not app.tick("2026-10-06T01:03Z")
    (retry,) = app.tick("2026-10-06T01:03:30Z", workers=2)
    assert "Работа" in retry.text and "Дом" in retry.text
    app.click(retry, "Оставить Telegram")
    assert path.read_text().endswith(" Работа")
