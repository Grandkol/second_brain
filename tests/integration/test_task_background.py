import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from second_brain.ai import Model, Provider
from tests.integration.ai_stub import completed
from tests.integration.scenario import Scenario
from tests.integration.test_task_ai import PHRASE

pytestmark = pytest.mark.usefixtures("database", "offline_ai")

START = datetime.fromisoformat("2026-10-05T18:00+03:00")
MODEL = Model("quick", "Fast", Decimal("0.04"))
ANSWER = {"kind": "task", "when": "завтра вечером"}
DELAYS_MS = (999, 1000, 1001, 8000)


def test_json_mode_requires_instruction_in_input(tmp_path: Path) -> None:
    statuses = []

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        messages = body["input"]
        if "JSON" not in str(messages):
            statuses.append(400)
            return 400, {"error": {"code": "invalid_request_error"}}
        prompt, data = messages
        assert prompt["role"] == "developer" and "JSON" in prompt["content"]
        assert data["role"] == "user" and json.loads(data["content"])["text"] == PHRASE
        assert body["store"] is False and not body.get("tools")
        statuses.append(200)
        return completed(ANSWER)

    assert exchange("", {}, {"input": PHRASE}, 1)[0] == 400
    app = Scenario(tmp_path, provider=Provider((MODEL,), exchange))
    app.now = app.sent = START
    question = app.message(PHRASE)
    assert statuses == [400, 200]
    assert "06.10.2026 20:00" in question.text


@pytest.mark.parametrize("delay_ms", DELAYS_MS)
def test_one_card_from_registration_to_checked_time(
    tmp_path: Path, delay_ms: int
) -> None:
    import asyncio
    from datetime import timedelta
    from threading import Event
    from time import monotonic
    from unittest.mock import patch

    from aiogram import Bot
    from aiogram.methods import SendMessage

    from tests.test_capture import incoming

    release = Event()
    calls = []

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        calls.append(timeout)
        release.wait(3)
        return completed(ANSWER)

    app = Scenario(tmp_path, provider=Provider((MODEL,), exchange))
    app.now = app.sent = START

    async def simulate() -> None:
        started = monotonic()
        first = asyncio.Event()

        async def telegram(bot: Bot, method: object, **kwargs: object) -> object:
            if isinstance(method, SendMessage):
                assert monotonic() - started <= 1
                first.set()
            return await app.exchange(bot, method, **kwargs)

        with patch.object(app.bot.session, "make_request", side_effect=telegram):
            work = asyncio.create_task(
                app.dispatcher.feed_update(app.bot, incoming(text=PHRASE, date=START))
            )
            try:
                await asyncio.wait_for(first.wait(), 1.5)
                assert "Разбираю" in app.messages[0].text
                app.now = START + timedelta(milliseconds=delay_ms)
            finally:
                release.set()
                await work

    asyncio.run(simulate())
    assert len(calls) == 1 and 8 < calls[0] <= 30
    assert len(app.messages) == 2 and app.edits == [101]
    assert "06.10.2026 20:00" in app.messages[-1].text
    app.restart()
    app.message(PHRASE)
    assert len(calls) == 1 and len(app.messages) == 2
    assert "Остаток $14,96" in app.message("/budget", 3).text


