import asyncio
from datetime import datetime
from pathlib import Path
from shutil import copyfile

import pytest

from tests.disk import fail_directory_sync
from tests.integration.scenario import Scenario
from tests.integration.test_task_obsidian import proof
from tests.test_capture import incoming

pytestmark = pytest.mark.usefixtures("database")


def saturday(path: Path) -> Scenario:
    app = Scenario(path)
    app.now = app.sent = datetime.fromisoformat("2026-12-19T08:00+03:00")
    return app


@pytest.mark.parametrize(
    ("text", "first", "count", "last"),
    [
        ("каждый день в 9", "2026-12-19T09:00", 7, "25.12.2026 09:00"),
        ("по будням в 10", "2026-12-21T10:00", 5, "25.12.2026 10:00"),
        ("ежедневно, кроме воскресенья", "2026-12-19", 6, "25.12.2026"),
    ],
    ids=["daily", "weekdays", "except-sunday"],
)
def test_daily_schedules(
    tmp_path: Path, text: str, first: str, count: int, last: str
) -> None:
    app = saturday(tmp_path)
    card = app.message(text + " читать")
    assert "Серия" in card.text
    app.click(card, "Накопить все")
    assert app.read()["due"] == first
    week = app.message("/week").text
    assert week.count("читать") == count and last in week


@pytest.mark.parametrize(
    ("text", "first", "following"),
    [
        ("каждое 15 число", "2026-11-15", "15.12.2026"),
        ("в первую пятницу месяца", "2026-11-06", "04.12.2026"),
        ("в последний день месяца", "2026-11-30", "31.12.2026"),
        ("каждый квартал с 28 декабря", "2026-12-28", "28.03.2027"),
        ("каждый год 28 декабря", "2026-12-28", "28.12.2027"),
    ],
    ids=["sunday", "first-friday", "month-end", "quarter", "year"],
)
def test_next_occurrence_after_completion(
    tmp_path: Path, text: str, first: str, following: str
) -> None:
    app = Scenario(tmp_path)
    app.now = app.sent = datetime.fromisoformat("2026-11-01T08:00+03:00")
    card = app.message(text + " в 10 читать")
    assert "Серия" in card.text
    app.click(card, "Накопить все")
    assert app.read()["due"] == first + "T10:00"
    app.click(app.messages[-1], "Выполнено")
    app.restart()
    listing = app.message("/tasks")
    assert following + " 10:00" in listing.text
    assert following + " 10:00" in app.open_task(listing).text


@pytest.mark.parametrize(
    ("phrase", "label", "due", "next_date"),
    [
        ("каждый второй понедельник", "Пн 28.12", "2026-12-28", "11.01.2027"),
        ("каждый квартал", "Вс 20.12", "2026-12-20", "20.03.2027"),
        ("каждый год", "Сб 19.12", "2026-12-19", "19.12.2027"),
    ],
    ids=["biweekly", "quarter", "year"],
)
def test_agree_start(
    tmp_path: Path, phrase: str, label: str, due: str, next_date: str
) -> None:
    app = saturday(tmp_path)
    prompt = app.message(phrase + " в 9 читать")
    assert "начал" in prompt.text and not list(tmp_path.rglob("*.md"))
    app.restart()
    app.click(prompt, label)
    assert app.read()["due"] == due + "T09:00"
    app.click(app.messages[-1], "Накопить все")
    app.click(app.messages[-1], "Выполнено")
    assert next_date in app.message("/tasks").text


def test_explicit_month_is_not_a_series(tmp_path: Path) -> None:
    app = saturday(tmp_path)
    app.message("в последний день этого месяца читать")
    assert app.read()["due"] == "2026-12-31" and "series_id" not in app.read()


@pytest.mark.parametrize(
    ("text", "choice", "expected"),
    [
        ("каждое 31 число", "Последний день месяца", ["30.04.2027", "31.05.2027"]),
        ("каждое 31 число", "Пропустить", ["31.05.2027"]),
        (
            "каждое 31 число",
            "Первое число следующего месяца",
            ["01.05.2027", "31.05.2027"],
        ),
        (
            "каждый год 29 февраля",
            "Последний день месяца",
            ["28.02.2027", "29.02.2028"],
        ),
        ("каждый год 29 февраля", "Пропустить", ["29.02.2028"]),
        (
            "каждый год 29 февраля",
            "Первое число следующего месяца",
            ["01.03.2027", "29.02.2028"],
        ),
    ],
    ids=[
        "month-last",
        "month-skip",
        "month-next",
        "leap-last",
        "leap-skip",
        "leap-next",
    ],
)
def test_missing_day(
    tmp_path: Path, text: str, choice: str, expected: list[str]
) -> None:
    app = saturday(tmp_path)
    if "31" in text:
        app.sent = app.now = datetime.fromisoformat("2027-04-01T08:00+03:00")
    prompt = app.message(text + " в 9 читать")
    assert "нет" in prompt.text and not list(tmp_path.rglob("*.md"))
    app.restart()
    app.click(prompt, choice)
    card = app.messages[-1]
    assert choice in card.text
    app.click(card, "Накопить все")
    for day in expected:
        app.restart()
        listing = app.message("/tasks")
        assert day + " 09:00" in listing.text
        active = app.open_task(listing)
        assert choice in active.text
        app.click(active, "Выполнено")


