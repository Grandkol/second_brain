import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest
from aiogram import Bot
from aiogram.methods import GetMe, GetUpdates
from aiogram.types import User

from second_brain.bot import run_bot
from tests.disk import fail_directory_sync
from tests.integration.scenario import DB, Scenario
from tests.test_capture import OWNER, incoming

pytestmark = pytest.mark.usefixtures("database")


def test_day_has_no_invented_hour_after_delayed_capture(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    reply = app.message("/task Завтра купить молоко")
    props = app.read()
    assert props["due"] == "2026-10-06"
    assert props["body"] == "Завтра купить молоко"
    assert not props.get("reminders")
    assert "06.10.2026" in reply.text and "00:00" not in reply.text
    app.message("/task Изучить Rust", message_id=3)
    assert not app.tick("2026-10-06T16:00Z")


def test_exact_reminder_survives_restart_and_two_workers(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    reply = app.message("/task Завтра в 15:00 позвонить")
    props = app.read()
    assert props["due"] == "2026-10-06T15:00"
    assert props["reminders"] == ["due"] and props["timezone"] == "Europe/Moscow"
    assert all(value in reply.text for value in ("06.10.2026", "15:00", "Напоминание"))
    assert "Europe/Moscow" not in reply.text and reply.text.count("15:00") == 1
    app.restart()
    assert not app.tick("2026-10-06T11:59:59Z")
    (card,) = app.tick("2026-10-06T12:00Z", workers=2)
    assert all(value in card.text for value in ("позвонить", "15:00", "активна"))
    app.restart()
    assert not app.tick("2026-10-06T12:00:30Z")


@pytest.mark.parametrize(
    ("text", "due", "rules"),
    [
        ("Через два часа проверить сервер", "2026-10-06T01:30", ["due"]),
        (
            "Завтра в 15:00 проверить сервер, напомни в 01:30",
            "2026-10-06T15:00",
            ["2026-10-05T22:30:00+00:00"],
        ),
    ],
    ids=["interval", "independent"],
)
def test_signal_after_midnight(
    tmp_path: Path, text: str, due: str, rules: list[str]
) -> None:
    app = Scenario(tmp_path)
    reply = app.message("/task " + text)
    assert app.read()["due"] == due and app.read()["reminders"] == rules
    assert "06.10.2026 01:30" in reply.text and "Напоминание" in reply.text
    assert not app.tick("2026-10-05T22:29:59Z")
    (card,) = app.tick("2026-10-05T22:30Z")
    assert "проверить сервер" in card.text
    assert len(app.tick("2026-10-06T12:00Z")) == len(rules) - 1


@pytest.mark.parametrize(
    ("phrase", "zone", "warning"),
    [
        ("Завтра вечером", "Europe/Moscow", "06.10.2026"),
        ("Завтра в 15:00 или 16:00", "Europe/Moscow", "06.10.2026"),
        ("Сегодня в 14:00", "Europe/Moscow", "прош"),
        ("2027-03-28 в 02:30", "Europe/Berlin", "28.03.2027"),
        ("2027-10-31 в 02:30", "Europe/Berlin", "31.10.2027"),
    ],
    ids=["unclear", "multiple", "past", "gap", "fold"],
)
def test_clarify_after_restart_only_owner_can_skip(
    tmp_path: Path, phrase: str, zone: str, warning: str
) -> None:

    app = Scenario(tmp_path, zone)
    reply = app.message(f"/task {phrase} позвонить")
    assert warning in reply.text and "Уточните" in reply.text
    assert (zone in reply.text) == (zone != "Europe/Moscow")
    assert not list(tmp_path.rglob("*.md"))
    app.restart()
    app.click(reply, "Без срока", sender=OWNER + 1)
    app.click(reply, "Без срока", group=True)
    assert app.messages == [reply] and not list(tmp_path.rglob("*.md"))
    app.click(reply, "Без срока")
    assert "без срока" in app.messages[-1].text
    app.click(reply, "Без срока", query="again")
    assert "due" not in app.read() and app.read()["body"] == f"{phrase} позвонить"
    assert not app.tick("2027-11-01T12:00Z")


def test_reply_keeps_task_and_original_zone(tmp_path: Path) -> None:

    app = Scenario(tmp_path)
    question = app.message("/task Завтра вечером перезвонить")
    app.zone = "Europe/Berlin"
    app.restart()
    correction = incoming(
        message_id=3,
        text="2026-10-06 15:00",
        reply_to_message=incoming(message_id=101).message,
    )
    app.feed(correction)
    assert app.read()["body"] == "Завтра вечером перезвонить"
    assert app.read()["timezone"] == "Europe/Moscow"
    app.feed(correction)
    app.click(question, "Без срока")
    assert app.read()["due"] == "2026-10-06T15:00"
    assert len(app.tick("2026-10-06T12:00Z")) == 1


def test_polling_sends_while_waiting_for_updates(tmp_path: Path) -> None:

    app = Scenario(tmp_path)
    app.message("/task Завтра в 15:00 проверить сервер")
    app.now = app.now.replace(hour=15, minute=0)
    delivered = asyncio.Event()

    async def exchange(bot: Bot, method: object, **kwargs: object) -> object:
        if isinstance(method, GetMe):
            return User(id=bot.id, is_bot=True, first_name="Test")
        if isinstance(method, GetUpdates):
            assert method.allowed_updates and "callback_query" in method.allowed_updates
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
    assert len(app.messages) == 2 and "проверить сервер" in app.messages[-1].text


def test_obsidian_saves_unquoted_dates_and_edited_body(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/task Завтра в 15:00 проверить сервер, напомни в 01:30")
    (path,) = tmp_path.rglob("*.md")
    path.write_text(
        path.read_text()
        .replace("reminders:", "reminders:\n  - due")
        .replace("'", "")
        .replace("проверить сервер", "обновить отчёт")
    )
    app.restart()
    app.tick("2026-10-05T21:40Z")
    app.tick("2026-10-05T21:40:02Z")
    (early,) = app.tick("2026-10-05T22:30Z")
    assert "обновить отчёт" in early.text
    (due,) = app.tick("2026-10-06T12:00Z")
    assert "Напоминание" in due.text and "06.10.2026 15:00" in due.text
    assert "Europe/Moscow" not in due.text


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("status: active", "status: completed"),
        ("status: active", "status: cancelled"),
        ("15:00", "16:00"),
        ("status: active", "status: active\nsnoozed_until: 2026-10-06T14:00:00Z"),
        ("Europe/Moscow", "Europe/Berlin"),
        ("type: task", "type: digest"),
        ("type: task", "type: ["),
    ],
    ids=[
        "completed",
        "cancelled",
        "rescheduled",
        "snoozed",
        "zone",
        "digest",
        "invalid",
    ],
)
def test_stale_signal_is_silent(tmp_path: Path, before: str, after: str) -> None:
    app = Scenario(tmp_path)
    app.message("/task Завтра в 15:00 проверить сервер")
    (path,) = tmp_path.rglob("*.md")
    path.write_text(path.read_text().replace(before, after))
    assert not app.tick("2026-10-06T12:00Z")


def test_recover_after_publication_before_schedule(tmp_path: Path) -> None:

    app = Scenario(tmp_path)
    with (
        fail_directory_sync(tmp_path / "Inbox", asyncio.CancelledError()),
        pytest.raises(asyncio.CancelledError),
    ):
        app.message("/task Завтра в 15:00 проверить сервер")
    assert not app.messages
    (path,) = tmp_path.rglob("*.md")
    inode = path.stat().st_ino
    app.restart()
    app.restart()
    assert path.stat().st_ino == inode and app.read()["due"] == "2026-10-06T15:00"
    (reply,) = app.messages
    assert "15:00" in reply.text
    assert len(app.tick("2026-10-06T12:00Z", workers=2)) == 1


def test_markdown_snooze_replaces_due_but_keeps_independent_signal(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    app.message("/task Завтра в 15:00 проверить сервер, напомни в 16:00 и в срок")
    (path,) = tmp_path.rglob("*.md")
    (digest,) = app.tick("2026-10-06T07:00Z")
    assert "Сводка" in digest.text
    path.write_text(
        path.read_text().replace(
            "status: active", "status: active\nsnoozed_until: 2026-10-06T14:00:00Z"
        )
    )
    assert not app.tick("2026-10-06T12:00Z")
    assert not app.tick("2026-10-06T12:00:02Z")
    app.restart()
    assert not app.tick("2026-10-06T12:00:05Z")
    assert len(app.tick("2026-10-06T13:00Z")) == 1
    assert len(app.tick("2026-10-06T14:00Z")) == 1


def test_relative_interval_second_fold_asks_before_publication(tmp_path: Path) -> None:
    from datetime import datetime

    app = Scenario(tmp_path, "Europe/Berlin")
    app.sent = app.now = datetime.fromisoformat("2026-10-25T00:30Z")
    answer = app.message("/task Через час проверить отчёт")
    assert not list(tmp_path.rglob("*.md"))
    assert "Уточните" in answer.text and "25.10.2026" in answer.text
