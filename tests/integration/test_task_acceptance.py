from datetime import datetime
from pathlib import Path
from shutil import copyfile

import psycopg
import pytest
from ruamel.yaml import YAML

from tests.disk import fail_directory_sync
from tests.integration.scenario import DB, Scenario, visible
from tests.integration.test_task_conflicts import dispute
from tests.integration.test_task_natural_dates import december
from tests.integration.test_task_obsidian import proof
from tests.integration.test_task_privacy import Recognizer
from tests.test_capture import FORMAT_HINT, incoming

pytestmark = pytest.mark.usefixtures("database")


def fields(path: Path) -> dict[str, object]:
    return dict(YAML(typ="safe").load(path.read_text()[4:].split("\n---")[0]))


def rebuild_index(app: Scenario) -> None:
    # Simulate the loss of rebuildable state only. Preserve the delivery journal.
    with psycopg.connect(DB) as db:
        db.execute(
            "TRUNCATE task_heads, task_observations, task_versions, task_calendars"
        )
        db.execute("DELETE FROM task_signals WHERE state='pending'")
    app.restart()


def test_rebuild_moved_event_with_independent_and_relative_reminders(
    tmp_path: Path,
) -> None:
    vault, desktop = tmp_path / "server", tmp_path / "desktop"
    vault.mkdir()
    desktop.mkdir()
    app = december(vault)
    card = app.message("20-го с 14 до 16 встреча, напомни за час и в 11:00")
    assert "14:00–16:00" in card.text and "13:00" in card.text
    (server,) = vault.rglob("*.md")
    copy = copyfile(server, desktop / server.name)
    assert "Общая версия подтверждена" in app.message(proof(copy), 3).text
    copy.write_text(
        copy.read_text()
        .replace("T14:00", "T17:00")
        .replace("T16:00", "T18:30")
        .replace("status: active", "project: Выставка  # preserve\nstatus: active")
    )
    edited = copy.read_bytes()
    copyfile(copy, server)
    app.restart()
    assert not app.tick("2026-12-19T13:02Z")
    assert "Общая версия подтверждена" in app.message(proof(copy), 4).text
    app.message("/settings напоминания встреча отключить", 5)
    rebuild_index(app)
    assert not app.tick("2026-12-19T13:02:03Z")
    opened = app.open_task(app.message("/tasks", 6))
    assert "17:00–18:30" in opened.text and "1 ч 30 мин" in opened.text
    assert "20.12.2026 16:00" in opened.text and "20.12.2026 11:00" in opened.text
    assert not app.tick("2026-12-20T07:59:59Z")
    assert len(app.tick("2026-12-20T08:00Z", workers=2)) == 1
    rebuild_index(app)
    for hour in ("10:00", "11:00", "12:59:59"):
        assert not app.tick(f"2026-12-20T{hour}Z")
    assert len(app.tick("2026-12-20T13:00Z", workers=2)) == 1
    assert not app.tick("2026-12-20T14:00Z")
    assert server.read_bytes() == copy.read_bytes() == edited


def test_rebuild_keeps_paused_series_and_stage_two_task(tmp_path: Path) -> None:
    vault, desktop = tmp_path / "server", tmp_path / "desktop"
    vault.mkdir()
    desktop.mkdir()
    app = december(vault)
    card = app.message("/task Читать каждые 8 часов в течение недели с 17:00")
    app.click(card, "Накопить все")
    app.click(app.messages[-1], "Этот экземпляр")
    app.click(app.messages[-1], "Пропустить экземпляр")
    app.click(app.open_task(app.message("/week", 3)), "Пауза")
    app.click(app.messages[-1], "До 21.12.2026")
    (server,) = (vault / "Inbox").glob("*.md")
    series = fields(server)
    assert series["interval_hours"] == 8 and series["until"] == "2026-12-26T17:00"
    assert series["pauses"] == ["2026-12-20 2026-12-21"]
    assert series["exceptions"] == [
        "2026-12-19T17:00 skipped 2026-12-19T13:00:00+00:00"
    ]
    copy = copyfile(server, desktop / server.name)
    assert "Общая версия подтверждена" in app.message(proof(copy), 4).text
    legacy = desktop / "Встреча.md"
    legacy.write_text("""---
id: 54fd3576-9fcc-443c-8233-be0aa57fbf12
created: "2026-12-18T12:00:00+00:00"
source: telegram
type: task
status: active
project: Музей
due: "2026-12-20T20:00"
timezone: Europe/Moscow
reminders: [due, "2026-12-20T08:00:00+00:00"]
---
Встреча 20 декабря вечером, напомни в 11:00""")
    imported = copyfile(legacy, vault / legacy.name)
    app.restart()
    assert not app.tick("2026-12-19T13:01Z")
    assert "Общая версия подтверждена" in app.message(proof(legacy), 5).text
    app.message("/settings вечером 21:00", 6)
    app.message("/settings напоминания встреча за 30 минут", 7)
    rebuild_index(app)
    assert not app.tick("2026-12-19T13:02Z")
    assert "20.12.2026 20:00" in visible(app.message("/week", 8))
    for hour in ("14:00", "17:00", "22:00"):
        assert not app.tick(f"2026-12-19T{hour}Z")
    assert not app.tick("2026-12-20T06:00Z")
    (fixed,) = app.tick("2026-12-20T08:00Z")
    assert "Встреча" in fixed.text
    for hour in ("14:00", "16:00", "16:30"):
        assert not app.tick(f"2026-12-20T{hour}Z")
    (due,) = app.tick("2026-12-20T17:00Z")
    assert "Встреча" in due.text
    assert not app.tick("2026-12-20T18:00Z")
    (resumed,) = app.tick("2026-12-20T22:00Z")
    assert "Читать" in resumed.text and "Сейчас · 01:00" in resumed.text
    assert imported.read_bytes() == legacy.read_bytes()
    assert server.read_bytes() == copy.read_bytes()