def test_recover_policy_and_resync_occurrences(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    peer = tmp_path / "desktop"
    peer.mkdir()
    app = Scenario(vault, zone="Asia/Yekaterinburg")
    app.sent = app.now = datetime.fromisoformat("2027-03-31T08:00+05:00")
    prompt = app.message("/task Каждое 31-е в 9 читать")
    with (
        fail_directory_sync(vault / "Inbox", asyncio.CancelledError()),
        pytest.raises(asyncio.CancelledError),
    ):
        app.click(prompt, "Последний день месяца")
    original = app.read()
    assert original["missing_date"] == "last" and original["month_day"] == 31
    assert original["due"] == "2027-03-31T09:00"
    assert original["timezone"] == "Asia/Yekaterinburg"
    app.restart()
    app.click(prompt, "Пропустить")
    assert app.read() == original
    first = app.open_task(app.message("/tasks"))
    app.click(first, "Продолжить расписание")
    (server,) = (vault / "Inbox").glob("*.md")
    copy = copyfile(server, peer / server.name)
    assert "Общая версия подтверждена" in app.message(proof(copy), 4).text
    copy.write_text(copy.read_text().replace("читать", "читать архив"))
    copyfile(copy, server)
    app.restart()
    app.tick("2027-03-31T03:01Z")
    app.tick("2027-03-31T03:02Z")
    (signal,) = app.tick("2027-03-31T04:00Z", workers=2)
    assert "читать архив" in signal.text and "Сейчас · 09:00" in signal.text
    app.click(signal, "Готово")
    app.restart()
    assert "2027-03-31T09:00 completed" in server.read_text()
    assert str(original["series_id"]) in server.read_text()
    second = app.open_task(app.message("/tasks"))
    assert "30.04.2027 09:00" in second.text and "31.05.2027" in second.text
    assert "Последний день месяца" in second.text
    assert len(app.tick("2027-04-30T04:00Z", workers=2)) == 1


def test_two_series_keep_their_own_short_month_rules(tmp_path: Path) -> None:
    app = saturday(tmp_path)
    for index, choice in enumerate(("Пропустить", "Последний день месяца"), 3):
        prompt = app.message(f"/task Каждое 31-е дело {index}", index)
        app.click(prompt, choice)
        app.click(app.messages[-1], "Продолжить расписание")
    app.restart()
    app.now = datetime.fromisoformat("2027-02-28T08:00+03:00")
    today = app.message("/today").text
    assert "дело 4" in today and "дело 3" not in today
    app.now = datetime.fromisoformat("2027-03-31T08:00+03:00")
    assert app.message("/today").text.count("дело") == 2


@pytest.mark.parametrize(
    ("text", "start", "following"),
    [
        ("каждый второй понедельник с 2026-12-21", "2026-12-21", "04.01.2027"),
        ("в последний день месяца", "2026-12-31", "31.01.2027"),
        ("каждый квартал с 2027-01-31", "2027-01-31", "30.04.2027"),
    ],
    ids=["biweekly", "month-end", "quarterly"],
)
def test_anchored_calendar_dates(
    tmp_path: Path, text: str, start: str, following: str
) -> None:
    app = saturday(tmp_path)
    card = app.message(text + " читать")
    if "квартал" in text:
        app.click(card, "Последний день месяца")
        card = app.messages[-1]
    assert app.read()["due"] == start and following in card.text
    app.click(card, "Продолжить расписание")
    if "месяца" in text:
        for year, day in [(2027, 28), (2028, 29)]:
            app.now = datetime.fromisoformat(f"{year}-02-25T08:00+03:00")
            assert f"{day}.02.{year}" in app.message("/week").text


def test_invalid_calendar_policy_pauses_only_affected_series(tmp_path: Path) -> None:
    app = saturday(tmp_path)
    prompt = app.message("/task Каждое 31-е в 09:00 Архив")
    app.click(prompt, "Последний день месяца")
    app.click(app.messages[-1], "Накопить все")
    (path,) = tmp_path.rglob("*.md")
    assert "Общая версия подтверждена" in app.message(proof(path), 8).text
    path.write_text(path.read_text().replace("missing_date: last", ""))
    app.message("/task Каждый день Почта", 3)
    app.restart()
    app.tick("2026-12-19T05:02Z")
    app.tick("2026-12-19T05:03Z")
    page = app.message("/tasks").text
    assert "Архив" not in page and "Почта" in page


def test_correct_hour_keeps_calendar_and_reminders(tmp_path: Path) -> None:
    app = saturday(tmp_path)
    text = "В первую пятницу месяца в 25:00 читать, напомни за час"
    app.message(text)
    assert not list(tmp_path.rglob("*.md"))
    app.restart()
    app.feed(
        incoming(
            text="12:30",
            date=app.now,
            message_id=3,
            reply_to_message=incoming(message_id=101).message,
        )
    )
    assert app.read()["due"] == "2027-01-01T12:30"
    assert app.read()["body"] == text
    app.click(app.messages[-1], "Накопить все")
    app.click(app.messages[-1], "Выполнено")
    assert len(app.tick("2027-02-05T08:30Z", workers=2)) == 1
    assert not app.tick("2027-02-05T09:30Z")


def test_personal_clock_for_series(tmp_path: Path) -> None:
    app = saturday(tmp_path)
    app.message("/settings вечером 21:00")
    app.restart()
    prompt = app.message("/task Каждое 31-е вечером встреча", 3)
    app.click(prompt, "Последний день месяца")
    data = app.read()
    assert data["due"] == "2026-12-31T21:00"
    assert data["reminders"] == ["before 1440", "before 60", "due"]
