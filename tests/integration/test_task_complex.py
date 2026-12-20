import logging
from concurrent.futures import Future
from pathlib import Path

import pytest

from tests.integration.scenario import Scenario
from tests.integration.test_task_privacy import Recognizer, reply
from tests.test_capture import OWNER

pytestmark = pytest.mark.usefixtures("database")


def test_local_task_has_priority(tmp_path: Path) -> None:
    fast = Recognizer()
    fast.response = {"kind": "note"}
    app = Scenario(tmp_path, fast=fast)
    card = app.message("Завтро в 7 позвонить")
    assert "06.10.2026 19:00" in card.text
    assert app.read()["type"] == "task"
    app.message("/task Купить 12 батареек", 3)
    app.message("/note Завтра в 7 позвонить", 4)
    app.message("Идея для статьи", 5)
    app.message("Заметка про завтрраа", 6)
    assert not fast.calls


def test_owner_confirms_one_checked_time_after_restart(tmp_path: Path) -> None:
    fast = Recognizer()
    fast.response = {"kind": "task", "when": "завтра вечером"}
    app = Scenario(tmp_path, fast=fast)
    app.message("/settings вечером 21:00", 1)
    original = "Просьба мне завтрраа вечирм позвонить, напомни за 15 минут"
    question = app.message(original)
    assert "06.10.2026 21:00" in question.text
    assert not list(tmp_path.rglob("*.md"))
    app.message("/settings вечером 22:00", 3)
    app.restart()
    app.click(question, "Вт 06.10 · 21:00")
    card = app.messages[-1]
    assert "06.10.2026 21:00" in card.text and "20:45" in card.text
    record = app.read()
    assert record["body"] == original
    assert record["due"] == "2026-10-06T21:00"
    assert record["reminders"] == ["before 15"]
    app.click(question, "Без срока", query="again")
    app.restart()
    app.message(original)
    assert app.read() == record
    assert fast.calls == [original]
    (signal,) = app.tick("2026-10-06T17:45Z")
    assert "позвонить" in signal.text
    assert not app.tick("2026-10-06T18:00Z")


def test_unrelated_quantity_never_becomes_a_deadline(tmp_path: Path) -> None:
    fast = Recognizer()
    fast.response = {"kind": "task", "when": "завтра в 12"}
    app = Scenario(tmp_path, fast=fast)
    question = app.message("Может, купить 12 батареек?")
    assert "Что сделать" in question.text and not list(tmp_path.rglob("*.md"))
    app.click(question, "Создать задачу")
    assert "due" not in app.read()
    assert "21:00" in app.message("Завтра в 9 вечера позвонить", 3).text
    assert fast.calls == ["Может, купить 12 батареек?"]


@pytest.mark.parametrize(
    "response",
    [
        {"kind": "task", "when": "завтра в 18:45"},
        {"kind": "task", "when": "послезавтра в 17:45"},
        {"kind": "note"},
        {"kind": "task", "when": "завтра в 17:45", "repeat": "daily"},
        {"kind": "task", "when": "завтра в 17:45", "reminders": ["due"]},
        {"kind": "task", "when": "завтра в 17:45", "policy": "one"},
        {"kind": "task", "when": "завтра 25:00"},
        RuntimeError("provider-marker"),
        None,
    ],
    ids=[
        "hour",
        "day",
        "type",
        "repeat",
        "reminders",
        "policy",
        "invalid",
        "failure",
        "refusal",
    ],
)
def test_untrusted_time_keeps_owner_hour(tmp_path: Path, response: object) -> None:
    fast = Recognizer()
    fast.response = response
    app = Scenario(tmp_path, fast=fast)
    original = "Завтрраа в 17:45 позвонить, напомни за 15 минут"
    question = app.message("/task " + original)
    assert fast.calls == [original]
    assert "Уточните дату" in question.text and "17:45" in question.text
    assert "Предложение" not in question.text
    assert not list(tmp_path.rglob("*.md"))
    app.restart()
    reply(app, "8 октября", 3, 101)
    assert app.read()["due"] == "2026-10-08T17:45"
    assert app.read()["reminders"] == ["before 15"]
    assert app.read()["body"] == original
    assert "repeat" not in app.read()


