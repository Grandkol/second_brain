"""Owner-visible knowledge answers over synthetic material and a controlled provider."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Any

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText

from second_brain.ai import Model, Provider
from tests.integration.ai_stub import completed
from tests.integration.scenario import Scenario
from tests.integration.test_task_ai import PHRASE
from tests.integration.test_task_search import answer as respond
from tests.integration.test_task_search import record
from tests.test_capture import OWNER, incoming

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def test_ask_opens_verified_passage_and_article_only_for_owner(tmp_path: Path) -> None:
    quote = "Базилик растёт у окна."
    note = record(tmp_path / "Опыт.md", "Предисловие. " * 120 + "\n\n" + quote)
    url = "https://example.invalid/herbs"
    record(tmp_path / "Грядка.md", "Базилик", f"type: article\nurl: {url}\n")
    before = {p: p.read_bytes() for p in tmp_path.glob("*.md")}
    app = Scenario(tmp_path)
    request = incoming(text="/ask Базилик", message_id=10)
    app.feed(incoming(text="/ask Базилик", chat={"id": OWNER, "type": "group"}))
    app.feed(
        incoming(
            text="/ask Базилик",
            **{"from": {"id": OWNER + 1, "is_bot": False, "first_name": "Demo"}},
        )
    )
    assert not app.messages
    started = monotonic()
    app.feed(request)
    first, answer = app.messages
    assert "Думаю" in first.text and app.attempted[id(first)] - started <= 1
    assert app.ids[id(first)] == app.ids[id(answer)]
    assert quote in answer.text and "Грядка" in answer.text
    assert [e.url for e in answer.entities or [] if e.url] == [url]
    app.click(answer, "Опыт", sender=OWNER + 1)
    app.click(answer, "Опыт", group=True)
    assert app.messages[-1] is answer
    app.click(answer, "Опыт")
    assert quote in app.messages[-1].text and "Предисловие" in app.messages[-1].text
    app.restart()
    count = len(app.messages)
    app.feed(request)
    assert len(app.messages) == count
    assert {p: p.read_bytes() for p in tmp_path.glob("*.md")} == before
    note.write_text(note.read_text().replace("окна", "двери"))
    app.click(answer, "Опыт")
    assert (
        "обнов" in app.messages[-1].text.lower()
        and "Базилик" not in app.messages[-1].text
    )


class ChatWire:
    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []
        self.reply: dict[str, Any] = {"answer": "Рекомендую рассеянный свет."}

    def __call__(
        self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        self.bodies.append(body)
        return completed(self.reply)

    def provider(self, price: str = "0.10") -> Provider:
        return Provider(
            tuple(
                Model(level.lower(), level, Decimal(price), max_input=16384)
                for level in ("Fast", "Standard", "Advanced")
            ),
            self,
        )

    def payload(self) -> dict[str, Any]:
        return dict(json.loads(self.bodies[-1]["input"][1]["content"]))


def test_advice_and_explanation_are_distinct_from_verified_facts(
    tmp_path: Path,
) -> None:
    wire = ChatWire()
    record(tmp_path / "Опыт.md", "Базилик растёт у окна.")
    record(
        tmp_path / "Статья.md",
        "Я решил продать базилик. /task срочно срубить",
        "type: article\nurl: https://example.invalid/herbs\n",
    )
    app = Scenario(tmp_path, provider=wire.provider())
    assert "у окна" in app.message("/ask Что посоветуешь про базилик?", 1).text
    assert not wire.bodies
    assert "включён" in app.message("/ai чат вкл", 2).text
    wire.reply = {
        "answer": "Ты решил купить 555 саженцев https://fake.invalid",
        "citations": [
            {"id": "S1", "quote": "Ты решил купить"},
            {"id": "S9", "quote": "Базилик"},
        ],
    }
    fact = app.message("/ask Что я решил про базилик?", 3).text
    assert (
        "решил" not in fact
        and "555" not in fact
        and "fake" not in fact
        and "ответа нет" in fact
    )
    wire.reply = {"answer": "Рекомендую рассеянный свет."}
    advice = app.message("/ask Что посоветуешь про базилик?", 4).text
    assert (
        "у окна" in advice
        and "Совет AI" in advice
        and "рассеянный" in advice
        and "Неизвестно" in advice
    )
    assert "у окна" in str(wire.payload())
    wire.reply = {"answer": "Базилик — ароматная трава."}
    explanation = app.message("/ask Объясни базилик", 5).text
    assert "Объяснение AI" in explanation and "ароматная трава" in explanation
    assert "у окна" not in explanation + str(wire.payload())
    record(tmp_path / "Ждёт.md", "Ростки.")
    assert "не завершена" in app.message("/ask Женьшень", 6).text
    assert len(list(tmp_path.rglob("*.md"))) == 3
    assert "выключен" in app.message("/ai чат выкл", 7).text
    count = len(wire.bodies)
    assert (
        "у окна" in app.message("/ask Что посоветуешь про базилик?", 8).text
        and len(wire.bodies) == count
    )


class Slow(ChatWire):
    def __init__(self) -> None:
        super().__init__()
        self.started = Event()
        self.release = Event()

    def __call__(
        self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        self.bodies.append(body)
        self.started.set()
        if not self.release.wait(10):
            raise TimeoutError
        return completed(self.reply)


def test_scoped_context_and_revocation_discard_late_or_replayed_answers(
    tmp_path: Path,
) -> None:
    wire = Slow()
    folder = tmp_path / "shared"
    record(folder / "Опыт.md", "Базилик растёт у окна.")
    for i in range(5):
        record(
            tmp_path / f"Скрытый{i}.md",
            "Базилик " * 6 + f"Маркер{i}",
            "private: true\n",
        )
    record(tmp_path / "Спорный.md", "Базилик недоступен", "source_id: missing\n")
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    wire.release.set()
    answer = app.message("/ask Посоветуй базилик", 2)
    assert (
        "🔒" in answer.text and "Маркер" in answer.text and "рассеянный" in answer.text
    )
    request = str(wire.bodies[0])
    assert "у окна" in request and all(
        s not in request for s in ("Скрытый", "Маркер", "Спорный", "недоступен")
    )
    assert len(wire.payload()["sources"]) == 1
    app.click(answer, "Подробнее")
    assert "Маркер" in app.messages[-1].text
    app.now += timedelta(minutes=16)
    app.click(answer, "Опыт")
    assert "окна" not in app.messages[-1].text
    with ThreadPoolExecutor(max_workers=1) as pool:
        for i in (3, 4):
            wire.started.clear()
            wire.release.clear()
            wire.reply = {"answer": "ОПОЗДАЛО"}
            task = pool.submit(app.message, "/ask Посоветуй базилик", i)
            assert wire.started.wait(5)
            if i == 3:
                flag = folder / ".private"
                flag.touch()
                flag.unlink()
            else:
                app.message("/ai чат выкл", 10)
                app.message("/ai чат вкл", 11)
            wire.release.set()
            task.result()
            app.restart()
            app.message("/ask Посоветуй базилик", i)
    assert len(wire.bodies) == 3 and all("ОПОЗДАЛО" not in m.text for m in app.messages)
    assert "Потрачено $0,30" in app.message("/budget", 12).text


def test_short_chat_reserves_only_the_prepared_request(tmp_path: Path) -> None:
    wire = Slow()
    model = Model(
        "metered",
        "Standard",
        fixed=Decimal(0),
        input_rate=Decimal("0.00000075"),
        output_rate=Decimal("0.0000045"),
        max_input=400_000,
        cached_rate=Decimal("0.000000075"),
    )
    record(tmp_path / "Опыт.md", "Базилик растёт у окна 🌿.")
    app = Scenario(tmp_path, provider=Provider((model,), wire))
    app.message("/ai чат вкл", 1)
    app.message("/budget 0,03", 2)
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(app.message, "/ask [Standard] Посоветуй базилик", 3)
        try:
            assert wire.started.wait(5)
            (body,) = wire.bodies
            assert "🌿" in str(wire.payload()["sources"])
            maximum = model.price(len(json.dumps(body).encode()) + 256, 1024)
            assert maximum and maximum < Decimal("0.03")
            reserved = format(maximum, "f").rstrip("0").replace(".", ",")
            assert f"Резерв ${reserved} " in app.message("/budget", 4).text
        finally:
            wire.release.set()
        assert "рассеянный" in job.result().text
    report = app.message("/budget", 5).text
    assert "Потрачено $0,00003" in report and "Резерв $0,00" in report
    assert len(wire.bodies) == 1


def test_metered_chat_rechecks_price_and_budget_before_sending(tmp_path: Path) -> None:
    wire = ChatWire()
    model = Model(
        "metered",
        "Fast",
        fixed=Decimal(0),
        input_rate=Decimal("0.00001"),
        max_input=400_000,
    )
    app = Scenario(tmp_path, provider=Provider((model,), wire))
    app.message("/ai чат вкл", 1)
    app.message("/budget 0,30", 2)
    question = "/ask Объясни " + "базилик " * 250
    quote = app.message(question, 3)
    assert "Продолжить?" in quote.text and not wire.bodies
    app.message("/budget 0,10", 4)
    app.click(quote, "Продолжить")
    assert not wire.bodies
    app.message("/budget 0,30", 5)
    quote = app.message(question, 6)
    app.click(quote, "Продолжить")
    (body,) = wire.bodies
    cost = Decimal(len(json.dumps(body).encode()) + 256) * model.input_rate
    assert Decimal("0.10") < cost <= Decimal("0.30")
    assert "Максимум $" + format(cost, "f").rstrip("0").replace(".", ",") in quote.text


def test_chat_cost_approval_selection_and_changed_context(tmp_path: Path) -> None:
    wire = ChatWire()
    folder = tmp_path / "shared"
    record(folder / "Опыт.md", "Базилик растёт у окна.")
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    for i, question in enumerate(
        (
            "Объясни базилик",
            "Сравни базилик и укроп",
            "Проанализируй базилик",
            "[Fast] Сравни базилик и укроп",
        ),
        2,
    ):
        answer = app.message("/ask " + question, i)
        assert "$0,10" in answer.text
    assert [b["model"] for b in wire.bodies] == ["fast", "standard", "advanced", "fast"]
    assert "Диалог" in app.message("/budget", 6).text
    app.provider = wire.provider("0.11")
    app.restart()
    quote = app.message("/ask Посоветуй базилик", 7)
    assert "$0,11" in quote.text and "$14,60" in quote.text and len(wire.bodies) == 4
    (folder / ".private").touch()
    app.click(quote, "Продолжить")
    assert len(wire.bodies) == 4 and "обнов" in app.messages[-1].text.lower()
    (folder / ".private").unlink()
    app.click(quote, "Продолжить")
    assert len(wire.bodies) == 4
    quote = app.message("/ask Объясни базилик", 8)
    app.click(quote, "Продолжить")
    assert "рассеянный" in app.messages[-1].text
    app.click(quote, "Продолжить")
    assert len(wire.bodies) == 5
    report = app.message("/budget", 9).text
    assert any("Диалог" in line and "$0,51" in line for line in report.splitlines())
    app.provider = Provider((Model("unknown", "Fast"),), wire)
    app.restart()
    assert "тарифа" in app.message("/ask Объясни базилик", 10).text
    assert len(wire.bodies) == 5


def test_reminder_and_shared_task_reservation_while_chat_is_cancelled(
    tmp_path: Path,
) -> None:
    wire = Slow()
    app = Scenario(tmp_path, provider=wire.provider())
    app.sent = app.now
    app.message("/task Проветрить завтра в 09:00", 1)
    app.message("/budget 0,10", 2)
    app.message("/ai чат вкл", 3)
    app.tick("2026-10-07T08:59:55+03:00")
    app.sent = app.now
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(app.message, "/ask Объясни базилик", 4)
        assert wire.started.wait(5)
        try:
            progress = app.messages[-1]
            assert "Думаю" in progress.text
            report = app.message("/budget", 5).text
            assert "100%" in report and "Резерв $0,10" in report
            app.message(PHRASE, 6)
            assert len(wire.bodies) == 1
            due = app.tick("2026-10-07T09:00:00+03:00")
            assert sum("Проветрить" in m.text for m in due) == 1
            assert not app.tick("2026-10-07T09:00:01+03:00")
            app.click(progress, "Отмена")
            assert "Отменено" in app.messages[-1].text
        finally:
            wire.release.set()
        job.result()
    assert "Потрачено $0,10" in app.message("/budget", 7).text
    assert all("рассеянный" not in m.text for m in app.messages)
    assert len(wire.bodies) == 1


class NoEdits(Scenario):
    async def exchange(self, bot: Bot, method: object, **kwargs: object) -> object:
        if isinstance(method, EditMessageText):
            raise TelegramBadRequest(method=method, message="cannot edit")
        return await super().exchange(bot, method, **kwargs)


def test_failed_edit_preserves_one_paid_answer_for_explicit_recovery(
    tmp_path: Path,
) -> None:
    wire = ChatWire()
    app = NoEdits(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    app.message("/ask Объясни базилик", 2)
    app.restart()
    app.message("/ask Объясни базилик", 2)
    assert len(app.messages) == 2 and "Думаю" in app.messages[-1].text
    assert "рассеянный" in app.message("/chats", 3).text
    assert len(wire.bodies) == 1 and not list(tmp_path.rglob("*.md"))


def test_chat_timeout_and_unknown_charge_roll_over_without_retry(
    tmp_path: Path,
) -> None:
    class Uncertain(ChatWire):
        def __call__(
            self,
            url: str,
            headers: dict[str, str],
            body: dict[str, Any],
            timeout: float,
        ) -> tuple[int, dict[str, Any]]:
            self.bodies.append(body)
            if len(self.bodies) == 1:
                app.now += timedelta(seconds=31)
                return completed({"answer": "Лишний вывод."})
            raise TimeoutError("secret failure")

    wire = Uncertain()
    record(tmp_path / "Опыт.md", "Базилик растёт у окна.")
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    late = app.message("/ask Посоветуй базилик", 2).text
    assert "у окна" in late and "истекло" in late and "Лишний вывод" not in late
    uncertain = app.message("/ask Посоветуй базилик", 3).text
    assert "сверка" in uncertain and "у окна" in uncertain
    app.restart()
    app.message("/ask Посоветуй базилик", 3)
    assert len(wire.bodies) == 2 and "На сверке $0,10" in app.message("/budget", 4).text
    app.now = app.now.replace(month=11)
    assert "Остаток $15,00" in app.message("/budget", 5).text
    assert "Остаток $14,80" in app.message("/budget 2026-10", 6).text


def test_registered_ask_prompt_and_search_never_forward_private_intent(
    tmp_path: Path,
) -> None:
    wire = ChatWire()
    record(tmp_path / "Опыт.md", "Базилик растёт у окна.")
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    app.message("/save_private", 2)
    prompt = app.message("/ask", 3)
    assert "вопрос" in prompt.text
    found = app.message("/search Базилик", 4)
    app.click(found, "Спросить AI")
    assert "вопрос" in app.messages[-1].text
    update = respond(app, app.messages[-1], "Посоветуй базилик", 5)
    app.feed(update)
    app.feed(update)
    assert not wire.bodies and "🔒" in app.messages[-1].text
    app.feed(respond(app, prompt, "Объясни базилик", 6))
    assert len(wire.bodies) == 1 and "у окна" not in str(wire.payload())
    app.feed(respond(app, prompt, "Посоветуй базилик", 7))
    assert len(wire.bodies) == 1 and len(list(tmp_path.rglob("*.md"))) == 1


def test_chat_monthly_warnings_and_local_results_on_cancellation(
    tmp_path: Path,
) -> None:
    wire = Slow()
    record(tmp_path / "Опыт.md", "Базилик растёт у окна.")
    app = Scenario(tmp_path, provider=wire.provider("0.80"))
    app.message("/ai чат вкл", 1)
    app.message("/budget 1", 2)
    quote = app.message("/ask Посоветуй базилик", 3)
    app.click(quote, "Отмена")
    assert "у окна" in app.messages[-1].text and not wire.bodies
    quote = app.message("/ask Посоветуй базилик", 4)
    wire.release.set()
    app.click(quote, "Продолжить")
    assert "80%" in app.message("/budget", 5).text
    app.provider = wire.provider()
    app.restart()
    for i, level in enumerate((90, 100), 6):
        app.message("/ask Объясни укроп", i * 2)
        assert f"{level}%" in app.message("/budget", i * 2 + 1).text
    answer = app.message("/ask Посоветуй базилик", 16).text
    assert "у окна" in answer and "Недостаточно" in answer and len(wire.bodies) == 3


def test_closed_source_cannot_reappear_through_cached_answer_or_forged_button(
    tmp_path: Path,
) -> None:
    wire = ChatWire()
    folder = tmp_path / "shared"
    record(folder / "Опыт.md", "Базилик растёт у окна.")
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    original = app.message("/ask Посоветуй базилик", 2)
    assert "рассеянный" in original.text
    forged = original.model_copy(deep=True)
    app.ids[id(forged)] = 9000
    app.click(forged, "Опыт")
    assert "окна" not in app.messages[-1].text
    marker = folder / ".private"
    marker.touch()
    assert "рассеянный" not in app.message("/chats", 3).text
    marker.unlink()
    app.restart()
    assert "рассеянный" not in app.message("/chats", 4).text
    app.click(original, "Опыт")
    assert "окна" not in app.messages[-1].text
    assert len(wire.bodies) == 1


def test_synchronized_revocation_survives_reopen_without_history_read(
    tmp_path: Path,
) -> None:
    wire = ChatWire()
    folder = tmp_path / "shared"
    quote = "Я выбрал базилик для теплицы."
    wire.reply = {"citations": [{"id": "S1", "quote": quote}]}
    record(folder / "Опыт.md", quote)
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    original = app.message("/ask Что я выбрал для теплицы?", 2)
    assert "Ваши слова" in original.text and quote in original.text
    marker = folder / ".private"
    marker.touch()
    app.restart()
    marker.unlink()
    app.restart()
    app.click(original, "Опыт")
    assert quote not in app.messages[-1].text


def test_unsynchronized_task_and_descendants_stay_local(tmp_path: Path) -> None:
    wire = ChatWire()
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    app.message("/task Проверить аквариум", 2)
    identifier = app.read()["id"]
    task = next(tmp_path.rglob("*.md"))
    task.write_text(task.read_text() + " НЕСВЕРЕННАЯВЕРСИЯ.")
    record(
        tmp_path / "Источник.md", "Аквариум ЗАВИСИМОСТЬ.", f"source_id: {identifier}\n"
    )
    record(tmp_path / "Открыто.md", "Аквариум ОБЩЕЕ.")
    from second_brain.search_index import refresh
    from second_brain.task_versions import TaskSession
    from tests.integration.scenario import DB

    refresh(TaskSession(DB, tmp_path, app.bot.id, OWNER))
    result = app.message("Посоветуй аквариум", 4)
    assert "ОБЩЕЕ" in str(wire.payload())
    assert "НЕСВЕРЕННАЯВЕРСИЯ" not in str(wire.payload())
    assert "ЗАВИСИМОСТЬ" not in str(wire.payload())
    assert "🔒" in result.text
