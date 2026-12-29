"""Stage 6 AC-26 across the Telegram dispatcher, scheduler and two Vaults."""

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from shutil import copytree
from unittest.mock import patch

import pytest
from aiogram import Bot

from second_brain.voice import Speech
from tests.integration.article_site import download, response
from tests.integration.scenario import Scenario
from tests.integration.test_task_chat import Slow
from tests.integration.test_task_search_semantic import Topics
from tests.integration.test_task_voice import AUDIO, speak

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def test_workshop_decision_reminder_and_forgetting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("second_brain.embeddings.configured", lambda _: Topics())
    vault = tmp_path / "server"
    folder = vault / "Sources"
    folder.mkdir(parents=True)
    wire = Slow()
    question = "На какой базе мы остановились для мастерской и почему?"
    app = Scenario(
        vault,
        provider=wire.provider(),
        speech=Speech(tmp_path / "speech", lambda _: question),
    )
    app.sent = app.now
    app.message("/ai чат вкл", 1)
    app.message("/note Для мастерской я выбрал PostgreSQL ради транзакций.", 2)
    (note,) = vault.rglob("*.md")
    note.rename(folder / note.name)
    app.message("/note Для мастерской я выбрал MongoDB.", 3)
    url = "http://example.test/workshop"
    app.message(url, 4)
    download(
        app,
        lambda _: response(
            "<article><h1>Хранилище</h1><p>Для мастерской автор советует Oracle.</p></article>"
        ),
    )
    app.restart()
    originals = {p: p.read_bytes() for p in vault.rglob("*.md")}
    assert len(originals) == 3 and any(b"Oracle" in data for data in originals.values())

    with patch.object(Bot, "download", return_value=BytesIO(AUDIO)):
        speak(app, 5)
    conflict = app.messages[-1].text
    assert all(word in conflict for word in ("противоречие", "PostgreSQL", "MongoDB"))
    assert "Oracle" not in conflict and not list(vault.rglob("*.ogg"))
    choice = "Подтверждаю SQLite для мастерской."
    assert "Принято" in app.message(choice, 6).text
    assert "SQLite" in app.message(question, 7).text
    app.message("/new", 8)
    app.restart()
    result = app.message("/search SQLite", 9)
    assert "Совпадений нет" in result.text
    app.click(result, "Диалоги")
    assert choice in app.messages[-1].text
    app.click(app.messages[-1], "Реплика 1")
    assert choice in app.messages[-1].text
    app.click(app.messages[-1], "Продолжить тему")
    assert choice in app.messages[-1].text
    draft = app.message("Сохрани решения", 10)
    assert choice in draft.text and "MongoDB" not in draft.text
    assert set(vault.rglob("*.md")) == originals.keys() and not wire.bodies
    app.click(draft, "Подтвердить")
    (decisions,) = set(vault.rglob("*.md")) - originals.keys()
    assert all(
        word in decisions.read_text()
        for word in (choice, "source: chat", "chat_turn_ids")
    )
    receipt = app.message("Напомни завтра в 11 проверить Redis", 11)
    assert "11:00" in receipt.text
    app.click(receipt, "К обсуждению")
    assert "SQLite" in app.messages[-1].text
    (task,) = set(vault.rglob("*.md")) - originals.keys() - {decisions}
    assert (
        "chat_turn_ids" in task.read_text() and "2026-10-07T11:00" in task.read_text()
    )

    app.tick("2026-10-07T10:50+03:00")
    app.sent = app.now
    move = app.message("Перенеси всё невыполненное на завтра", 12)
    assert "Redis" in move.text and "11:00" in move.text
    desktop = copytree(vault, tmp_path / "desktop")
    local = desktop / task.relative_to(vault)
    edited = local.read_text().replace("T11:00", "T11:15") + "\nСверить журнал."
    local.write_text(edited)
    copytree(desktop, vault, dirs_exist_ok=True)
    app.click(move, "Подтвердить")
    revised = app.messages[-1].text
    assert "изменились" in revised and "11:15" in revised
    assert task.read_text() == edited
    app.restart()
    assert not app.tick("2026-10-07T11:00+03:00")
    app.tick("2026-10-07T11:14:55+03:00")
    app.sent = app.now
    advice = "Посоветуй базу для мастерской"
    wire.reply = {"answer": "Сравните затраты на миграцию."}
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(app.message, advice, 13)
        try:
            assert wire.started.wait(5)
            progress = app.messages[-1]
            assert "Думаю" in progress.text
            assert "Резерв $0,10 · Остаток $14,90" in app.message("/budget", 14).text
            due = app.tick("2026-10-07T11:15+03:00", workers=2)
            (alarm,) = [a for a in due if "Сейчас · 11:15" in a.text]
            assert "Redis" in alarm.text and "Сверить журнал" in alarm.text
            assert not app.tick("2026-10-07T11:15:01+03:00")
        finally:
            wire.release.set()
        answer = job.result()
    assert app.ids[id(progress)] == app.ids[id(answer)]
    assert "миграцию" in answer.text
    assert [e.url for e in answer.entities or [] if e.url] == [url]
    assert len(wire.bodies) == 1
    assert all(w in str(wire.payload()) for w in ("PostgreSQL", "MongoDB", "Oracle"))

    (folder / ".private").touch()
    wire.reply = {"answer": "Сделайте пробную копию."}
    public = app.message(advice, 15)
    assert "пробную копию" in public.text and "🔒" in public.text
    assert "PostgreSQL" in public.text and "SQLite" not in public.text
    assert len(wire.bodies) == 2
    assert "MongoDB" in str(wire.payload()) and "Oracle" in str(wire.payload())
    outbound = str(wire.payload()) + str(wire.bodies[-1])
    assert all(
        word not in outbound + caplog.text
        for word in ("PostgreSQL", "транзакций", "SQLite", "миграцию", "Сверить журнал")
    )
    # This answer is still accessible after the folder closes. Forgetting alone excludes it.
    app.click(app.message("/search пробную копию", 16), "Диалоги")
    assert "Сделайте пробную копию." in app.messages[-1].text
    assert "Не используется" in app.message("Забудь этот разговор", 17).text
    app.restart()
    assert "Не используется" in app.message("/chats", 18).text
    app.click(app.message("/search пробную копию", 19), "Диалоги")
    assert "Совпадений нет" in app.messages[-1].text
    manual = app.message("/search SQLite", 20)
    assert choice in manual.text
    app.click(manual, "Фильтры")
    app.click(app.messages[-1], "Диалоги")
    assert "Совпадений нет" in app.messages[-1].text
    assert "SQLite" not in app.messages[-1].text
    current = app.message(question, 21)
    assert "MongoDB" in current.text and "SQLite" not in current.text
    assert "Redis" in app.message("/tasks", 22).text
    assert task.read_text() == edited
    assert all(p.read_bytes() == data for p, data in originals.items())
    digest = vault / "Сводки" / "Задачи.md"
    assert "Redis" in digest.read_text()
    assert set(vault.rglob("*.md")) == originals.keys() | {task, decisions, digest}
    assert all(
        p.read_bytes() == (desktop / p.relative_to(vault)).read_bytes()
        for p in (task, decisions)
    )
    report = app.message("/budget", 23).text
    assert len(wire.bodies) == 2
    assert "Потрачено $0,20" in report and "Резерв $0,00 · Остаток $14,80" in report
    assert "На сверке $0,00" in report
    assert any("Диалог" in line and "$0,20" in line for line in report.splitlines())