def test_cancel_background_twice_while_in_flight(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from unittest.mock import patch

    from aiogram import Bot

    started, shown, release = Event(), Event(), Event()

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        started.set()
        release.wait(5)
        return completed(ANSWER)

    app = Scenario(tmp_path, provider=Provider((MODEL,), exchange))
    app.now = app.sent = START
    telegram = app.exchange

    async def observe(bot: Bot, method: object, **kwargs: object) -> object:
        result = await telegram(bot, method, **kwargs)
        shown.set()
        return result

    with (
        patch.object(app, "exchange", side_effect=observe),
        ThreadPoolExecutor() as pool,
    ):
        work = pool.submit(app.message, PHRASE)
        try:
            assert started.wait(1) and shown.wait(1)
            card = app.messages[0]
            app.click(card, "Отменить")
            app.click(card, "Отменить")
            assert "отмен" in app.messages[-1].text.lower()
        finally:
            release.set()
            work.result()
    app.restart()
    app.message(PHRASE)
    assert app.edits == [101] and len(app.messages) == 2
    assert not list(tmp_path.rglob("*.md"))
    assert "Остаток $14,96" in app.message("/budget", 4).text


def test_nearby_advance_signal_cannot_wait_for_model(tmp_path: Path) -> None:
    from tests.integration.test_task_ai import Wire

    wire = Wire()
    app = Scenario(tmp_path, provider=Provider((MODEL,), wire))
    app.now = app.sent = START.replace(second=50)
    reply = app.message("Просьба мне сегодння в 18:16 позвонить, напомни за 15 минут")
    assert "сигнал не назначен" in reply.text.lower()
    assert not wire.bodies and not list(tmp_path.rglob("*.md"))


@pytest.mark.parametrize("failure", ["cannot-edit", "unknown-edit", "unknown-send"])
def test_failed_card_delivery_respects_uncertainty(
    tmp_path: Path, failure: str
) -> None:
    from threading import Event
    from unittest.mock import patch

    from aiogram import Bot
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import EditMessageText, SendMessage

    release = Event()

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        release.wait(2)
        return completed(ANSWER)

    app = Scenario(tmp_path, provider=Provider((MODEL,), exchange))
    app.now = app.sent = START
    telegram = app.exchange

    attempts = []

    async def fail(bot: Bot, method: object, **kwargs: object) -> object:
        attempts.append(type(method))
        if isinstance(method, SendMessage) and not release.is_set():
            release.set()
            if failure == "unknown-send":
                raise OSError
        if isinstance(method, EditMessageText):
            if failure == "cannot-edit":
                raise TelegramBadRequest(
                    method=method, message="Message can't be edited"
                )
            raise OSError
        return await telegram(bot, method, **kwargs)

    with patch.object(app, "exchange", side_effect=fail):
        from tests.test_capture import incoming

        app.feed(incoming(text=PHRASE, date=START))
    app.restart()
    assert (
        attempts
        == {
            "cannot-edit": [SendMessage, EditMessageText, SendMessage],
            "unknown-edit": [SendMessage, EditMessageText],
            "unknown-send": [SendMessage],
        }[failure]
    )
    if failure == "cannot-edit":
        assert len(app.messages) == 2
    else:
        assert len(app.messages) == int(failure == "unknown-edit")
        app.click(app.message("/ai", 3), "Очередь")
        app.click(app.messages[-1], "Повторить вопрос")
    assert "06.10.2026 20:00" in app.messages[-1].text
    app.click(app.messages[-1], "Без срока")
    assert app.read()["body"] == PHRASE
    assert "Остаток $14,96" in app.message("/budget", 4).text


def test_polling_command_and_alarm_while_waiting_across_midnight(
    tmp_path: Path,
) -> None:
    import asyncio
    from datetime import timedelta
    from threading import Event
    from unittest.mock import patch

    from aiogram import Bot
    from aiogram.methods import EditMessageText, GetMe, GetUpdates, SendMessage
    from aiogram.types import User

    from second_brain.bot import run_bot
    from tests.integration.scenario import DB
    from tests.test_capture import OWNER, incoming

    release = Event()
    calls = []

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        calls.append(timeout)
        release.wait(5)
        return completed(ANSWER)

    app = Scenario(tmp_path, provider=Provider((MODEL,), exchange))
    start = START.replace(hour=23, minute=59, second=57)
    app.now = app.sent = start
    app.message("/task Завтра в 00:00 проверить таймер", 1)

    async def simulate() -> None:
        status = asyncio.Event()
        done = asyncio.Event()

        async def telegram(bot: Bot, method: object, **kwargs: object) -> object:
            if isinstance(method, GetMe):
                return User(id=bot.id, is_bot=True, first_name="Demo")
            if isinstance(method, GetUpdates):
                if not method.offset:
                    return [incoming(text=PHRASE, date=app.sent)]
                if method.offset == 2:
                    await status.wait()
                    app.now = start + timedelta(seconds=2)
                    return [
                        incoming(
                            text="/settings вечером 21:00", message_id=3, date=app.now
                        ).model_copy(update={"update_id": 2})
                    ]
                await asyncio.Future[None]()
            if isinstance(method, SendMessage):
                if "Разбираю" in method.text:
                    status.set()
                if "21:00" in method.text:
                    assert app.now == start + timedelta(seconds=2)
                    app.now = start + timedelta(seconds=3)
                if "таймер" in method.text:
                    assert app.now == start + timedelta(seconds=3)
                    app.now = start + timedelta(seconds=8)
                    release.set()
            if isinstance(method, EditMessageText):
                done.set()
            return await app.exchange(bot, method, **kwargs)

        with patch.object(app.bot.session, "make_request", side_effect=telegram):
            task = asyncio.create_task(
                run_bot(
                    app.bot,
                    OWNER,
                    tmp_path,
                    DB,
                    clock=lambda: app.now,
                    provider=app.provider,
                )
            )
            try:
                await asyncio.wait_for(done.wait(), 4)
            finally:
                release.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(simulate())
    assert len(calls) == 1 and app.edits == [102]
    assert app.now == start + timedelta(seconds=8)
    assert "06.10.2026 20:00" in app.messages[-1].text
    assert not app.tick(app.now.isoformat())
    assert "Остаток $14,96" in app.message("/budget", 4).text


def test_time_for_another_request_is_not_offered(tmp_path: Path) -> None:
    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        return completed({"kind": "task", "when": "в пятницу в 10"})

    app = Scenario(tmp_path, provider=Provider((MODEL,), exchange))
    app.now = app.sent = START
    question = app.message(PHRASE)
    assert "Неверный формат" in question.text
    assert "пятниц" not in question.text.lower() and not list(tmp_path.rglob("*.md"))
    assert "Остаток $14,96" in app.message("/budget", 4).text


def test_cancel_after_paid_plan_before_deadline_check(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from unittest.mock import patch

    from aiogram import Bot

    shown, checking, release = Event(), Event(), Event()
    due = datetime.fromisoformat("2026-10-06T15:00+03:00")

    class PausedClock(datetime):
        def __gt__(self, other: date, /) -> bool:
            if other == due:
                checking.set()
                assert release.wait(5)
            assert isinstance(other, datetime)
            return super().__gt__(other)

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        assert shown.wait(3)
        app.now = PausedClock.fromisoformat("2026-10-05T18:00:08+03:00")
        return completed({"note": 1, "tasks": [2]})

    app = Scenario(tmp_path, provider=Provider((MODEL,), exchange))
    app.sent = app.now = START
    owner = Scenario(tmp_path)
    telegram = app.exchange

    async def observe(bot: Bot, method: object, **kwargs: object) -> object:
        result = await telegram(bot, method, **kwargs)
        shown.set()
        return result

    with (
        patch.object(app, "exchange", side_effect=observe),
        ThreadPoolExecutor() as pool,
    ):
        work = pool.submit(
            app.message, "Для выставки подходит синий. Позвонить завтра в 15"
        )
        try:
            assert checking.wait(5)
            owner.ids.update(app.ids)
            owner.click(app.messages[0], "Отменить")
        finally:
            release.set()
            work.result()
    app.restart()
    assert not list(tmp_path.rglob("*.md"))
    assert "отменена" in owner.messages[-1].text
    assert "Остаток $14,96" in app.message("/budget", 4).text


def test_fast_result_with_lost_receipt_is_not_sent_twice(tmp_path: Path) -> None:
    from unittest.mock import patch

    from aiogram import Bot

    app = Scenario(tmp_path)
    exchange = app.exchange

    async def lose(bot: Bot, method: object, **kwargs: object) -> object:
        await exchange(bot, method, **kwargs)
        raise OSError("no receipt")

    with patch.object(app, "exchange", side_effect=lose):
        app.message("/task Купить билет")
    app.restart()
    app.message("/task Купить билет")
    assert len(app.messages) == 1 and app.read()["body"] == "Купить билет"
