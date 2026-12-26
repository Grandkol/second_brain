import logging
from collections.abc import Callable
from concurrent.futures import Future
from datetime import datetime
from pathlib import Path

import pytest
from aiogram.types import InlineKeyboardMarkup
from ruamel.yaml import YAML

from tests.integration.scenario import Scenario
from tests.integration.test_task_intent import MATERIAL, properties
from tests.test_capture import OWNER, TOKEN, incoming

pytestmark = pytest.mark.usefixtures("database")


class Recognizer:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.requests: list[tuple[str, datetime, str]] = []
        self.percent = 0
        self.response: object = {"kind": "task"}
        self.on_usage: Callable[[], None] | None = None
        self.on_retry: Callable[[], object] | None = None

    def used_percent(self) -> int:
        value = self.percent
        if self.on_usage:
            self.on_usage()
        return value

    def submit(self, text: str, created: datetime, zone: str) -> Future[object]:
        self.calls.append(text)
        self.requests.append((text, created, zone))
        response: Future[object] = Future()
        if self.on_retry and len(self.calls) == 1:
            self.on_retry()
            raise ConnectionError("synthetic-secret")
        if isinstance(self.response, Future):
            return self.response
        if isinstance(self.response, Exception):
            raise self.response
        response.set_result(self.response)
        return response


def test_private_once_only_consumed_by_new_material(tmp_path: Path) -> None:
    fast = Recognizer()
    app = Scenario(tmp_path, fast=fast)
    old = "/note Открытая"
    app.message(old, 1)
    assert "🔒" in app.message("/save_private", 2).text
    app.restart()
    app.message(old, 1)
    app.feed(
        incoming(
            text="Посторонний",
            message_id=3,
            **{"from": {"id": OWNER + 1, "is_bot": False, "first_name": "Test"}},
        )
    )
    app.feed(incoming(message_id=4, text=None, delete_chat_photo=True))
    app.message("/task", 5)
    question = app.message(MATERIAL, 6)
    assert "🔒" in question.text
    app.restart()
    app.click(question, "Создать оба")
    assert "🔒" in app.messages[-1].text
    app.message("/save_private", 2)
    assert "🔒" not in app.message("/note Новая", 7).text
    documents = list(tmp_path.rglob("*.md"))
    assert len(documents) == 4
    protected = [p for p in documents if "private: true" in p.read_text()]
    assert len(protected) == 2
    assert {properties(p).get("type", "note") for p in protected} == {"note", "task"}
    assert len(app.tick("2026-10-06T12:00Z")) == 1
    assert fast.calls == []


def test_mode_survives_restart_and_keeps_context_local(tmp_path: Path) -> None:
    fast = Recognizer()
    app = Scenario(tmp_path, fast=fast)
    assert "🔒" in app.message("/private_on", 1).text
    app.restart()
    assert "🔒" in app.message("/task Приватная", 2).text
    assert "🔒" not in app.message("/private_off", 3).text
    app.restart()
    app.message("/private_on", 1)
    app.message("/note Исходный текст", 4)
    fast.response = {"kind": "task", "when": "через два часа"}
    question = app.message("/task Материал черреез два часа", 5)
    app.click(question, "Подтвердить срок")
    app.message("/task Материал черреез два часа", 5)
    assert fast.calls == ["Материал черреез два часа"]
    (private,) = [p for p in tmp_path.rglob("*.md") if "Приватная" in p.read_text()]
    assert "private: true" in private.read_text()
    assert "01:30" in app.messages[-2].text


@pytest.mark.parametrize(("percent", "calls"), [(79, 2), (80, 2), (90, 1), (100, 0)])
def test_budget_blocks_background_retry_then_all_calls(
    tmp_path: Path, percent: int, calls: int
) -> None:
    fast = Recognizer()
    fast.percent = percent
    fast.on_retry = lambda: None
    app = Scenario(tmp_path, fast=fast)
    message = app.message("Материал")
    assert len(fast.calls) == calls
    assert (f"{percent}%" in message.text) == (percent >= 80)
    assert ("Задача" in message.text) == (calls == 2)
    assert ("Заметка" in message.text) == (calls < 2)
    app.tick("2026-10-06T07:00Z")
    assert len(fast.calls) == calls


def test_budget_changes_after_preflight(tmp_path: Path) -> None:
    fast = Recognizer()
    fast.on_usage = lambda: setattr(fast, "percent", 100)
    app = Scenario(tmp_path, fast=fast)
    assert "100%" in app.message("Может, завтра позвонить?").text
    app.click(app.messages[-1], "Создать задачу")
    assert fast.calls == []
    assert app.read()["due"] == "2026-10-06"


def reply(app: Scenario, text: str, number: int, source: int) -> None:
    app.feed(
        incoming(
            text=text,
            message_id=number,
            date=app.sent,
            reply_to_message=incoming(message_id=source).message,
        )
    )