def test_completion_after_conflict_and_recovery_with_missed_reminders(
    tmp_path: Path,
) -> None:
    app, server, desktop, _ = dispute(tmp_path)
    (prompt,) = app.tick("2026-10-06T01:00Z")
    assert all(
        value in prompt.text for value in ("Telegram", "16:00", "Obsidian", "14:00")
    )
    assert not app.tick("2026-10-06T10:59:59Z")
    (warning,) = app.tick("2026-10-06T11:00Z", workers=2)
    assert "Конфликт" in warning.text and "14:00" in warning.text
    app.click(warning, "Оставить Telegram")
    assert "T16:00" in server.read_text() and "Описание" in server.read_text()
    chosen = app.open_task(app.message("/tasks", 8))
    with fail_directory_sync(server.parent, OSError()):
        app.click(chosen, "Выполнено")
    assert "Не удалось" in app.messages[-1].text
    assert fields(server)["status"] == "completed"
    app.restart()
    app.click(chosen, "Выполнено")
    app.click(prompt, "Оставить Obsidian")
    assert fields(server)["status"] == "completed" and "T16:00" in server.read_text()
    copyfile(server, desktop)
    assert "Общая версия подтверждена" in app.message(proof(desktop), 9).text
    app.sent = app.now
    app.message("Через полчаса позвонить в музей", 10)
    reminder = "6-го в 17 встреча в парке, напомни за час и за 15 минут"
    app.message(reminder, 11)
    app.message(reminder, 11)
    app.message("В 5 купить билеты", 12)
    (delivered,) = app.tick("2026-10-06T11:30Z")
    assert "музей" in delivered.text
    app.now = datetime.fromisoformat("2026-10-06T15:00Z")
    app.restart()
    (missed,) = app.tick("2026-10-06T15:00:03Z", workers=2)
    assert "Пропущенные" in missed.text
    assert missed.text.count("парке") == missed.text.count("билеты") == 1
    assert all(word not in missed.text for word in ("сервер", "музей", "Конфликт"))
    app.restart()
    assert not app.tick("2026-10-06T15:05Z")
    assert server.read_bytes() == desktop.read_bytes()


@pytest.mark.parametrize(
    ("phrase", "eve", "late"),
    [
        ("до конца месяца", "2026-12-30", "2027-01-01"),
        ("в течение трёх дней", "2026-12-21", "2026-12-23"),
    ],
    ids=["month", "three-days"],
)
def test_deadline_countdown_across_boundary(
    tmp_path: Path, phrase: str, eve: str, late: str
) -> None:
    app = december(tmp_path)
    app.message(f"Сдать отчёт {phrase}")
    digest = tmp_path / "Сводки" / "Задачи.md"
    for day, expected in ((eve, "остался 1 день"), (late, "просрочено на 1 день")):
        (daily,) = app.tick(day + "T07:00Z")
        for text in (daily.text, digest.read_text()):
            assert "Крайний срок" in text and expected in text
            assert "00:00" not in text


def test_voice_is_rejected_before_download_or_recognition(tmp_path: Path) -> None:
    fast = Recognizer()
    app = Scenario(tmp_path, fast=fast)
    app.feed(
        incoming(
            text=None, voice={"file_id": "1", "file_unique_id": "2", "duration": 12}
        )
    )
    (reply,) = app.messages
    assert FORMAT_HINT in reply.text
    assert not fast.calls and not list(tmp_path.iterdir())
