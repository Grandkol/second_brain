import asyncio
from datetime import datetime
from pathlib import Path
from shutil import copyfile

import pytest
from aiogram.types import InlineKeyboardMarkup

from tests.disk import fail_directory_sync
from tests.integration.scenario import Scenario
from tests.integration.test_task_obsidian import proof
from tests.test_capture import OWNER, incoming

pytestmark = pytest.mark.usefixtures("database")


def december(vault: Path) -> Scenario:
    app = Scenario(vault)
    app.sent = app.now = datetime.fromisoformat("2026-12-19T16:00+03:00")
    return app


@pytest.mark.parametrize(
    "command", ["", "/task ", "/note "], ids=["plain", "task", "note"]
)
def test_short_date_in_message(tmp_path: Path, command: str) -> None:
    app = december(tmp_path)
    text = "28 числа в 12 позвонить"
    card = app.message(command + text)
    if command == "/note ":
        assert app.read()["body"] == text and "type" not in app.read()
        assert not app.tick("2026-12-28T09:00Z")
        return
    assert "Задача сохранена" in card.text
    assert "28.12.2026 12:00" in card.text and "Напоминание" in card.text
    assert app.read()["body"] == text and app.read()["due"] == "2026-12-28T12:00"
    app.reschedule(card, "Выбрать дату")
    assert "Ответьте" in app.messages[-1].text


@pytest.mark.parametrize(
    ("phrase", "due"),
    [
        ("28-го", "2026-12-28"),
        ("28дек", "2026-12-28"),
        ("28 декабря", "2026-12-28"),
        ("28.12", "2026-12-28"),
        ("28.12 в 15.30", "2026-12-28T15:30"),
        ("28.12.2026 в 15:30", "2026-12-28T15:30"),
        ("8 числа", "2027-01-08"),
        ("8 число следующего месяца", "2027-01-08"),
        ("19 числа в 12", "2027-01-19T12:00"),
        ("19 числа в 18", "2026-12-19T18:00"),
        ("в последний день месяца", "2026-12-31"),
        ("купить 12 батареек", None),
        ("прочитать книгу 1984", None),
    ],
    ids=[
        "ordinal",
        "compact",
        "month",
        "short",
        "dot",
        "full",
        "rollover",
        "next",
        "earlier",
        "later",
        "last",
        "count",
        "title",
    ],
)
def test_calendar_date(tmp_path: Path, phrase: str, due: str | None) -> None:
    app = december(tmp_path)
    text = phrase + " позвонить" if due else phrase
    reply = app.message(text)
    assert "Задача сохранена" in reply.text
    assert app.read().get("due") == due and app.read()["body"] == text
    if not due or "T" not in due:
        assert "00:00" not in reply.text and not app.read().get("reminders")


@pytest.mark.parametrize(
    ("phrase", "due"),
    [
        ("в понедельник", "2026-12-21"),
        ("в пятницу", "2026-12-25"),
        ("в ближайшую пятницу", "2026-12-25"),
        ("пт в 18", "2026-12-25T18:00"),
        ("в следующую пятницу", "2027-01-01"),
        ("в эту субботу в 20", "2026-12-19T20:00"),
        ("в начале следующей недели", "2026-12-21"),
        ("в конце следующей недели", "2026-12-25"),
    ],
    ids=["monday", "friday", "nearest", "short", "next", "today", "start", "end"],
)
def test_weekdays(tmp_path: Path, phrase: str, due: str) -> None:
    app = december(tmp_path)
    app.message(f"{phrase} позвонить")
    assert app.read().get("due") == due


def test_weekday_settings_at_sender_time(tmp_path: Path) -> None:
    app = december(tmp_path)
    assert "/settings неделя" in app.message("/settings").text
    app.message("/settings неделя", 3)
    app.restart()
    app.message("/settings 09:00", 4)
    app.sent = app.now = datetime.fromisoformat("2026-12-19T17:00+03:00")
    app.message("/settings вторая", 6)
    app.sent = datetime.fromisoformat("2026-12-19T16:30+03:00")
    app.message("в следующую пятницу позвонить", 5)
    assert app.read()["due"] == "2026-12-25"
    app.restart()
    app.sent = app.now
    assert "01.01.2027" in app.message("в следующую пятницу позвонить", 7).text


