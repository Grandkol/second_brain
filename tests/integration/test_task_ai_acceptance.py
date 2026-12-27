import asyncio
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from second_brain.ai import Model, Provider
from tests.integration.article_site import process
from tests.integration.scenario import Scenario
from tests.integration.test_task_ai import PHRASE, Wire
from tests.integration.test_task_albums import part, photo
from tests.integration.test_task_privacy import reply
from tests.test_capture import incoming

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def test_album_reply_rechecks_ancestors_of_all_parts(tmp_path: Path) -> None:
    wire = Wire()
    app = Scenario(
        tmp_path,
        provider=Provider((Model("quick", "Fast", Decimal("0.03")),), wire),
    )
    app.message("/note Начало обсуждения", 1)
    (source,) = tmp_path.rglob("*.md")
    source.write_text(
        source.read_text().replace(
            "source: telegram", "source: telegram\nprivate: false"
        )
    )
    app.feed(part(2, "album", "Первый"))
    app.feed(
        part(3, "album", "Второй", reply_to_message=incoming(message_id=1).message)
    )
    app.feed(
        part(7, "album", "Третий", reply_to_message=incoming(message_id=1).message)
    )
    app.now += timedelta(seconds=5)
    with patch.object(app.bot, "download", side_effect=photo):
        assert asyncio.run(process(app))
    reply(app, PHRASE, 4, 2)
    assert len(wire.bodies) == 1

    closed = tmp_path / "Закрыто"
    (closed / "Раздел").mkdir(parents=True)
    (closed / ".private").touch()
    source.rename(closed / "Раздел" / source.name)
    app.restart()
    reply(app, PHRASE, 5, 2)
    assert len(wire.bodies) == 1
    assert "Остаток $14,97" in app.message("/budget", 6).text


def test_connected_owner_commands_stay_local(tmp_path: Path) -> None:
    from tests.integration.test_task_article_plans import read
    from tests.test_capture import OWNER

    wire = Wire()
    app = Scenario(
        tmp_path, provider=Provider((Model("quick", "Fast", Decimal("0.03")),), wire)
    )
    app.feed(
        incoming(
            text=PHRASE,
            message_id=1,
            **{"from": {"id": OWNER + 1, "is_bot": False, "first_name": "Demo"}},
        )
    )
    assert not app.messages and not list(tmp_path.rglob("*.md"))
    text = "Завтра в 15:00 позвонить"
    app.message(f"/note {text}", 2)
    assert app.read()["body"] == text and "type" not in app.read()
    app.message(f"/task {text}", 3)
    app.message("Завтра в 16:00 позвонить", 4)
    files = [read(path) for path in tmp_path.rglob("*.md")]
    assert len(files) == 3
    assert {file["due"] for file in files if file.get("type") == "task"} == {
        "2026-10-06T15:00",
        "2026-10-06T16:00",
    }
    assert not wire.bodies
    assert "Резерв $0,00 · Остаток $15,00" in app.message("/budget", 5).text
    app.message(PHRASE, 6)
    assert len(wire.bodies) == 1


def test_site_grant_never_opens_ai_access(tmp_path: Path) -> None:
    from tests.integration.article_site import download, response
    from tests.integration.test_task_summaries import Analyst, analyze, article

    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    app.message("/save_private", 1)
    app.message("http://example.test/closed", 8)
    closed = response("<article><p>ClosedMarker. Скрытая публикация.</p></article>")
    assert not download(app, lambda _: closed)
    app.click(app.messages[-1], "Только текст")
    assert len(download(app, lambda _: closed)) == 1
    assert app.read()["private"] is True and "ClosedMarker" in str(app.read()["body"])
    app.restart()
    assert not analyze(app) and not model.inputs
    assert "Резерв $0,00 · Остаток $15,00" in app.message("/budget", 3).text
    article(app)
    assert analyze(app)
    assert len(model.inputs) == 1 and "ClosedMarker" not in model.inputs[0]


def test_revoked_parent_blocks_provider_retry(tmp_path: Path) -> None:
    from typing import Any

    calls: list[str] = []

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        calls.append(body["input"][1]["content"])
        if len(calls) == 1:
            source.rename(closed / source.name)
        return 429, {"error": {"code": "rate_limit_exceeded"}}

    app = Scenario(
        tmp_path,
        provider=Provider((Model("quick", "Fast", Decimal("0.04")),), exchange),
    )
    app.message("/note ParentMarker", 1)
    (source,) = tmp_path.rglob("*.md")
    closed = tmp_path / "Закрыто"
    closed.mkdir()
    (closed / ".private").touch()
    reply(app, PHRASE, 2, 1)
    app.restart()
    reply(app, PHRASE, 3, 1)
    reply(app, PHRASE, 4, 999)
    assert len(calls) == 1 and "ParentMarker" not in calls[0]
    assert "Резерв $0,00 · Остаток $15,00" in app.message("/budget", 5).text


@pytest.mark.parametrize("stage", ["before-send", "settlement"])
def test_interruption_with_open_reserve(tmp_path: Path, stage: str) -> None:
    from typing import Any
    from uuid import uuid4

    from second_brain.privacy import shareable
    from second_brain.task_versions import Connection
    from tests.integration.ai_stub import completed
    from tests.integration.test_task_ai import account
    from tests.test_capture import OWNER

    class Stopped(BaseException):
        pass

    calls = 0

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        nonlocal calls
        calls += 1
        return completed({"kind": "task"})

    app = Scenario(
        tmp_path,
        provider=Provider((Model("quick", "Fast", Decimal("0.04")),), exchange),
    )
    app.message("/private_off", 1)
    job = uuid4()
    ai = account(app)

    def allowed(db: Connection) -> bool:
        return shareable(db, tmp_path, app.bot.id, OWNER, None)

    def verify(db: Connection) -> bool:
        permitted = allowed(db)
        # Simulate a process exit at a rights check while the reservation
        # is durable, either before transport or while settling its reply.
        if ai.cost(job)[1] and (stage == "before-send" or calls):
            raise Stopped
        return permitted

    with pytest.raises(Stopped):
        ai.ask(job, "time", {}, "JSON", verify)
    app.now += timedelta(minutes=3)
    app.restart()
    assert account(app).ask(job, "time", {}, "JSON", allowed).status == "review"
    assert "Резерв $0,04" in app.message("/budget", 2).text
    app.click(app.message("/ai", 3), "Очередь")
    assert job.hex in app.messages[-1].text
    amount = "0,00" if stage == "before-send" else "0,04"
    app.message(f"/ai сверка {job.hex} {amount}", 4)
    app.restart()
    budget = app.message("/budget", 5).text
    assert "Резерв $0,00" in budget and f"Потрачено ${amount}" in budget
    assert calls == int(stage == "settlement")


def test_rejected_budget_warning_returns_once(tmp_path: Path) -> None:
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendMessage

    wire = Wire()
    app = Scenario(
        tmp_path, provider=Provider((Model("quick", "Fast", Decimal(12)),), wire)
    )
    app.message(PHRASE, 1)
    assert len(wire.bodies) == 1
    rejected = TelegramBadRequest(
        method=SendMessage(chat_id=1, text="demo"), message="Rejected"
    )
    with (
        patch.object(app, "exchange", side_effect=rejected),
        pytest.raises(TelegramBadRequest),
    ):
        app.message("/budget", 2)
    app.restart()
    app.click(app.message("/ai", 3), "Расходы")
    assert "80%" in app.messages[-1].text
    app.restart()
    assert "80%" not in app.message("/budget", 4).text
    assert len(wire.bodies) == 1
