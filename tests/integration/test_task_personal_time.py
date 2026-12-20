from pathlib import Path

import pytest

from tests.integration.test_task_natural_dates import december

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
    ids=["early","morning","before-lunch","noon","lunch","after-lunch","afternoon","after-work","evening","end","late","bedtime","midnight","one","five","seven","eight","twelve","eighteen","am","pm","half","hours","exact","ordinal"],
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
