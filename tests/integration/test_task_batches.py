import os
import re
from pathlib import Path
from shutil import copyfile
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest
from ruamel.yaml import YAML

from tests.integration.test_task_natural_dates import december
from tests.integration.test_task_obsidian import proof
from tests.integration.test_task_personal_time import answer
from tests.integration.test_task_privacy import Recognizer
from tests.test_capture import OWNER

pytestmark = pytest.mark.usefixtures("database")

PLAN = "Завтра в 10 позвонить, в 14 забрать заказ, вечером купить продукты, а в пятницу оплатить интернет"


def test_list_preview_and_cancellation_leave_existing_schedule(tmp_path: Path) -> None:
    app = december(tmp_path)
    app.message("/task Завтра в 11 проверить сервер", 1)
    original = app.read()
    preview = app.message(PLAN)
    for expected in (
        "1. Завтра в 10 позвонить\nСрок · 20.12.2026 10:00",
        "2. в 14 забрать заказ\nСрок · 20.12.2026 14:00",
        "3. вечером купить продукты\nСрок · 20.12.2026 20:00",
        "4. а в пятницу оплатить интернет\nСрок · 25.12.2026\nБез отдельного напоминания",
    ):
        assert expected in preview.text
    assert preview.text.count("Напоминание в срок") == 3
    app.restart()
    app.click(preview, "Создать все", sender=OWNER + 1)
    app.click(preview, "Создать все", group=True)
    assert app.messages[-1] == preview and app.read() == original
    app.click(preview, "Отмена")
    assert "отменено" in app.messages[-1].text
    app.click(preview, "Создать все")
    app.message(PLAN)
    app.restart()
    assert app.read() == original
    (digest,) = app.tick("2026-12-20T07:00Z")
    assert "Сводка" in digest.text and "позвонить" not in digest.text
    (reminder,) = app.tick("2026-12-20T08:00Z")
    assert "проверить сервер" in reminder.text


def test_edit_one_entry_through_restart_and_reject_stale_replies(
    tmp_path: Path,
) -> None:
    app = december(tmp_path)
    initial = app.message("/task " + PLAN)
    app.click(initial, "Изменить 2")
    assert "Ответьте" in app.messages[-1].text
    app.restart()
    answer(app, "в 25:00 забрать заказ", 102)
    invalid = app.messages[-1]
    assert "Такого времени нет" in invalid.text
    app.click(invalid, "Изменить 2")
    answer(app, "в 16:30 забрать посылку", 104, 21)
    edited = app.messages[-1]
    assert "2. в 16:30 забрать посылку\nСрок · 20.12.2026 16:30" in edited.text
    assert "14:00" not in edited.text
    for block in initial.text.split("\n\n"):
        if not block.startswith("2."):
            assert block in edited.text
    app.click(initial, "Создать все")
    answer(app, "завтра в 20 забрать товар", 102, 22)
    assert app.messages[-1] == edited
    app.click(edited, "Отмена")
    app.restart()
    assert not list(tmp_path.rglob("*.md"))


def task_files(vault: Path) -> dict[str, dict[str, object]]:
    files = {}
    for path in (vault / "Inbox").glob("*.md"):
        header, body = path.read_text()[4:].split("\n---\n", 1)
        info = YAML(typ="safe").load(header)
        assert info["type"] == "task" and body not in files
        files[body] = info
    return files


def test_confirm_preserves_original_and_delivers_independently(tmp_path: Path) -> None:
    app = december(tmp_path)
    preview = app.message(PLAN)
    app.click(preview, "Изменить 2")
    answer(app, "в 16:30 забрать посылку", 102)
    edited = app.messages[-1]
    app.restart()
    app.click(edited, "Создать все")
    files = task_files(tmp_path)
    assert len(files) == len({UUID(str(f["id"])) for f in files.values()}) == 4
    assert len({UUID(str(f["batch_id"])) for f in files.values()}) == 1
    assert {f["original_text"] for f in files.values()} == set(PLAN.split(", "))
    assert {f["original_message"] for f in files.values()} == {PLAN}
    assert {text: f["due"] for text, f in files.items()} == {
        "Завтра в 10 позвонить": "2026-12-20T10:00",
        "в 16:30 забрать посылку": "2026-12-20T16:30",
        "вечером купить продукты": "2026-12-20T20:00",
        "а в пятницу оплатить интернет": "2026-12-25",
    }
    app.click(edited, "Создать все", query="again")
    app.message(PLAN)
    app.restart()
    assert files == task_files(tmp_path)
    assert not app.tick("2026-12-20T06:59Z")
    first = [msg for msg in app.tick("2026-12-20T07:00Z") if "Сводка" not in msg.text]
    assert len(first) == 1 and "позвонить" in first[0].text
    app.click(first[0], "Выполнено")
    assert not app.tick("2026-12-20T11:00Z")
    (second,) = app.tick("2026-12-20T13:30Z")
    assert "забрать посылку" in second.text
    (third,) = app.tick("2026-12-20T17:00Z")
    assert "купить продукты" in third.text
    remaining = app.message("/tasks", 30).text
    assert "позвонить" not in remaining and "оплатить интернет" in remaining


