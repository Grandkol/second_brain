from datetime import datetime
from pathlib import Path
from shutil import copyfile

import pytest

from tests.integration.scenario import Scenario
from tests.integration.test_task_natural_dates import december
from tests.integration.test_task_obsidian import proof
from tests.test_capture import OWNER, incoming

pytestmark = pytest.mark.usefixtures("database")


def test_evening(tmp_path: Path) -> None:
    app = december(tmp_path)
    card = app.message("Завтра вечером позвонить")
    assert "20.12.2026 20:00" in card.text
    assert app.read()["due"] == "2026-12-20T20:00"


@pytest.mark.parametrize(
    ("phrase", "expected"),
    [
        ("рано утром", "20T07:00"),
        ("утром", "20T09:00"),
        ("до обеда", "20T11:00"),
        ("в полдень", "20T12:00"),
        ("в обед", "20T13:00"),
        ("после обеда", "20T14:00"),
        ("днём", "20T15:00"),
        ("после работы", "19T19:00"),
        ("вечером", "19T20:00"),
        ("к концу дня", "19T21:00"),
        ("поздно вечером", "19T22:00"),
        ("перед сном", "19T23:00"),
        ("в полночь", "20T00:00"),
        ("в 1", "20T13:00"),
        ("в 5", "19T17:00"),
        ("в 7", "19T19:00"),
        ("в 8", "20T08:00"),
        ("в 12", "20T12:00"),
        ("в 18", "19T18:00"),
        ("завтра в 7 утра", "20T07:00"),
        ("завтра в 9 вечера", "20T21:00"),
        ("завтра в полтретьего дня", "20T14:30"),
        ("завтра в 19 часов", "20T19:00"),
        ("07:00", "20T07:00"),
        ("28-го в 7", "28T19:00"),
    ],
    ids=[
        "early",
        "morning",
        "before-lunch",
        "noon",
        "lunch",
        "after-lunch",
        "afternoon",
        "after-work",
        "evening",
        "end",
        "late",
        "bedtime",
        "midnight",
        "one",
        "five",
        "seven",
        "eight",
        "twelve",
        "eighteen",
        "am",
        "pm",
        "half",
        "hours",
        "exact",
        "ordinal",
    ],
)
def test_personal_clock(tmp_path: Path, phrase: str, expected: str) -> None:
    app = december(tmp_path)
    card = app.message(phrase + " позвонить")
    assert "Задача сохранена" in card.text and "Europe/Moscow" not in card.text
    assert app.read()["due"] == "2026-12-" + expected


def test_settings_are_used_at_capture_and_survive_restart(tmp_path: Path) -> None:
    app = december(tmp_path)
    assert "20:00" in app.message("завтра вечером позвонить").text
    assert "21:00" in app.message("/settings вечером 21:00", 3).text
    assert "2–8" in app.message("/settings часы 2-8", 4).text
    assert "Проверьте" in app.message("/settings вечером 25:00", 5).text
    app.message("/settings 10:00 Europe/Berlin", 6)
    app.restart()
    assert app.read()["due"] == "2026-12-20T20:00"
    assert "21:00" in app.message("завтра вечером позвонить", 7).text
    assert "20:00" in app.message("завтра в 8 позвонить", 8).text
    assert "01:00" in app.message("завтра в 1 позвонить", 9).text
    card = app.message("в 15 позвонить", 10)
    assert "19.12.2026 15:00" in card.text and "Europe/Berlin" in card.text


def test_personal_morning_for_birthday(tmp_path: Path) -> None:
    app = december(tmp_path)
    app.message("/settings утром 08:15")
    app.restart()
    assert "08:15" in app.message("/task 28 декабря день рождения", 3).text
    assert app.read()["reminders"] == ["prior_digest", "on_day 08:15"]


def answer(app: Scenario, text: str, prompt: int, message: int = 20) -> None:
    app.feed(
        incoming(
            text=text,
            message_id=message,
            date=app.now,
            reply_to_message=incoming(message_id=prompt).message,
        )
    )


