import asyncio
import os
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import psycopg
import pytest
from aiogram import Bot
from aiogram.methods import GetMe, GetUpdates
from aiogram.types import InlineKeyboardMarkup, Update, User

from second_brain.bot import run_bot
from tests.disk import fail_directory_sync
from tests.integration.scenario import DB, Scenario
from tests.test_capture import OWNER, incoming

pytestmark = pytest.mark.usefixtures("database")


@pytest.mark.parametrize(
    ("button", "state", "label"),
    [
        ("Выполнено", "completed", "выполнена"),
        ("Отменить задачу", "cancelled", "отменена"),
    ],
    ids=["complete", "cancel"],
)
def test_close_once_before_deadline(
    tmp_path: Path, button: str, state: str, label: str
) -> None:
    app = Scenario(tmp_path)
    card = app.message("/task Завтра в 15:00 проверить сервер")
    app.click(card, button, sender=OWNER + 1)
    app.click(card, button, group=True)
    assert app.messages == [card] and app.read()["status"] == "active"
    app.now = datetime.fromisoformat("2026-10-06T14:59:59+03:00")
    app.click(card, button)
    if button == "Отменить задачу":
        app.click(app.messages[-1], "Подтвердить отмену")
    assert label in app.messages[-1].text
    saved = app.read()
    assert saved["status"] == state
    if state == "completed":
        assert saved["completed_at"] == "2026-10-06T11:59:59+00:00"
    else:
        assert "completed_at" not in saved
    assert not app.tick("2026-10-06T12:00Z")
    app.restart()
    app.click(card, button, query="retry")
    assert app.read() == saved and label in app.messages[-1].text