@pytest.mark.parametrize(
    "mode", ["/save_private", "/private_on"], ids=["once", "always"]
)
def test_resume_unfinished_rows_after_obsidian_edit(
    tmp_path: Path, mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    server, peer = tmp_path / "server", tmp_path / "peer"
    server.mkdir()
    peer.mkdir()
    app = december(server)
    fast = Recognizer()
    app.fast = fast
    app.restart()
    app.message(mode, 1)
    preview = app.message(PLAN)
    assert "🔒" in preview.text
    link = os.link

    def interrupt(*args: Any, **kwargs: Any) -> None:
        if len(list(server.rglob("*.md"))) == 2:
            raise OSError("disk")
        link(*args, **kwargs)

    with patch("os.link", side_effect=interrupt):
        app.click(preview, "Создать все")
    warning = app.messages[-1].text
    assert "🔒" in warning and warning.count("сохранена") == 2
    assert "3. запись не подтверждена" in warning and "4. ожидает" in warning
    ids = re.findall(r"[0-9a-f-]{36}", warning)
    with patch("os.link", side_effect=interrupt):
        app.click(preview, "Отмена")
        app.restart()
    assert app.messages[-1].text == warning
    assert len(set(ids)) == 4
    assert len(task_files(server)) == 2
    app.message("/private_off", 3)
    first = next(server.rglob(f"*{ids[0]}.md"))
    desktop = copyfile(first, peer / first.name)
    assert "Общая версия подтверждена" in app.message(proof(desktop), 4).text
    desktop.write_text(desktop.read_text().replace("T10:00", "T11:30") + " в студию")
    copyfile(desktop, first)
    inode = first.stat().st_ino
    app.restart()
    app.click(preview, "Создать все")
    app.message(PLAN)
    app.restart()
    app.tick("2026-12-19T13:01Z")
    files = task_files(server)
    assert len(files) == 4 and {f["id"] for f in files.values()} == set(ids)
    assert all(f["private"] is True for f in files.values())
    assert first.read_bytes() == desktop.read_bytes() and first.stat().st_ino == inode
    for path in (server / "Inbox").glob("*.md"):
        if path != first:
            copyfile(path, peer / path.name)
    assert len(list(peer.glob("*.md"))) == 4
    assert "в студию" in app.message("/tasks", 5).text
    (digest,) = app.tick("2026-12-20T07:00Z")
    assert "Сводка" in digest.text and "11:30" in digest.text
    for moment, text in [
        ("08:30", "в студию"),
        ("11:00", "забрать заказ"),
        ("17:00", "купить продукты"),
    ]:
        (reminder,) = app.tick(f"2026-12-20T{moment}Z", workers=2)
        assert text in reminder.text
    assert not fast.calls and "забрать заказ" not in caplog.text


def test_private_draft_does_not_cross_mode_change(tmp_path: Path) -> None:
    app = december(tmp_path)
    fast = Recognizer()
    app.fast = fast
    app.restart()
    app.message("/private_on", 1)
    preview = app.message(PLAN)
    app.click(preview, "Изменить 2")
    app.message("/private_off", 3)
    app.restart()
    answer(app, "в 17 забрать посылку", 103)
    app.message(PLAN)
    app.click(preview, "Создать все")
    assert all(
        "позвонить" not in msg.text and "посылку" not in msg.text
        for msg in app.messages[4:]
    )
    assert not list(tmp_path.rglob("*.md")) and not fast.calls
    assert "🔒" not in app.message("/note Открытое сообщение", 21).text


def test_signals_use_saved_preferences_and_expired_rows_require_correction(
    tmp_path: Path,
) -> None:
    app = december(tmp_path)
    app.message("/settings напоминания звонок отключить", 1)
    text = "Сегодня в 17 позвонить, в 19 купить хлеб, напомни за 15 минут"
    preview = app.message(text)
    assert "Без отдельного напоминания" in preview.text
    assert "Напоминание · 19.12.2026 18:45" in preview.text
    app.message("/settings напоминания звонок сбросить", 3)
    app.tick("2026-12-19T14:30Z")
    app.click(preview, "Создать все")
    expired = app.messages[-1]
    assert "прошли" in expired.text and not list(tmp_path.rglob("*.md"))
    app.click(expired, "Изменить 1")
    answer(app, "в 18", 105)
    edited = app.messages[-1]
    assert "позвонить" in edited.text and "19.12.2026 18:00" in edited.text
    app.click(edited, "Создать все")
    assert not app.tick("2026-12-19T15:00Z")
    (notice,) = app.tick("2026-12-19T15:45Z")
    assert "купить хлеб" in notice.text
    assert not app.tick("2026-12-19T16:00Z")


def test_repeat_before_confirmation_keeps_buttons_and_literal_note(
    tmp_path: Path,
) -> None:
    app = december(tmp_path)
    app.message("/note " + PLAN, 1)
    assert app.read()["body"] == PLAN
    preview = app.message(PLAN)
    app.message(PLAN)
    app.click(preview, "Создать все")
    assert len(list(tmp_path.rglob("*.md"))) == 5
