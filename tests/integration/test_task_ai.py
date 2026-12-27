import json
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from threading import Barrier, Event
from time import monotonic, sleep
from typing import Any
from uuid import UUID, uuid4

import pytest

from second_brain.ai import AI, Model, Provider
from second_brain.task_versions import TaskSession
from tests.integration.ai_stub import completed
from tests.integration.scenario import DB, Scenario
from tests.test_capture import OWNER

pytestmark = pytest.mark.usefixtures("database", "offline_ai")

PHRASE = "Просьба мне завтрраа вечирм позвонить, напомни за 15 минут"


class Wire:
    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []

    def __call__(
        self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        assert url == "https://api.openai.com/v1/responses"
        assert body["store"] is False and "tools" not in body
        assert 0 < timeout <= 30
        self.bodies.append(body)
        return completed({"kind": "task", "when": "завтра вечером"})


def test_checked_proposal_and_payment(tmp_path: Path) -> None:
    wire = Wire()
    provider = Provider(
        (Model("quick", "Fast", fixed=Decimal("0.03")),), transport=wire
    )
    app = Scenario(tmp_path, provider=provider)
    app.message("Сегодня купил чай", 1)
    app.message("/note Может, завтрраа?", 3)
    app.message("/task " + PHRASE, 4)
    app.message("Завтра в 7 позвонить", 5)
    assert not wire.bodies
    app.message("/settings вечером 21:00", 6)
    app.sent = app.now
    question = app.message(PHRASE, 7)
    assert "07.10.2026 21:00" in question.text
    (body,) = wire.bodies
    assert body["model"] == "quick"
    payload = json.loads(body["input"][1]["content"])
    assert payload["text"] == PHRASE and payload["zone"] == "Europe/Moscow"
    assert set(payload) == {"text", "zone", "created", "clock", "next_week"}
    app.restart()
    app.message(PHRASE, 7)
    assert len(wire.bodies) == 1
    budget = app.message("/budget", 8).text
    for part in ("Тест", "$15,00", "$14,97", "$0,03", "quick", "Срок", "06.10"):
        assert part in budget


def account(app: Scenario) -> AI:
    return AI(
        TaskSession(DB, app.vault, app.bot.id, OWNER), app.provider, lambda: app.now
    )


def test_one_remaining_reservation_between_workers(tmp_path: Path) -> None:
    started = Event()
    release = Event()
    calls = []

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        calls.append(body["model"])
        if body["model"] == "medium":
            started.set()
            release.wait(4)
        return completed({"ok": True}, 0, 3)

    app = Scenario(
        tmp_path,
        provider=Provider(
            (
                Model("small", "Fast", fixed=Decimal("14.90")),
                Model(
                    "medium",
                    "Standard",
                    fixed=Decimal(0),
                    output_rate=Decimal("0.01"),
                ),
                Model("large", "Advanced", fixed=Decimal("0.07")),
            ),
            transport=exchange,
        ),
    )
    ai = account(app)
    assert ai.ask(uuid4(), "time", {}, "JSON", lambda db: True).value
    barrier = Barrier(2)

    def compete(job: UUID) -> str:
        barrier.wait(4)
        return ai.ask(
            job, "structure", {}, "JSON", lambda db: True, max_output=8
        ).status

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = {uuid4(), uuid4()}
        requests = {pool.submit(compete, job): job for job in jobs}
        try:
            assert started.wait(2)
            done, pending = wait(requests, timeout=2, return_when=FIRST_COMPLETED)
            (loser,), (winner,) = done, pending
            assert loser.result() == "budget"
            job = requests[winner]
            assert ai.cost(job) == (Decimal(0), Decimal("0.08"))
            assert "Остаток $0,02" in app.message("/budget").text
            app.restart()
            assert (
                account(app)
                .ask(job, "structure", {}, "JSON", lambda db: True, max_output=8)
                .value
                is None
            )
            assert (
                ai.ask(
                    uuid4(), "structure", {}, "JSON", lambda db: True, max_output=8
                ).status
                == "budget"
            )
        finally:
            release.set()
        assert winner.result() == "ready"
    assert "Остаток $0,07" in app.message("/budget").text
    assert (
        ai.ask(
            requests[loser], "structure", {}, "JSON", lambda db: True, max_output=8
        ).status
        == "budget"
    )
    assert ai.ask(job, "structure", {}, "JSON", lambda db: True, max_output=8).value
    assert ai.ask(uuid4(), "develop", {}, "JSON", lambda db: True).value
    assert "Остаток $0,00" in app.message("/budget").text
    assert calls == ["small", "medium", "large"]


def test_controls_survive_restart_and_reject_stale_buttons(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    assert "отключ" in app.message("/ai").text
    app.message("/note Локально", 3)
    assert app.read()["body"] == "Локально"
    wire = Wire()
    app.provider = Provider(
        (
            Model("quick", "Fast", fixed=Decimal("0.02")),
            Model("other", "Standard", fixed=Decimal("0.03")),
        ),
        transport=wire,
    )
    app.restart()
    panel = app.message("/ai")
    app.click(panel, "Отключить AI", sender=OWNER + 1)
    app.click(panel, "Отключить AI", group=True)
    assert app.messages[-1] == panel
    app.click(panel, "Пауза фоновой обработки")
    app.restart()
    assert account(app).paused()
    app.click(panel, "Отключить AI")
    assert account(app).enabled()
    app.click(app.message("/ai"), "Модели")
    app.click(app.messages[-1], "Срок")
    app.click(app.messages[-1], "Standard · other")
    app.message(PHRASE, 5)
    assert [b["model"] for b in wire.bodies] == ["other"]
    app.click(app.message("/ai"), "Возобновить фон")
    assert not account(app).paused()
    app.click(app.messages[-1], "Отключить AI")
    app.restart()
    app.message(PHRASE, 6)
    assert len(wire.bodies) == 1 and not account(app).enabled()
    assert "Лимит $3,00" in app.message("/budget 3", 7).text
    assert "Лимит $2,00" in app.message("/budget 2", 8).text
    assert "Лимит $2,00" in app.message("/budget 3", 7).text


def test_late_retry_is_charged_but_local_choice_wins(tmp_path: Path) -> None:
    finished = Event()
    release = Event()
    windows = []

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        windows.append(timeout)
        if len(windows) == 1:
            app.now += timedelta(seconds=29.5)
            return 429, {"error": {"code": "rate_limit_exceeded"}}
        app.now += timedelta(seconds=0.5)
        release.wait(3)
        finished.set()
        return completed({"kind": "task", "when": "завтра вечером"})

    app = Scenario(
        tmp_path,
        provider=Provider(
            (Model("quick", "Fast", fixed=Decimal("0.04")),), transport=exchange
        ),
    )
    started = monotonic()
    question = app.message(PHRASE)
    try:
        assert len(windows) == 2 and 0 < windows[1] < 0.8
        assert monotonic() - started < 1.23 and not finished.is_set()
        assert "Предложение" not in question.text
        app.click(question, "Без срока")
    finally:
        release.set()
    assert finished.wait(2)
    for _ in range(50):
        if "Потрачено $0,04" in app.message("/budget").text:
            break
        sleep(0.01)
    assert "Резерв $0,00" in app.messages[-1].text
    assert "Освобождено $0,04" in app.messages[-1].text
    app.restart()
    assert "due" not in app.read()


def test_unknown_payment_key_and_malformed_reply_are_distinct(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    replies = iter(["timeout", "invalid", "key"])

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        match next(replies):
            case "timeout":
                raise TimeoutError(
                    f"{headers['Authorization']} {body['input']} /tmp/closed-marker/TitleMarker.md"
                )
            case "invalid":
                return completed(
                    {
                        "kind": "task",
                        "when": "завтра вечером",
                        "injected": "synthetic-response-marker",
                    }
                )
        return 401, {
            "error": {"code": "invalid_api_key", "message": "synthetic-secret-marker"}
        }

    app = Scenario(
        tmp_path,
        provider=Provider(
            (Model("quick", "Fast", fixed=Decimal("0.04")),),
            transport=exchange,
            key="synthetic-key-marker",
        ),
    )
    assert "сверк" in app.message(PHRASE, 1).text
    app.restart()
    app.message(PHRASE, 1)
    assert "Резерв $0,04" in app.message("/budget").text
    assert "Предложение" not in app.message(PHRASE, 2).text
    assert "ключ" in app.message(PHRASE, 3).text
    app.restart()
    assert "ключ" in app.message("/ai").text
    assert not account(app).enabled()
    app.message(PHRASE, 4)
    budget = app.message("/budget").text
    assert "Резерв $0,04" in budget and "Потрачено $0,04" in budget
    assert "На сверке $0,04" in budget
    app.click(app.message("/ai"), "Отключить AI")
    app.click(app.messages[-1], "Включить AI")
    assert account(app).enabled()
    app.click(app.message("/ai", 10), "Модели")
    app.click(app.messages[-1], "Сравнить на примерах")
    captured = capsys.readouterr()
    logs = caplog.text + captured.out + captured.err
    public = logs + "".join(message.text for message in app.messages)
    for marker in (
        "synthetic-secret-marker",
        "synthetic-response-marker",
        "synthetic-key-marker",
        "closed-marker",
        "TitleMarker.md",
    ):
        assert marker not in public
    assert PHRASE not in logs + budget + app.messages[-1].text


def test_month_close_forecast_and_reconciliation(tmp_path: Path) -> None:
    from datetime import datetime

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        if body["model"] == "medium":
            raise TimeoutError
        return completed({"ok": True})

    app = Scenario(
        tmp_path,
        provider=Provider(
            (
                Model("small", "Fast", fixed=Decimal("3.00")),
                Model("medium", "Standard", fixed=Decimal("1.00")),
            ),
            transport=exchange,
        ),
    )
    ai = account(app)
    app.now = datetime.fromisoformat("2026-10-01T04:00Z")
    ai.ask(uuid4(), "time", {}, "JSON", lambda db: True)
    assert "Недостаточно данных" in app.message("/budget").text
    app.now = datetime.fromisoformat("2026-10-31T20:55Z")
    job = uuid4()
    assert ai.ask(job, "structure", {}, "JSON", lambda db: True).status == "review"
    assert "Прогноз $3,10" in app.message("/budget").text
    app.message("/settings 10:00 Asia/Tokyo", 4)
    assert "Остаток $11,00" in app.message("/budget").text
    app.now = datetime.fromisoformat("2026-10-31T21:01Z")
    assert "Остаток $15,00" in app.message("/budget").text
    app.click(app.message("/ai"), "Очередь")
    assert "сверка" in app.messages[-1].text
    app.message(f"/ai сверка {job.hex} 0,25", 5)
    app.message(f"/ai сверка {job.hex} 0,50", 6)
    assert ai.cost(job) == (Decimal("0.25"), Decimal(0))
    assert "Потрачено $3,25" in app.message("/budget 2026-10").text
    assert "Остаток $15,00" in app.message("/budget").text


def test_upgrade_cap_requires_current_quote(tmp_path: Path) -> None:
    calls = []

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        calls.append(body["model"])
        return completed({"good": body["model"] == "deep"})

    app = Scenario(
        tmp_path,
        provider=Provider(
            (
                Model("small", "Fast", fixed=Decimal("0.01")),
                Model("medium", "Standard", fixed=Decimal("0.02")),
                Model(
                    "deep", "Advanced", fixed=Decimal(0), output_rate=Decimal("0.01")
                ),
            ),
            transport=exchange,
        ),
    )
    ai = account(app)
    assert (
        ai.ask(
            uuid4(), "time", {}, "JSON", lambda db: True, validate=lambda v: v["good"]
        ).status
        == "invalid"
    )
    assert calls == ["small", "medium"]

    def summary(job: UUID, cents: int) -> str:
        return ai.ask(
            job,
            "structure",
            {},
            "JSON",
            lambda db: True,
            max_output=cents,
            validate=lambda v: v["good"],
        ).status

    assert summary(uuid4(), 5) == "ready"
    job = uuid4()
    assert summary(job, 6) == "approval"
    assert calls == ["small", "medium", "medium", "deep", "medium"]
    app.click(app.message("/ai"), "Очередь")
    queue = app.messages[-1]
    app.message("/budget 0,10", 5)
    app.click(queue, "Доплатить до $0,06")
    assert "измен" in app.messages[-1].text
    assert summary(job, 6) != "ready"
    app.message("/budget 15", 6)
    app.message("/ai порог 0,06", 7)
    assert summary(uuid4(), 6) == "ready"
    job = uuid4()
    assert summary(job, 7) == "approval"
    app.click(app.message("/ai"), "Очередь")
    app.click(app.messages[-1], "Доплатить до $0,07")
    assert summary(job, 7) == "ready" and summary(job, 7) == "ready"
    assert calls[5:] == ["medium", "deep", "medium", "deep"]


def test_budget_boundaries_with_held_funds_and_no_duplicate_alerts(
    tmp_path: Path,
) -> None:
    calls = []
    reject = False

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        calls.append(body["model"])
        if reject:
            return 429, {"error": {"code": "rate_limit_exceeded"}}
        if body["model"] == "medium":
            raise TimeoutError
        return completed({"good": False})

    app = Scenario(
        tmp_path,
        provider=Provider(
            (
                Model("small", "Fast", fixed=Decimal(0)),
                Model(
                    "medium",
                    "Standard",
                    fixed=Decimal(0),
                    output_rate=Decimal("0.01"),
                ),
                Model("deep", "Advanced", fixed=Decimal("0.01")),
            ),
            transport=exchange,
        ),
    )
    ai = account(app)

    def reserve(cents: int) -> None:
        assert (
            ai.ask(
                uuid4(), "structure", {}, "JSON", lambda db: True, max_output=cents
            ).status
            == "review"
        )

    reserve(1199)
    assert "80%" not in app.message("/budget").text
    reserve(1)
    assert "80%" in app.message("/budget").text
    app.restart()
    assert "80%" not in app.message("/budget").text
    assert (
        ai.ask(
            uuid4(), "time", {}, "JSON", lambda db: True, validate=lambda v: v["good"]
        ).status
        == "invalid"
    )
    assert calls == ["medium", "medium", "small"]
    reserve(1)
    assert "Остаток $2,99" in app.message("/budget").text
    reserve(148)
    assert not ai.paused()
    assert ai.ask(
        uuid4(), "develop", {}, "JSON", lambda db: True, background=True
    ).value
    assert ai.paused()
    assert "90%" in app.message("/budget").text
    assert (
        ai.ask(uuid4(), "develop", {}, "JSON", lambda db: True, background=True).status
        == "paused"
    )
    reject = True
    before = len(calls)
    assert not ai.ask(uuid4(), "develop", {}, "JSON", lambda db: True).value
    assert len(calls) == before + 1
    reject = False
    reserve(1)
    app.restart()
    budget = app.message("/budget").text
    assert "Остаток $1,49" in budget and "90%" not in budget
    assert ai.paused()
    reserve(148)
    assert "Остаток $0,01" in app.message("/budget").text
    assert ai.ask(uuid4(), "develop", {}, "JSON", lambda db: True).value
    assert "100%" in app.message("/budget").text
    assert ai.ask(uuid4(), "develop", {}, "JSON", lambda db: True).status == "budget"
    app.restart()
    budget = app.message("/budget").text
    assert "Остаток $0,00" in budget and "100%" not in budget
    assert "Заметка сохранена" in app.message("/note Локальная запись", 3).text
    app.message("/task Завтра в 15:00 позвонить", 4)
    (alarm,) = app.tick("2026-10-06T12:00Z")
    assert "позвонить" in alarm.text
    assert not app.tick("2026-10-06T12:01Z")
    assert "Остаток $0,00" in app.message("/budget 14,99", 7).text
    assert ai.ask(uuid4(), "develop", {}, "JSON", lambda db: True).status == "budget"
    assert "Остаток $5,00" in app.message("/budget 20", 8).text
    assert not ai.paused()


def test_unknown_tariff_non_token_price_and_overage(tmp_path: Path) -> None:
    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        if body["model"] == "fixed":
            return completed({"ok": True}, 0, 0)
        return completed({"ok": True}, 100, 20)

    app = Scenario(
        tmp_path,
        provider=Provider(
            (
                Model("unknown", "Fast"),
                Model("fixed", "Standard", fixed=Decimal("0.15")),
                Model(
                    "over", "Advanced", fixed=Decimal(0), output_rate=Decimal("0.002")
                ),
            ),
            transport=exchange,
        ),
    )
    ai = account(app)
    assert ai.ask(uuid4(), "time", {}, "JSON", lambda db: True).status == "unavailable"
    assert ai.ask(uuid4(), "structure", {}, "JSON", lambda db: True).value
    assert ai.estimate("develop", {}, "JSON", 16) == Decimal("0.032")
    assert (
        ai.ask(uuid4(), "develop", {}, "JSON", lambda db: True, max_output=16).status
        == "review"
    )
    app.restart()
    assert ai.ask(uuid4(), "structure", {}, "JSON", lambda db: True).status == "review"
    budget = app.message("/budget").text
    assert "Потрачено $0,19" in budget and "сверк" in budget


def test_revocation_hides_cached_and_inflight_answers(tmp_path: Path) -> None:
    from tests.integration.test_task_privacy import reply

    calls = []

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        calls.append(body["input"][1]["content"])
        if len(calls) > 1:
            (tmp_path / ".private").touch()
        return completed({"kind": "task", "when": "завтра вечером"})

    app = Scenario(
        tmp_path,
        provider=Provider(
            (Model("small", "Fast", fixed=Decimal("0.04")),), transport=exchange
        ),
    )
    app.message("/save_private", 1)
    app.message(PHRASE, 2)
    reply(app, PHRASE, 3, 999)
    assert not calls
    ai = account(app)
    job = uuid4()
    assert ai.ask(job, "time", {}, "JSON", lambda db: True).value
    app.message("/private_on", 5)
    assert ai.ask(job, "time", {}, "JSON", lambda db: True).status == "denied"
    app.message("/private_off", 6)
    assert "Предложение" not in app.message(PHRASE, 7).text
    app.message(PHRASE, 8)
    assert len(calls) == 2
    assert "Потрачено $0,08" in app.message("/budget").text


def test_waiting_priority_pause_and_cancel(tmp_path: Path) -> None:
    wire = Wire()
    app = Scenario(
        tmp_path,
        provider=Provider(
            (Model("medium", "Standard", fixed=Decimal("0.03")),), transport=wire
        ),
    )
    ai = account(app)
    first, second, urgent = uuid4(), uuid4(), uuid4()
    assert ai.enqueue(first, "structure", lambda db: True, background=True)
    assert ai.enqueue(second, "structure", lambda db: True, background=True)
    assert ai.enqueue(urgent, "structure", lambda db: True)
    assert ai.next_job() == urgent
    assert (
        ai.ask(first, "structure", {}, "JSON", lambda db: True, background=True).status
        == "paused"
    )
    app.click(app.message("/ai"), "Пауза фоновой обработки")
    app.restart()
    ai = account(app)
    assert ai.next_job() == urgent
    assert ai.ask(
        urgent, "structure", {}, "JSON", lambda db: True, interactive=True
    ).value
    assert ai.next_job() is None
    app.click(app.message("/ai"), "Возобновить фон")
    assert ai.next_job() == first
    app.click(app.message("/ai"), "Очередь")
    app.click(app.messages[-1], f"Отменить · {first.hex[:8]}")
    assert ai.next_job() == second
    assert (
        ai.ask(first, "structure", {}, "JSON", lambda db: True, background=True).status
        == "cancelled"
    )
    assert len(wire.bodies) == 1


def test_real_transport_requires_activation_and_full_tariffs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from second_brain.ai_provider import configured_provider

    monkeypatch.delenv("SECOND_BRAIN_AI", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-key")
    monkeypatch.setenv(
        "SECOND_BRAIN_AI_MODELS", '[{"name":"fixture","level":"Fast","fixed":"0.02"}]'
    )
    assert configured_provider() is None
    monkeypatch.setenv("SECOND_BRAIN_AI", "enabled")
    assert configured_provider() is None
    monkeypatch.setenv(
        "SECOND_BRAIN_AI_MODELS",
        '[{"name":"fixture","level":"Fast","fixed":"0","input_rate":"0.000001","cached_rate":"0.0000005","output_rate":"0.000005","max_input":8000}]',
    )
    provider = configured_provider()
    assert provider is not None and not provider.test
    assert "synthetic-key" not in repr(provider)
    assert provider.models[0].price(100, 10, 40) == Decimal("0.00013")
    monkeypatch.delenv("OPENAI_API_KEY")
    assert configured_provider() is None


def test_bot_accepts_shutdown_instruction_before_fast_reply(tmp_path: Path) -> None:
    import asyncio
    from unittest.mock import patch

    from aiogram.methods import GetMe, GetUpdates, SendMessage
    from aiogram.types import User

    from second_brain.bot import run_bot
    from tests.test_capture import incoming

    started = Event()
    release = Event()

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        started.set()
        release.wait(2)
        return completed({"kind": "task", "when": "завтра вечером"})

    provider = Provider(
        (Model("quick", "Fast", fixed=Decimal("0.04")),), transport=exchange
    )
    app = Scenario(tmp_path, provider=provider)
    released_before_late = False

    async def simulate() -> None:
        done = asyncio.Event()

        async def telegram(bot: Any, method: object, **kwargs: object) -> object:
            nonlocal released_before_late
            if isinstance(method, GetMe):
                return User(id=bot.id, is_bot=True, first_name="Demo")
            if isinstance(method, GetUpdates):
                if not method.offset:
                    return [incoming(text=PHRASE, date=app.sent)]
                if method.offset == 2:
                    assert await asyncio.to_thread(started.wait, 1)
                    return [
                        incoming(
                            text="/private_on", message_id=3, date=app.sent
                        ).model_copy(update={"update_id": 2})
                    ]
                await asyncio.sleep(4)
                return []
            if isinstance(method, SendMessage):
                if "Приватный режим включён" in method.text:
                    released_before_late = not app.messages
                    release.set()
                if "Уточните" in method.text:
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
                    provider=provider,
                )
            )
            try:
                await asyncio.wait(
                    {task, asyncio.create_task(done.wait())},
                    timeout=4,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if task.done():
                    await task
                assert done.is_set()
            finally:
                release.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(simulate())
    assert released_before_late
    assert "Предложение" not in app.messages[-1].text


def test_old_time_choice_cannot_reopen_revoked_proposal(tmp_path: Path) -> None:
    wire = Wire()
    app = Scenario(
        tmp_path,
        provider=Provider(
            (Model("quick", "Fast", fixed=Decimal("0.03")),), transport=wire
        ),
    )
    question = app.message(PHRASE)
    assert "Предложение" in question.text
    (tmp_path / ".private").touch()
    app.restart()
    app.click(question, "Вт 06.10 · 20:00")
    assert not list(tmp_path.rglob("*.md"))
    assert "Предложение" not in app.messages[-1].text
    app.click(app.messages[-1], "Без срока")
    assert app.read().get("private") and "due" not in app.read()


def test_interrupted_send_reopens_for_reconciliation_only(tmp_path: Path) -> None:
    from datetime import timedelta

    class Stopped(BaseException):
        pass

    calls = []

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        calls.append(body["model"])
        raise Stopped

    app = Scenario(
        tmp_path,
        provider=Provider(
            (Model("quick", "Fast", fixed=Decimal("0.04")),), transport=exchange
        ),
    )
    job = uuid4()
    with pytest.raises(Stopped):
        account(app).ask(job, "time", {}, "JSON", lambda db: True)
    app.now += timedelta(minutes=3)
    app.restart()
    assert account(app).ask(job, "time", {}, "JSON", lambda db: True).status == "review"
    app.click(app.message("/ai"), "Очередь")
    assert job.hex in app.messages[-1].text
    app.message(f"/ai сверка {job.hex} 0", 5)
    assert "Резерв $0,00" in app.message("/budget").text
    assert calls == ["quick"]


def test_private_path_and_link_query_never_cross_wire(tmp_path: Path) -> None:
    wire = Wire()
    app = Scenario(
        tmp_path,
        provider=Provider(
            (Model("quick", "Fast", fixed=Decimal("0.03")),), transport=wire
        ),
    )
    result = account(app).ask(
        uuid4(),
        "time",
        {
            "text": "Посмотреть /home/private-marker/file.md и https://example.invalid/?access=secret-marker"
        },
        "JSON",
        lambda db: True,
        interactive=True,
    )
    assert result.status == "denied"
    assert not wire.bodies
    assert "Резерв $0,00" in app.message("/budget").text


def test_deferred_background_job_needs_explicit_retry(tmp_path: Path) -> None:
    calls = []

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        calls.append(body["model"])
        if len(calls) <= 2:
            return 429, {"error": {"code": "rate_limit_exceeded"}}
        return completed({"ok": True})

    app = Scenario(
        tmp_path,
        provider=Provider(
            (Model("medium", "Standard", fixed=Decimal("0.04")),), transport=exchange
        ),
    )
    ai = account(app)
    job = uuid4()
    for _ in range(2):
        assert (
            ai.ask(
                job, "structure", {}, "JSON", lambda db: True, background=True
            ).status
            == "temporary"
        )
    assert len(calls) == 2 and ai.cost(job) == (Decimal(0), Decimal(0))
    app.click(app.message("/ai"), "Очередь")
    queue = app.messages[-1]
    app.click(queue, f"Возобновить · {job.hex[:8]}")
    assert ai.next_job() == job
    assert ai.ask(job, "structure", {}, "JSON", lambda db: True, background=True).value
    app.click(queue, f"Возобновить · {job.hex[:8]}")
    assert ai.next_job() is None and len(calls) == 3


def test_old_button_rejects_reordered_model_catalog(tmp_path: Path) -> None:
    wire = Wire()
    models = (
        Model("small", "Fast", fixed=Decimal("0.02")),
        Model("deep", "Advanced", fixed=Decimal("0.06")),
    )
    app = Scenario(tmp_path, provider=Provider(models, transport=wire))
    app.click(app.message("/ai"), "Модели")
    app.click(app.messages[-1], "Срок")
    picker = app.messages[-1]
    app.provider = Provider(tuple(reversed(models)), transport=wire)
    app.restart()
    app.click(picker, "Fast · small")
    assert "измен" in app.messages[-1].text
    assert not wire.bodies
    app.message(PHRASE, 4)
    assert [body["model"] for body in wire.bodies] == ["small"]


def test_stale_or_blocked_job_yields_without_losing_priority(tmp_path: Path) -> None:
    from datetime import datetime

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        return completed({"good": False})

    models = (
        Model("unknown", "Fast"),
        Model("middle", "Standard", fixed=Decimal("0.02")),
        Model("expensive", "Advanced", fixed=Decimal("0.07")),
    )
    app = Scenario(tmp_path, provider=Provider(models, transport=exchange))
    ai = account(app)
    stale, denied, unknown, costly, small, bulk = (uuid4() for _ in range(6))
    assert (
        ai.ask(
            stale,
            "structure",
            {},
            "JSON",
            lambda db: True,
            validate=lambda v: v["good"],
        ).status
        == "approval"
    )
    app.click(app.message("/ai"), "Очередь")
    app.click(app.messages[-1], "Доплатить до $0,07")
    app.message("/budget 0,08", 3)
    assert ai.ask(stale, "structure", {}, "JSON", lambda db: True).status == "stale"
    assert ai.next_job() is None
    assert ai.enqueue(denied, "structure", lambda db: True)
    assert ai.ask(denied, "structure", {}, "JSON", lambda db: False).status == "denied"
    assert ai.enqueue(unknown, "time", lambda db: True)
    assert ai.enqueue(costly, "develop", lambda db: True)
    assert ai.enqueue(bulk, "structure", lambda db: True, bulk=True)
    assert ai.enqueue(small, "structure", lambda db: True, background=True)
    assert ai.next_job() == small
    app.message("/budget 0,10", 4)
    assert ai.next_job() == costly
    app.message("/budget 0,08", 5)
    assert ai.ask(
        small, "structure", {}, "JSON", lambda db: True, background=True
    ).value
    assert ai.next_job() == bulk
    app.now = datetime.fromisoformat("2026-11-02T03:01Z")
    assert ai.next_job() == costly
    app.restart()
    assert account(app).next_job() == costly


def test_withdrawn_access_stays_closed_after_reenable(tmp_path: Path) -> None:
    calls: list[str] = []

    def revoke() -> None:
        if len(calls) % 2:
            app.message("/private_on", 40 + 2 * len(calls))
            app.message("/private_off", 41 + 2 * len(calls))
        else:
            app.click(app.message("/ai"), "Отключить AI")
            app.click(app.messages[-1], "Включить AI")

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        calls.append(body["model"])
        if len(calls) <= 4:
            revoke()
        if 3 <= len(calls) <= 4:
            return 429, {"error": {"code": "rate_limit_exceeded"}}
        return completed({"kind": "task", "when": "завтра вечером"})

    app = Scenario(
        tmp_path,
        provider=Provider(
            (Model("quick", "Fast", fixed=Decimal("0.03")),), transport=exchange
        ),
    )
    for index in range(1, 5):
        question = app.message(PHRASE, index)
        assert "Предложение" not in question.text
        assert len(calls) == index
    for index in (5, 6):
        old = app.message(PHRASE, index)
        assert "Предложение" in old.text
        revoke()
        app.restart()
        app.click(old, "Вт 06.10 · 20:00")
        assert "недоступен" in app.messages[-1].text
        assert not list(tmp_path.rglob("*.md"))
    assert "Потрачено $0,12" in app.message("/budget").text


def test_local_references_are_rejected_individually_before_json(tmp_path: Path) -> None:
    wire = Wire()
    app = Scenario(
        tmp_path,
        provider=Provider(
            (Model("quick", "Fast", fixed=Decimal("0.03")),), transport=wire
        ),
    )
    for index, path in enumerate(
        (
            "/example.md",
            r"\\example\share\file.md",
            "./folder/demo.md",
            "doc=/home/name/demo.md",
            r"C:\temp\file.md",
            "../secret.md",
            "https://example.invalid/?access=marker",
        )
    ):
        app.message(f"{PHRASE} {path}", index + 10)
        assert not wire.bodies
        assert (
            account(app)
            .ask(
                uuid4(),
                "time",
                {"pieces": [{"text": "\n" + path}]},
                "JSON",
                lambda db: True,
                interactive=True,
            )
            .status
            == "denied"
        )
    assert "Остаток $15,00" in app.message("/budget").text
    app.message(PHRASE, 30)
    assert len(wire.bodies) == 1


def test_confirmation_displays_exact_subcent_upper_bound(tmp_path: Path) -> None:
    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        return completed({"good": False}, 0, 0)

    app = Scenario(
        tmp_path,
        provider=Provider(
            (
                Model("middle", "Standard", fixed=Decimal(0)),
                Model(
                    "deep",
                    "Advanced",
                    fixed=Decimal(0),
                    output_rate=Decimal("0.0000001"),
                ),
            ),
            transport=exchange,
        ),
    )
    ai = account(app)
    for index, (limit, amount) in enumerate(((500001, "0,0500001"), (1, "0,0000001"))):
        if index:
            app.message("/ai порог 0", 5)
        assert (
            ai.ask(
                uuid4(),
                "structure",
                {},
                "JSON",
                lambda db: True,
                validate=lambda v: v["good"],
                max_output=limit,
            ).status
            == "approval"
        )
        app.click(app.message("/ai"), "Очередь")
        app.click(app.messages[-1], f"Доплатить до ${amount}")
        assert "разрешена" in app.messages[-1].text