def test_source_moves_to_private_folder_before_retry(tmp_path: Path) -> None:
    fast = Recognizer()
    app = Scenario(tmp_path, fast=fast)
    app.message("/note Источник", 1)
    (source,) = tmp_path.rglob("*.md")
    hidden = tmp_path / "Закрыто"
    hidden.mkdir()
    (hidden / ".private").touch()
    target = hidden / "Раздел"
    target.mkdir()

    def move() -> None:
        source.rename(target / "Файл.md")

    fast.on_retry = move
    reply(app, "Производная", 2, 1)
    assert fast.calls == ["Производная"]
    assert "Заметка" in app.messages[-1].text
    app.restart()
    reply(app, "Материал", 3, 1)
    reply(app, "Второй уровень", 4, 2)
    reply(app, "Неизвестный источник", 5, 404)
    assert fast.calls == ["Производная"]
    assert all(
        "private: true" in p.read_text() for p in (tmp_path / "Inbox").glob("*.md")
    )


def test_suggested_policy_remains_owner_choice(tmp_path: Path) -> None:
    fast = Recognizer()
    fast.response = {"kind": "task", "policy": "one"}
    app = Scenario(tmp_path, fast=fast)
    card = app.message("/task Ежедневно завтра в 09:00 Архив")
    assert "Оставить один" in card.text and "ранний" in card.text
    assert "missed_policy" not in app.read()
    app.click(card, "Накопить все")
    assert app.read()["missed_policy"] == "all"
    assert len(fast.calls) == 1


def test_uncertain_date_keeps_type_and_original_message_time(tmp_path: Path) -> None:
    fast = Recognizer()
    fast.response = {"kind": "task", "when": "unclear"}
    app = Scenario(tmp_path, fast=fast)
    question = app.message("Материал")
    assert "Уточните дату" in question.text
    app.restart()
    reply(app, "через два часа", 3, 101)
    assert app.read()["type"] == "task" and app.read()["due"] == "2026-10-06T01:30"
    assert fast.calls == ["Материал"]


def test_late_answer_cannot_replace_choice(tmp_path: Path) -> None:
    fast = Recognizer()
    delayed: Future[object] = Future()
    fast.response = delayed
    app = Scenario(tmp_path, fast=fast)
    question = app.message("Может, завтра позвонить?")
    app.click(question, "Сохранить заметку")
    original = app.read()
    delayed.set_result({"kind": "task", "when": "завтра 09:00"})
    app.restart()
    app.message("Может, завтра позвонить?")
    assert "type" not in original and original == app.read()
    assert len(fast.calls) == 1


def test_private_inbox_and_explicit_protected_source(tmp_path: Path) -> None:
    fast = Recognizer()
    app = Scenario(tmp_path, fast=fast)
    app.message("/note Источник", 1)
    (source,) = tmp_path.rglob("*.md")
    source.write_text(
        source.read_text().replace(
            "source: telegram", "source: telegram\nprivate: true"
        )
    )
    reply(app, "Производная", 2, 1)
    source.write_text(source.read_text().replace("private: true", "private: unknown"))
    reply(app, "Сомнительная", 3, 1)
    (source.parent / ".private").touch()
    assert "🔒" in app.message("Материал", 4).text
    assert fast.calls == []