def test_cancel_uncertain_intent_after_retry_loses_permission(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fast = Recognizer()
    app = Scenario(tmp_path, fast=fast)
    caplog.set_level(logging.DEBUG)
    app.message("/note history-marker", 1)
    (source,) = tmp_path.rglob("*.md")
    fast.on_retry = lambda: (tmp_path / ".private").touch()
    original = "Может, завтрраа позвонить? request-marker?"
    reply(app, original, 2, 1)
    question = app.messages[-1]
    assert "🔒" in question.text and "Что сделать" in question.text
    app.restart()
    app.click(question, "Отмена", sender=OWNER + 1)
    app.click(question, "Отмена", group=True)
    app.click(question, "Отмена")
    assert "отменено" in app.messages[-1].text
    app.click(question, "Создать задачу")
    reply(app, original, 2, 1)
    assert "отменено" in app.messages[-1].text
    assert fast.calls == [original]
    assert list(tmp_path.rglob("*.md")) == [source]
    assert not app.tick("2026-10-06T18:00Z")
    for marker in ("history-marker", "request-marker", "synthetic-secret"):
        assert marker not in caplog.text


@pytest.mark.parametrize("case", ["late", "budget", "private", "unknown"])
def test_local_hour_correction_keeps_day_and_series(tmp_path: Path, case: str) -> None:
    fast = Recognizer()
    delayed: Future[object] = Future()
    fast.response = delayed
    app = Scenario(tmp_path, fast=fast)
    if case == "budget":
        fast.percent = 100
    if case == "private":
        app.message("/private_on", 1)
    original = "Каждый день с 8 октября вечирм делать копию"
    if case == "unknown":
        reply(app, "/task " + original, 2, 404)
    else:
        app.message("/task " + original)
    question = app.messages[-1]
    assert "08.10.2026" in question.text and "Уточните время" in question.text
    assert ("🔒" in question.text) == (case in {"private", "unknown"})
    assert ("100%" in question.text) == (case == "budget")
    assert not list(tmp_path.rglob("*.md"))
    app.restart()
    reply(app, "в 18:00", 3, 102 if case == "private" else 101)
    saved = app.read()
    assert saved["due"] == "2026-10-08T18:00" and saved["repeat"] == "daily"
    assert bool(saved.get("private")) == (case in {"private", "unknown"})
    delayed.set_result({"kind": "task", "when": "8 октября вечером"})
    app.restart()
    app.message("/task " + original)
    assert app.read() == saved
    assert fast.calls == ([original] if case == "late" else [])


def test_interval_confirmation_preserves_seconds_and_zone(tmp_path: Path) -> None:
    fast = Recognizer()
    fast.response = {"kind": "task", "when": "через два часа"}
    app = Scenario(tmp_path, "Asia/Yekaterinburg", fast=fast)
    app.sent = app.sent.replace(second=47)
    original = "Проверить лампу черреез два часа"
    question = app.message(original)
    assert (
        "06.10.2026 03:30:47" in question.text and "Asia/Yekaterinburg" in question.text
    )
    app.restart()
    app.click(question, "Подтвердить срок")
    assert "06.10.2026 03:30:47" in app.messages[-1].text
    assert app.read()["due"] == "2026-10-06T03:30:47"
    assert fast.requests == [(original, app.sent, "Asia/Yekaterinburg")]
    assert app.read()["body"] == original
    assert not app.tick("2026-10-05T22:30:46Z")
    assert len(app.tick("2026-10-05T22:30:47Z")) == 1


@pytest.mark.parametrize(
    "phrase",
    ["в 28 декарзя", "32 декарзя", "завтрраа в 25:00"],
    ids=["hour-or-day", "invalid-day", "invalid-hour"],
)
def test_model_cannot_repair_numbers(tmp_path: Path, phrase: str) -> None:
    fast = Recognizer()
    fast.response = {"kind": "task", "when": "28 декабря"}
    app = Scenario(tmp_path, fast=fast)
    question = app.message("/task Проверить " + phrase)
    assert "Уточните" in question.text and "Предложение" not in question.text
    assert not list(tmp_path.rglob("*.md"))
    app.click(question, "Отмена")
    assert not app.tick("2026-12-28T15:00Z")


def test_typo_requires_local_clarification_without_fast(tmp_path: Path) -> None:
    from tests.integration.test_task_natural_dates import december
    from tests.integration.test_task_personal_time import answer

    app = december(tmp_path)
    phrase = "Завтрраа в 17:45 позвонить"
    question = app.message(phrase)
    assert "Уточните дату" in question.text and not list(tmp_path.rglob("*.md"))
    answer(app, "завтра", 101)
    assert app.read()["body"] == phrase and app.read()["due"] == "2026-12-20T17:45"