def test_snooze_one_signal_from_click_until_completion(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/task Завтра в 15:00 проверить сервер, напомни в 14:30 и в срок")
    (card,) = app.tick("2026-10-06T11:30Z")
    app.now = datetime.fromisoformat("2026-10-06T11:35Z")
    app.click(card, "Напомнить через час")
    assert app.read()["snoozed_until"] == "2026-10-06T12:35:00+00:00"
    assert app.read()["due"] == "2026-10-06T15:00"
    app.restart()
    assert len(app.tick("2026-10-06T12:00Z")) == 1
    app.click(card, "Напомнить через час", query="retry")
    assert not app.tick("2026-10-06T12:34:59Z")
    (again,) = app.tick("2026-10-06T12:35Z")
    assert "15:00" in again.text
    app.click(again, "Напомнить через час")
    assert app.read()["due"] == "2026-10-06T15:00"
    app.click(app.messages[-1], "Выполнено")
    assert not app.read().get("snoozed_until")
    assert not app.tick("2026-10-06T13:35Z")


@pytest.mark.parametrize("hour", [True, False], ids=["hour", "day"])
def test_tomorrow_uses_click_and_keeps_independent_signal(
    tmp_path: Path, hour: bool
) -> None:
    app = Scenario(tmp_path)
    card = app.message(
        "/task 2026-10-10"
        + (" в 15:00" if hour else "")
        + " отчёт, напомни 2026-10-08 в 09:00"
    )
    app.now = datetime.fromisoformat("2026-10-06T20:59:59Z")
    app.click(card, "Перенести срок")
    menu = app.messages[-1]
    app.click(menu, "На завтра")
    assert app.read()["due"] == ("2026-10-07T15:00" if hour else "2026-10-07")
    app.restart()
    assert not app.tick("2026-10-06T21:00Z")
    app.click(menu, "На завтра", query="retry")
    assert "07.10.2026" in app.messages[-1].text
    assert not app.tick("2026-10-07T12:00Z")
    assert len(app.tick("2026-10-08T06:00Z")) == 1
    assert not app.tick("2026-10-10T12:00Z")


@pytest.mark.parametrize("confirm", [True, False], ids=["apply", "exit"])
def test_preview_and_refine_before_moving(tmp_path: Path, confirm: bool) -> None:

    app = Scenario(tmp_path)
    card = app.message("/task Завтра в 15:00 отчёт")
    (path,) = tmp_path.rglob("*.md")
    before = path.read_bytes()
    app.reschedule(card, "Выбрать дату")
    assert "ГГГГ-ММ-ДД" in app.messages[-1].text
    app.restart()

    def reply(text: str) -> None:
        message_id = 100 + len(app.messages)
        app.feed(
            incoming(
                text=text,
                message_id=message_id + 1,
                reply_to_message=incoming(message_id=message_id).message,
            )
        )

    reply("2026-10-08")
    preview = app.messages[-1]
    assert "08.10.2026" in preview.text
    reply("17:00")
    refined = app.messages[-1]
    assert "08.10.2026 17:00" in refined.text
    assert path.read_bytes() == before
    app.restart()
    app.click(refined, "Применить" if confirm else "Выйти")
    app.click(preview, "Применить")
    app.click(refined, "Применить", query="again")
    if confirm:
        assert app.read()["due"] == "2026-10-08T17:00"
    else:
        assert path.read_bytes() == before
    assert len(app.tick("2026-10-06T12:00Z")) == int(not confirm)
    assert len(app.tick("2026-10-08T14:00Z")) == int(confirm)


def test_stale_card_preserves_user_bytes_and_source(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    card = app.message("/task Завтра в 15:00 отчёт")
    (path,) = tmp_path.rglob("*.md")
    custom = 'project: "Тест"   # keep\nsource_link: "[[Материал]]"\nsource_id: 54fd3576-9fcc-443c-8233-be0aa57fbf12'
    source = tmp_path / "Материал.md"
    source.write_text("https://example.test")
    edited = (
        path.read_text()
        .replace("status: active", custom + "\nstatus: active")
        .replace("отчёт", "обновлённый отчёт  \n\n[[Материал]]\n")
    )
    raw = edited.replace("\n", "\r\n").encode()
    path.write_bytes(raw)
    app.click(card, "Выполнено")
    current = app.messages[-1]
    assert "обновлённый отчёт" in current.text and path.read_bytes() == raw
    app.click(current, "Выполнено")
    assert custom.replace("\n", "\r\n").encode() in path.read_bytes()
    assert path.read_bytes().endswith(raw.split(b"\r\n---\r\n", 1)[1])
    assert source.read_text() == "https://example.test"
    assert "выполнена" in app.messages[-1].text


def test_recover_after_replacement_before_replanning(tmp_path: Path) -> None:

    app = Scenario(tmp_path)
    card = app.message("/task Завтра в 15:00 отчёт")
    app.now = datetime.fromisoformat("2026-10-06T01:00Z")
    with fail_directory_sync(tmp_path / "Inbox", OSError()):
        app.reschedule(card, "На завтра")
    assert app.read()["due"] == "2026-10-07T15:00"
    assert "Не удалось" in app.messages[-1].text
    (path,) = tmp_path.rglob("*.md")
    inode = path.stat().st_ino
    app.restart()
    app.restart()
    assert not app.tick("2026-10-06T12:00Z")
    assert len(app.tick("2026-10-07T12:00Z", workers=2)) == 1
    assert path.stat().st_ino == inode and app.read()["due"] == "2026-10-07T15:00"


def test_real_poll_rejects_edit_and_foreign_chat_then_acknowledges_button(
    tmp_path: Path,
) -> None:

    app = Scenario(tmp_path)
    card = app.message("/task Завтра в 15:00 отчёт")
    assert isinstance(card.reply_markup, InlineKeyboardMarkup)
    (data,) = [
        button.callback_data
        for row in card.reply_markup.inline_keyboard
        for button in row
        if button.text == "Выполнено"
    ]

    def callback(chat_id: int, number: int) -> Update:
        return Update.model_validate(
            {
                "update_id": number,
                "callback_query": {
                    "id": str(number),
                    "from": {"id": OWNER, "is_bot": False, "first_name": "Test"},
                    "message": incoming(
                        chat={"type": "private", "id": chat_id}
                    ).message,
                    "data": data,
                    "chat_instance": "test",
                },
            }
        )

    async def exchange(bot: Bot, method: object, **kwargs: object) -> object:
        if isinstance(method, GetMe):
            return User(id=bot.id, is_bot=True, first_name="Test")
        if isinstance(method, GetUpdates):
            if method.offset is None:
                return [
                    Update(
                        update_id=3,
                        edited_message=incoming(
                            message_id=2, text="/task Изменено"
                        ).message,
                    ),
                    callback(OWNER + 1, 4),
                ]
            if method.offset == 5:
                assert app.messages == [card] and app.read()["status"] == "active"
                return [callback(OWNER, 5)]
            assert method.offset == 6
            raise asyncio.CancelledError
        return await app.exchange(bot, method)

    with (
        patch.object(app.bot.session, "make_request", side_effect=exchange),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(run_bot(app.bot, OWNER, tmp_path, DB, clock=lambda: app.now))
    assert (
        app.read()["body"] == "Завтра в 15:00 отчёт"
        and app.read()["status"] == "completed"
    )


@pytest.mark.parametrize(
    "damage", ["uuid", "invalid", "symlink", "changed_during_write"]
)
def test_never_overwrite_another_version(tmp_path: Path, damage: str) -> None:

    app = Scenario(tmp_path)
    card = app.message("/task Завтра в 15:00 отчёт")
    (path,) = tmp_path.rglob("*.md")
    original = path.read_text()
    edited = original + "\nОбновление"
    if damage == "uuid":
        edited = original.replace(
            str(app.read()["id"]), "54fd3576-9fcc-443c-8233-be0aa57fbf12"
        )
        path.write_text(edited)
    if damage == "invalid":
        edited = original.replace("status: active", "status: [")
        path.write_text(edited)
    if damage == "symlink":
        target = tmp_path / "target"
        path.rename(target)
        path.symlink_to(target)
        edited = original
    sync = os.fsync

    def before_replace(fd: int) -> None:
        if damage == "changed_during_write":
            path.write_text(edited)
        sync(fd)

    with patch("os.fsync", before_replace):
        app.click(card, "Выполнено")
    assert path.read_text() == edited
    assert "Не удалось" in app.messages[-1].text


def test_expired_preview_requires_fresh_owner_choice(tmp_path: Path) -> None:

    app = Scenario(tmp_path)
    card = app.message("/task Завтра в 15:00 отчёт")
    app.reschedule(card, "Выбрать дату")
    app.feed(
        incoming(
            text="2026-10-06 01:00",
            message_id=3,
            reply_to_message=incoming(message_id=100 + len(app.messages)).message,
        )
    )
    preview = app.messages[-1]
    app.now = datetime.fromisoformat("2026-10-06T01:01+03:00")
    app.click(preview, "Применить")
    assert app.read()["due"] == "2026-10-06T15:00"
    assert "прош" in app.messages[-1].text
    assert not app.tick("2026-10-06T01:02+03:00")


def test_action_from_list_uses_owner_day_for_undated_task(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/task Подготовить отчёт")
    app.message("/settings 10:00 Asia/Tokyo", message_id=3)
    app.now = datetime.fromisoformat("2026-10-06T16:00Z")
    listing = app.message("/undated", message_id=4)
    card = app.open_task(listing)
    app.reschedule(card, "На завтра")
    assert "08.10.2026" in app.messages[-1].text
    app.click(app.messages[-1], "Выполнено")
    assert "Нет задач" in app.message("/tasks", message_id=6).text


def test_worker_retries_db_outage_while_polling(
    tmp_path: Path, database: psycopg.Connection[tuple[object, ...]]
) -> None:

    app = Scenario(tmp_path)
    app.message("/task Завтра в 15:00 отчёт")
    app.now = datetime.fromisoformat("2026-10-06T12:00Z")
    delivered = asyncio.Event()

    async def exchange(bot: Bot, method: object, **kwargs: object) -> object:
        if isinstance(method, GetMe):
            return User(id=bot.id, is_bot=True, first_name="Test")
        if isinstance(method, GetUpdates):
            database.execute("ALTER DATABASE recovery ALLOW_CONNECTIONS false")
            try:
                await asyncio.sleep(0.3)
            finally:
                database.execute("ALTER DATABASE recovery ALLOW_CONNECTIONS true")
            await asyncio.wait_for(delivered.wait(), 5)
            raise asyncio.CancelledError
        result = await app.exchange(bot, method)
        delivered.set()
        return result

    with (
        patch.object(app.bot.session, "make_request", side_effect=exchange),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(run_bot(app.bot, OWNER, tmp_path, DB, clock=lambda: app.now))
    assert len(app.messages) == 2 and "отчёт" in app.messages[-1].text


def test_old_button_after_move_shows_current_card(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    old = app.message("/task Архив")
    (path,) = tmp_path.rglob("*.md")
    renamed = path.rename(tmp_path / "moved.md")
    original = renamed.read_bytes()
    app.tick("2026-10-06T01:00Z")
    app.tick("2026-10-06T01:00:02Z")
    app.click(old, "Выполнено")
    assert renamed.read_bytes() == original
    assert "📅 Архив" in app.messages[-1].text and app.read()["status"] == "active"
    app.click(app.messages[-1], "Выполнено", query="new")
    assert app.read()["status"] == "completed"


@pytest.mark.parametrize("digest", [False, True], ids=["task", "digest"])
def test_concurrent_editor_at_last_check(tmp_path: Path, digest: bool) -> None:
    app = Scenario(tmp_path)
    card = app.message("/task Архив")
    (path,) = tmp_path.rglob("*.md")
    if digest:
        app.message("/tasks")
        path = tmp_path / "Сводки" / "Задачи.md"
        app.message("/task Отчёт", 3)
    manual = path.read_bytes() + b"\nEditor"
    stat = os.stat
    checks = 0

    def editor(name: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        nonlocal checks
        info = stat(name, *args, **kwargs)
        if name == path.name and list(path.parent.glob(".*.tmp")):
            checks += 1
            if checks == 2:
                path.write_bytes(manual)
        return info

    with patch("os.stat", editor):
        if digest:
            app.message("/tasks", 4)
        else:
            app.click(card, "Выполнено")
    assert checks >= 2
    assert path.read_bytes() == manual
    assert ("не обновлена" if digest else "Не удалось") in app.messages[-1].text


def test_snooze_after_exiting_manual_date(tmp_path: Path) -> None:
    from tests.integration.scenario import visible

    app = Scenario(tmp_path)
    app.message("/task Завтра в 15:00 проверить сервер")
    (alarm,) = app.tick("2026-10-06T12:00Z")
    app.click(alarm, "Открыть задачу")
    app.reschedule(app.messages[-1], "Выбрать дату")
    app.restart()
    app.click(app.messages[-1], "Выйти")
    assert "Напомнить через час" in visible(app.messages[-1])
    app.click(app.messages[-1], "Напомнить через 15 минут")
    assert app.read()["snoozed_until"] == "2026-10-06T12:15:00+00:00"
    assert len(app.tick("2026-10-06T12:15Z")) == 1


def test_pre_upgrade_cancel_button_requires_confirmation(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    card = app.message("/task Архив")
    assert isinstance(card.reply_markup, InlineKeyboardMarkup)
    (data,) = [
        b.callback_data
        for row in card.reply_markup.inline_keyboard
        for b in row
        if b.text == "Отменить задачу"
    ]
    assert data
    # Reproduce the persisted button from before cancellation panels.
    with psycopg.connect(DB) as db:
        db.execute(
            "UPDATE task_actions SET action='cancelled',panel=NULL,clicked=NULL WHERE token=%s",
            (data.split(":")[1],),
        )
    app.restart()
    app.click(card, "Отменить задачу")
    assert app.read()["status"] == "active"
    app.click(app.messages[-1], "Подтвердить отмену")
    assert app.read()["status"] == "cancelled"