def test_keep_day_across_clarification_and_sync(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    peer = tmp_path / "desktop"
    peer.mkdir()
    app = december(vault)
    text = "28 декабря в 15:00 или 16:00\n  позвонить"
    question = app.message(text)
    assert "28.12.2026" in question.text and not list(vault.rglob("*.md"))
    app.message("/settings вечером 21:00", 3)
    app.restart()
    answer(app, "вечером", 101)
    saved = app.read()
    assert saved["due"] == "2026-12-28T20:00" and saved["body"] == text
    app.click(question, "Без срока")
    answer(app, "вечером", 101)
    (server,) = vault.rglob("*.md")
    copy = copyfile(server, peer / server.name)
    assert "Общая версия подтверждена" in app.message(proof(copy), 21).text
    app.restart()
    assert saved == app.read() and copy.read_bytes() == server.read_bytes()


def test_move_refines_only_time_after_settings_change(tmp_path: Path) -> None:
    app = december(tmp_path)
    card = app.message("28-го в 7 позвонить")
    saved = app.read()
    app.message("/settings вечером 21:00", 3)
    app.reschedule(card, "Выбрать дату")
    answer(app, "в 5", 100 + len(app.messages), 4)
    first = app.messages[-1]
    assert "28.12.2026 17:00" in first.text
    answer(app, "29 декабря в 25:00", 100 + len(app.messages), 5)
    assert "Уточните" in app.messages[-1].text
    prompt_id = 100 + len(app.messages)
    app.message("/settings вечером 22:00", 6)
    app.restart()
    answer(app, "вечером", prompt_id, 7)
    preview = app.messages[-1]
    assert "29.12.2026 21:00" in preview.text
    app.click(first, "Применить")
    app.click(preview, "Применить", sender=OWNER + 1)
    app.click(preview, "Применить", group=True)
    assert app.read() == saved
    app.click(preview, "Применить")
    app.click(preview, "Применить")
    assert app.read() == {**saved, "due": "2026-12-29T21:00"}
    assert not app.tick("2026-12-28T16:00Z")
    assert len(app.tick("2026-12-29T18:00Z", workers=2)) == 1


@pytest.mark.parametrize(
    ("phrase", "due"),
    [
        ("Завтро", "2026-12-20"),
        ("сегодян", "2026-12-19"),
        ("в понеделник", "2026-12-21"),
        ("28 декобря", "2026-12-28"),
        ("черз пол часа", "2026-12-19T16:30"),
    ],
    ids=["tomorrow", "today", "weekday", "month", "interval"],
)
def test_local_spelling(tmp_path: Path, phrase: str, due: str) -> None:
    app = december(tmp_path)
    text = phrase + "\n  позвонить\n"
    card = app.message(text)
    assert "Задача сохранена" in card.text
    assert app.read()["body"] == text and app.read()["due"] == due


def test_midnight_boundary_requires_date_and_can_be_cancelled(tmp_path: Path) -> None:
    app = december(tmp_path)
    text = "в полночь с пятницы позвонить"
    prompt = app.message(text)
    assert (
        "Уточните" in prompt.text and "25.12" in prompt.text and "26.12" in prompt.text
    )
    assert not list(tmp_path.rglob("*.md"))
    app.click(prompt, "Отмена")
    app.restart()
    app.message(text)
    app.click(prompt, "Пт 25.12 · 00:00")
    answer(app, "в 5", 101)
    assert not list(tmp_path.rglob("*.md"))
    prompt = app.message(text, 21)
    app.click(prompt, "Сб 26.12 · 00:00")
    assert app.read()["due"] == "2026-12-26T00:00"


@pytest.mark.parametrize(
    "phrase",
    ["31 февраля", "в 25:00", "сегодня в 12", "в 15:00 или 16:00", "в 5"],
    ids=["february", "invalid", "past", "choice", "delayed"],
)
def test_uncertain_input_is_not_scheduled(tmp_path: Path, phrase: str) -> None:
    app = december(tmp_path)
    app.now = datetime.fromisoformat("2026-12-19T17:01+03:00")
    prompt = app.message("/task " + phrase + " позвонить")
    assert "Уточните" in prompt.text and not list(tmp_path.rglob("*.md"))
    app.click(prompt, "Отмена")
    app.click(prompt, "Без срока")
    assert not list(tmp_path.rglob("*.md"))


def test_local_input_never_sends_text_to_ai(tmp_path: Path) -> None:
    from unittest.mock import patch

    # Telegram is intercepted by Scenario. libpq owns its own database socket.
    with patch(
        "socket.socket.connect", side_effect=OSError("Network disabled")
    ) as connect:
        app = december(tmp_path)
        app.message("завтро в 7 позвонить")
        app.message("/task звтпршм к веечру позвонить", 3)
        app.message("Может, завтра позвонить?", 4)
        app.message("/note Завтро вечером позвонить", 5)
        connect.assert_not_called()
    assert len(list(tmp_path.rglob("*.md"))) == 3


def test_invalid_day_keeps_known_hour(tmp_path: Path) -> None:
    app = december(tmp_path)
    prompt = app.message("/task 31 февраля в 7 позвонить")
    assert "Такой даты нет" in prompt.text
    app.restart()
    answer(app, "28 декабря", 101)
    assert app.read()["due"] == "2026-12-28T19:00"


def test_tomorrow_button_handles_clock_change(tmp_path: Path) -> None:
    app = Scenario(tmp_path, "Europe/Berlin")
    app.sent = app.now = datetime.fromisoformat("2027-03-27T00:00Z")
    card = app.message("/task в 02:30 позвонить")
    saved = app.read()
    app.reschedule(card, "На завтра")
    assert app.read() == saved and "Уточните" in app.messages[-1].text
    answer(app, "03:30", 100 + len(app.messages))
    app.click(app.messages[-1], "Применить")
    assert app.read() == {**saved, "due": "2027-03-28T03:30"}


def test_choose_one_of_two_hours_after_restart(tmp_path: Path) -> None:
    app = december(tmp_path)
    prompt = app.message("/task 28-го в 15:00 или 16:00 позвонить")
    assert not list(tmp_path.rglob("*.md"))
    app.restart()
    app.click(prompt, "Пн 28.12 · 16:00")
    app.click(prompt, "Пн 28.12 · 15:00")
    assert app.read()["due"] == "2026-12-28T16:00"


@pytest.mark.parametrize(
    ("text", "due"),
    [
        ("28го в 12 позвонить", "2026-12-28T12:00"),
        ("завт в 10 позвонить", "2026-12-20T10:00"),
        ("в пт в 18 позвонить", "2026-12-25T18:00"),
        ("28го декабря позвонить", "2026-12-28"),
        ("28го этого месяца позвонить", "2026-12-28"),
        ("28 числа в 12, мне нужно сделать то-то", "2026-12-28T12:00"),
        ("28го июля позвонить", "2026-07-28"),
    ],
    ids=[
        "ordinal",
        "tomorrow",
        "weekday",
        "month",
        "this-month",
        "comma",
        "explicit-month",
    ],
)
def test_informal_calendar_input(tmp_path: Path, text: str, due: str) -> None:
    app = december(tmp_path)
    if "июля" in text:
        app.sent = app.now = datetime.fromisoformat("2026-01-04T16:00+03:00")
    else:
        app.sent = app.now = datetime.fromisoformat("2026-12-19T09:00+03:00")
    card = app.message(text)
    assert "Задача сохранена" in card.text
    assert app.read()["due"] == due and app.read()["body"] == text


@pytest.mark.parametrize(
    ("text", "due"),
    [
        ("Прочитать «Завтро в 7»", None),
        ("Проверить 'завт в 10'", None),
        ('Переписать "28го декабря"', None),
        ("Проверить «Напомни завтра в 19:00» в пт", "2026-12-25"),
        ("Исправить `в понеделник` завтра", "2026-12-20"),
        ("Записать «Каждый понедельник в 7»", None),
        ("Завтрак в 10 приготовить", "2026-12-19T10:00"),
        ("Купить 12 батареек", None),
        ("Подготовить отчёт о декабре", None),
    ],
    ids=[
        "book",
        "single-quotes",
        "quoted-ordinal",
        "quoted-reminder",
        "code",
        "quoted-repeat",
        "breakfast",
        "quantity",
        "unrelated",
    ],
)
def test_literal_calendar_words(tmp_path: Path, text: str, due: str | None) -> None:
    app = december(tmp_path)
    app.sent = app.now = datetime.fromisoformat("2026-12-19T09:00+03:00")
    card = app.message("/task " + text)
    assert "Задача сохранена" in card.text
    saved = app.read()
    assert saved.get("due") == due and "repeat" not in saved
    assert saved["body"] == text


@pytest.mark.parametrize(
    ("text", "due"),
    [
        ("в понедельнки позвонить", "2026-12-21"),
        ("в следующую пятнцу позвонить", "2027-01-01"),
        ("во вторнник позвонить", "2026-12-22"),
        ("В понедельни позвонить", "2026-12-21"),
        ("28 декарзя позвонить", None),
        ("28 деакбря позвонить", "2026-12-28"),
        ("28го декаьря позвонить", "2026-12-28"),
        ("заврта в 18 позвонить", "2026-12-20T18:00"),
        ("послезавтро в 7 позвонить", "2026-12-21T19:00"),
        ("Проверить пятнцу", None),
        ("Исправить декарбря", None),
        ("Проверить в «понедельнки»", None),
    ],
    ids=[
        "swap",
        "missing",
        "extra",
        "missing-final",
        "two-edits",
        "month-swap",
        "month-substitution",
        "tomorrow",
        "after-tomorrow",
        "no-preposition",
        "no-number",
        "quoted",
    ],
)
def test_calendar_spelling_needs_context(
    tmp_path: Path, text: str, due: str | None
) -> None:
    app = december(tmp_path)
    if "28го" in text:
        app.sent = app.now = datetime.fromisoformat("2026-11-19T16:00+03:00")
    card = app.message("/task " + text)
    if text == "28 декарзя позвонить":
        assert "Уточните" in card.text and not list(tmp_path.rglob("*.md"))
        assert not app.tick("2026-12-19T13:01Z")
        app.click(card, "Без срока")
        card = app.messages[-1]
    assert "Задача сохранена" in card.text
    assert app.read().get("due") == due
    assert app.read()["body"] == text


def test_typo_does_not_override_invalid_number(tmp_path: Path) -> None:
    app = december(tmp_path)
    prompt = app.message("32 деакбря в 7 позвонить")
    assert "Такой даты нет" in prompt.text
    assert not list(tmp_path.rglob("*.md"))
