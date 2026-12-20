import logging
from pathlib import Path
from typing import NamedTuple
from unittest.mock import patch

import pytest
from aiogram.types import InlineKeyboardMarkup

from tests.integration.test_task_natural_dates import december
from tests.test_capture import TOKEN

pytestmark = pytest.mark.usefixtures("database")


class Case(NamedTuple):
    message: str
    due: str | None = None
    reminders: tuple[str, ...] = ()
    kind: str = "task"


# Local time at submission: Saturday, 19 December 2026 at 16:00 in Moscow.
DATES = {
    "28 числа в 12": "2026-12-28T12:00",
    "28-го в 12": "2026-12-28T12:00",
    "28дек в 12": "2026-12-28T12:00",
    "28 декабря": "2026-12-28",
    "28.12": "2026-12-28",
    "28 декобря": "2026-12-28",
    "28.12 в 15.30": "2026-12-28T15:30",
    "28 декабря в 15": "2026-12-28T15:00",
    "8 числа": "2027-01-08",
    "8 число следующего месяца": "2027-01-08",
    "19-го в 15": "2027-01-19T15:00",
    "19 числа в 17": "2026-12-19T17:00",
    "в 1": "2026-12-20T13:00",
    "в 2": "2026-12-20T14:00",
    "в 3": "2026-12-20T15:00",
    "в 4": "2026-12-20T16:00",
    "в 5": "2026-12-19T17:00",
    "в 6": "2026-12-19T18:00",
    "в 7": "2026-12-19T19:00",
    "в 8": "2026-12-20T08:00",
    "в 9": "2026-12-20T09:00",
    "в 10": "2026-12-20T10:00",
    "в 11": "2026-12-20T11:00",
    "в 12": "2026-12-20T12:00",
    "в 18": "2026-12-19T18:00",
    "в 07:00": "2026-12-20T07:00",
    "в 19 часов": "2026-12-19T19:00",
    "завтра в 7": "2026-12-20T19:00",
    "завтра в 7 утра": "2026-12-20T07:00",
    "завтра в 9 вечера": "2026-12-20T21:00",
    "завтра в полтретьего дня": "2026-12-20T14:30",
    "пт в 18": "2026-12-25T18:00",
    "черз пол часа": "2026-12-19T16:30",
    "через полтора часа": "2026-12-19T17:30",
    "через неделю": "2026-12-26",
    "через две недели": "2027-01-02",
    "в понедельник": "2026-12-21",
    "в эту субботу в 20": "2026-12-19T20:00",
    "в пятницу": "2026-12-25",
    "в ближайшую пятницу": "2026-12-25",
    "в следующую пятницу": "2027-01-01",
    "в начале следующей недели": "2026-12-21",
    "в конце следующей недели": "2026-12-25",
    "в последний день месяца": "2026-12-31",
    "завтро": "2026-12-20",
    "сегодян": "2026-12-19",
    "в понеделник": "2026-12-21",
    "рано утром": "2026-12-20T07:00",
    "утром": "2026-12-20T09:00",
    "до обеда": "2026-12-20T11:00",
    "в полдень": "2026-12-20T12:00",
    "в обед": "2026-12-20T13:00",
    "после обеда": "2026-12-20T14:00",
    "днём": "2026-12-20T15:00",
    "после работы": "2026-12-19T19:00",
    "вечером": "2026-12-19T20:00",
    "к концу дня": "2026-12-19T21:00",
    "поздно вечером": "2026-12-19T22:00",
    "перед сном": "2026-12-19T23:00",
    "в полночь": "2026-12-20T00:00",
}

AMBIGUOUS = (
    "8 число этого месяца",
    "8 числа этого месяца",
    "сегодня в 12",
    "на следующей неделе",
    "в выходные",
    "32 декабря",
    "31 февраля",
    "завтра в 25:00",
    "в 15:00 или 16:00",
    "в полночь с пятницы",
)


def sample() -> list[Case]:
    cases = []
    for phrase, due in DATES.items():
        default: tuple[str, ...] = ("due",) if "T" in due else ()
        if phrase in ("до обеда", "к концу дня"):
            default = ("prior_digest", "digest", "due")
        cases.append(Case(f"{phrase} позвонить", due, default))
        cases.append(Case(f"Купить билеты {phrase}", due, default))
        if "T" in due:
            cases.append(
                Case(
                    f"/task Проверить почту {phrase}, напомни за 15 минут",
                    due,
                    ("before 15",),
                )
            )
        else:
            cases.append(
                Case(f"/task {phrase} оплатить счёт", due, ("prior_digest", "digest"))
            )
    for phrase in AMBIGUOUS:
        cases.append(Case(f"{phrase} позвонить", kind="question"))
        cases.append(Case(f"/task Купить краски {phrase}", kind="question"))
        cases.append(Case(f"/note {phrase} проверить макет", kind="note"))
    cases.extend(
        [
            Case("Купить 12 батареек"),
            Case("Прочитать книгу 1984"),
            Case("/task Проверить «28 декабря в 15»"),
            Case("Купить 2-3 тетради"),
            Case("Идея для статьи про завтра в 7", kind="note"),
            Case("/note 28 числа в 12 позвонить", kind="note"),
        ]
    )
    return cases


CASES = sample()


@pytest.mark.parametrize(
    "case", CASES, ids=[f"phrase-{i:03}" for i in range(1, len(CASES) + 1)]
)
def test_local_recognition(
    tmp_path: Path, case: Case, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    with patch(
        "socket.socket.connect", side_effect=OSError("Network disabled")
    ) as connect:
        app = december(tmp_path)
        response = app.message(case.message)
        connect.assert_not_called()
    original = (
        case.message.split(" ", 1)[1] if case.message.startswith("/") else case.message
    )
    assert original not in caplog.text and TOKEN not in caplog.text
    if case.kind == "question":
        assert "Уточните" in response.text and isinstance(
            response.reply_markup, InlineKeyboardMarkup
        )
        assert not list(tmp_path.rglob("*.md"))
        return
    if isinstance(response.reply_markup, InlineKeyboardMarkup) and not list(
        tmp_path.rglob("*.md")
    ):
        pytest.fail("Unexpected clarification", pytrace=False)
    saved = app.read()
    assert saved.get("type", "note") == case.kind
    assert saved["body"] == original
    if saved.get("due") != case.due:
        pytest.fail("Incorrect due date or time", pytrace=False)
    assert saved.get("reminders", []) == list(case.reminders)