@pytest.mark.parametrize(
    ("text", "due"),
    [
        ("Через неделю", "2026-12-26"),
        ("Через две недели", "2027-01-02"),
        ("Через полчаса", "2026-12-20T00:00"),
        ("Через пол часа", "2026-12-20T00:00"),
        ("Через полтора часа", "2026-12-20T01:00"),
    ],
    ids=["week", "fortnight", "half", "spaced", "ninety"],
)
def test_intervals_survive_publication_failure(
    tmp_path: Path, text: str, due: str
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    peer = tmp_path / "desktop"
    peer.mkdir()
    app = december(vault)
    app.sent = datetime.fromisoformat("2026-12-19T23:30+03:00")
    app.now = datetime.fromisoformat("2026-12-20T00:00+03:00")
    original = text + " позвонить"
    with (
        fail_directory_sync(vault / "Inbox", asyncio.CancelledError()),
        pytest.raises(asyncio.CancelledError),
    ):
        app.message(original)
    first = app.read()
    assert first["due"] == due
    app.now = datetime.fromisoformat("2026-12-20T00:01+03:00")
    app.restart()
    app.message(original)
    assert app.read() == first
    (server,) = vault.rglob("*.md")
    copy = copyfile(server, peer / server.name)
    assert "Общая версия подтверждена" in app.message(proof(copy), 3).text
    assert due in copy.read_text() and copy.read_text().endswith(original)


@pytest.mark.parametrize(
    ("phrase", "options", "selected"),
    [
        (
            "на следующей неделе",
            [
                "Пн 21.12",
                "Вт 22.12",
                "Ср 23.12",
                "Чт 24.12",
                "Пт 25.12",
                "Сб 26.12",
                "Вс 27.12",
            ],
            "2026-12-21",
        ),
        ("в выходные", ["Сб 19.12", "Вс 20.12"], "2026-12-19"),
        ("8 числа этого месяца", ["Пт 08.01", "Сб 19.12"], "2027-01-08"),
        ("8 декабря", ["Пт 08.01", "Сб 19.12"], "2027-01-08"),
        ("8-го декабря", ["Пт 08.01", "Сб 19.12"], "2027-01-08"),
    ],
    ids=["week", "weekend", "past-number", "past-month", "past-ordinal"],
)
def test_choose_day_after_restart(
    tmp_path: Path, phrase: str, options: list[str], selected: str
) -> None:
    app = december(tmp_path)
    original = f"{phrase} в 18 позвонить"
    prompt = app.message(original)
    assert not list(tmp_path.rglob("*.md"))
    assert isinstance(prompt.reply_markup, InlineKeyboardMarkup)
    labels = [
        button.text for row in prompt.reply_markup.inline_keyboard for button in row
    ]
    assert all(f"{option} · 18:00" in labels for option in options)
    assert "Без срока" in labels
    app.restart()
    app.click(prompt, options[0] + " · 18:00", sender=OWNER + 1)
    app.click(prompt, options[0] + " · 18:00", group=True)
    assert not list(tmp_path.rglob("*.md"))
    app.click(prompt, options[0] + " · 18:00")
    app.click(prompt, options[1] + " · 18:00")
    assert app.read()["due"] == selected + "T18:00" and app.read()["body"] == original


@pytest.mark.parametrize(
    ("text", "due", "tick"),
    [
        ("28-го в 15", "2026-12-28T15:00", "2026-12-28T12:00Z"),
        ("через полтора часа", "2026-12-28T12:30:18", "2026-12-28T09:30:18Z"),
        ("на следующей неделе в 18", "2027-01-04T18:00", "2027-01-04T15:00Z"),
    ],
    ids=["ordinal", "interval", "week"],
)
def test_move_with_natural_date(tmp_path: Path, text: str, due: str, tick: str) -> None:
    app = december(tmp_path)
    card = app.message("28 числа в 12 позвонить")
    saved = app.read()
    app.message("/settings 20:00", 4)
    app.now = datetime.fromisoformat("2026-12-28T10:50+03:00")
    app.reschedule(card, "Выбрать дату")
    app.now = datetime.fromisoformat("2026-12-28T11:15+03:00")
    app.feed(
        incoming(
            text=text,
            message_id=3,
            date=datetime.fromisoformat("2026-12-28T11:00:18+03:00"),
            reply_to_message=incoming(message_id=100 + len(app.messages)).message,
        )
    )
    app.restart()
    if "неделе" in text:
        app.click(app.messages[-1], "Пн 04.01 · 18:00")
    preview = app.messages[-1]
    assert app.read() == saved
    app.click(preview, "Применить")
    app.click(preview, "Применить")
    assert app.read()["id"] == saved["id"] and app.read()["due"] == due
    assert not app.tick("2026-12-28T09:00Z")
    assert len(app.tick(tick, workers=2)) == 1


@pytest.mark.parametrize(
    ("text", "warning"),
    [
        ("31 апреля", "Такой даты нет"),
        ("32 декабря", "Такой даты нет"),
        ("через полчаса", "прош"),
        ("8 декабря", "прош"),
    ],
    ids=["april", "invalid", "delayed", "past"],
)
def test_invalid_or_expired_date_requires_choice(
    tmp_path: Path, text: str, warning: str
) -> None:
    app = december(tmp_path)
    app.now = datetime.fromisoformat("2026-12-19T16:31+03:00")
    answer = app.message(text + " позвонить")
    assert warning in answer.text
    assert not list(tmp_path.rglob("*.md"))
    assert not app.tick("2026-12-19T13:32Z")
    app.restart()
    app.feed(
        incoming(
            text="28дек в 15",
            message_id=3,
            date=app.now,
            reply_to_message=incoming(message_id=101).message,
        )
    )
    assert app.read()["due"] == "2026-12-28T15:00"


def test_previous_day_question_cannot_accept_reply_after_new_choice(
    tmp_path: Path,
) -> None:
    app = december(tmp_path)
    week = app.message("на следующей неделе позвонить")
    app.feed(
        incoming(
            text="в выходные",
            message_id=3,
            date=app.sent,
            reply_to_message=incoming(message_id=101).message,
        )
    )
    weekend = app.messages[-1]
    app.restart()
    app.click(week, "Пн 21.12")
    app.feed(
        incoming(
            text="28 декабря позвонить",
            message_id=4,
            date=app.sent,
            reply_to_message=incoming(message_id=101).message,
        )
    )
    assert not list(tmp_path.rglob("*.md"))
    app.click(weekend, "Вс 20.12")
    assert app.read()["due"] == "2026-12-20"