def test_invalid_or_unavailable_provider_has_no_write_authority(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fast = Recognizer()
    app = Scenario(tmp_path, fast=fast)
    caplog.set_level(logging.DEBUG)
    fast.response = {"kind": "note"}
    app.message("/task Явная задача", 1)
    assert app.read()["type"] == "task"
    (task,) = tmp_path.rglob("*.md")
    original = task.read_bytes()
    fast.response = {
        "kind": "task",
        "id": app.read()["id"],
        "status": "completed",
        "raw": "response-marker",
    }
    assert "Заметка" in app.message("request-marker", 2).text
    fast.response = {"kind": "task", "when": "2026-02-31"}
    assert "Заметка" in app.message("Дата", 3).text
    fast.response = RuntimeError("provider-marker")
    ask = app.message("Может, завтра позвонить?", 4)
    app.click(ask, "Создать задачу")
    assert "06.10.2026" in app.messages[-1].text
    fast.response = {"kind": "unclear"}
    app.click(app.message("Текст", 5), "Сохранить заметку")
    assert "Заметка" in app.messages[-1].text
    assert task.read_bytes() == original
    assert fast.calls == ["request-marker", "Дата", "Может, завтра позвонить?", "Текст"]
    assert isinstance(ask.reply_markup, InlineKeyboardMarkup)
    data = ask.reply_markup.inline_keyboard[0][0].callback_data
    assert data and data not in caplog.text
    for secret in (
        "request-marker",
        "response-marker",
        "provider-marker",
        "Явная задача",
        "callback_query",
        TOKEN,
    ):
        assert secret not in caplog.text


def test_private_mode_between_attempts_blocks_retry(tmp_path: Path) -> None:
    fast = Recognizer()
    app = Scenario(tmp_path, fast=fast)
    other = Scenario(tmp_path)
    fast.on_retry = lambda: other.message("/private_on", 3)
    assert "🔒" in app.message("Материал", 2).text
    assert fast.calls == ["Материал"]
    assert app.read()["private"] is True


def test_recheck_folder_after_preflight(tmp_path: Path) -> None:
    fast = Recognizer()
    app = Scenario(tmp_path, fast=fast)
    marker = tmp_path / ".private"

    def change_permission() -> None:
        if fast.percent:
            marker.touch()
        fast.percent = 10

    fast.on_usage = change_permission
    assert "🔒" in app.message("Материал").text
    assert fast.calls == []


def test_digest_chain_always_private(tmp_path: Path) -> None:
    fast = Recognizer()
    app = Scenario(tmp_path, fast=fast)
    app.message("/note Материал", 1)
    (note,) = tmp_path.rglob("*.md")
    app.message("/tasks")
    digest = tmp_path / "Сводки" / "Задачи.md"
    fields = YAML(typ="safe").load(digest.read_text().split("---")[1])
    note.write_text(
        note.read_text().replace(
            "source: telegram", f"source: telegram\nsource_id: {fields['id']}"
        )
    )
    digest.write_text(digest.read_text().replace("private: true\n", ""))
    reply(app, "Производная", 3, 1)
    assert fast.calls == []
    assert fields.get("private") is True


def test_unresolved_source_stays_local(tmp_path: Path) -> None:
    from tests.integration.test_task_obsidian import copies, proof

    app, path, peer = copies(tmp_path)
    app.message(proof(peer), 3)
    path.write_text(
        path.read_text().replace("status: active", "status: active\nprivate: true")
    )
    app.tick("2026-10-06T01:00Z")
    app.tick("2026-10-06T01:01Z")
    app.click(app.messages[0], "Перенести срок")
    app.reschedule(app.messages[-1], "На завтра")
    path.write_text(peer.read_text().replace("T15:00", "T14:00"))
    fast = Recognizer()
    app.fast = fast
    app.restart()
    assert "Конфликт" in app.tick("2026-10-06T01:02Z")[0].text
    reply(app, "Производная", 4, 2)
    assert fast.calls == []
    assert "🔒" in app.messages[-1].text


def test_local_deadline_precedes_uncertain_proposal(tmp_path: Path) -> None:
    fast = Recognizer()
    fast.response = {"kind": "task", "when": "unclear"}
    app = Scenario(tmp_path, fast=fast)
    app.message("/task Завтра в 15:00 отчёт")
    assert app.read()["due"] == "2026-10-06T15:00"


def test_private_matches_digest_and_overlap_stay_local_on_retry(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    fast = Recognizer()
    app = Scenario(tmp_path, fast=fast)
    app.message("/private_on", 1)
    app.message("/note История Полярис", 2)
    app.message("/task Завтра с 14 до 16 репетиция Орион", 3)
    warning = app.message("/task Завтра 15:30–16:30 концерт Сириус", 4)
    assert "Пересечение · 30 мин" in warning.text
    app.click(warning, "Оставить оба")
    app.message("/task Оплатить интернет Антарес", 5)
    app.message("/task Оплатить интернет Вега", 6)
    digest = app.message("/tasks", 7)
    names = ("Орион", "Сириус", "Антарес", "Вега")
    assert all(name in digest.text for name in names)
    summary = (tmp_path / "Сводки" / "Задачи.md").read_text()
    assert "private: true" in summary and all(name in summary for name in names)
    choice = app.message("Я уже оплатил интернет", 8)
    assert "Антарес" in choice.text and "Вега" in choice.text

    app.message("/private_off", 9)
    start = len(app.messages)
    app.click(choice, "Выбрать 1")
    assert "Уточните" in app.message("Лучше в 17", 10).text
    fast.on_retry = lambda: None
    fast.response = {"kind": "task", "when": "завтра вечером"}
    request = "Просьба мне завтрраа вечирм позвонить"
    assert "06.10.2026 20:00" in app.message(request, 11).text
    assert fast.requests == [(request, app.sent, "Europe/Moscow")] * 2
    for marker in (*names, "Полярис", "Пересечение", "15:30", "Я уже оплатил"):
        assert all(marker not in msg.text for msg in app.messages[start:])
        assert marker not in caplog.text
    for marker in (request, "завтра вечером", "synthetic-secret", "type: digest"):
        assert marker not in caplog.text
