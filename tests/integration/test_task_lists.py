from datetime import datetime
from pathlib import Path

import pytest

from tests.integration.scenario import Scenario
from tests.test_capture import OWNER, incoming

pytestmark = pytest.mark.usefixtures("database")


def test_local_lists_and_open_card(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    assert "нет задач" in app.message("/today").text.lower()
    app.now = app.sent
    for number, body in enumerate(
        [
            "Сегодня Долг",
            "Завтра в 00:01 Звонок",
            "Завтра Письмо",
            "12.10.2026 Обед",
            "13.10.2026 Рейс",
            "Чтение",
            "Закрыта",
            "Отменена",
        ],
        10,
    ):
        app.message("/task " + body, number)
    for path in (tmp_path / "Inbox").glob("*.md"):
        text = path.read_text()
        if text.endswith(("Закрыта", "Отменена")):
            state = "completed" if text.endswith("Закрыта") else "cancelled"
            path.write_text(text.replace("status: active", f"status: {state}"))
    app.now = datetime.fromisoformat("2026-10-06T00:01+03:00")
    assert "Звонок" not in app.message("/overdue").text
    app.now = app.now.replace(second=1)
    today = app.message("/today").text
    assert "Звонок" in today and "Письмо" in today and "Долг" not in today
    command = next(line.split()[-1] for line in today.splitlines() if "Звонок" in line)
    card = app.message(command).text
    assert "активна" in card and "Звонок" in card
    week = app.message("/week").text
    assert "Обед" in week and "Рейс" not in week and "Долг" not in week
    overdue = app.message("/overdue").text
    assert "Долг" in overdue and "Звонок" in overdue and "Письмо" not in overdue
    assert "Чтение" in app.message("/undated").text and "Чтение" not in overdue
    active = app.message("/tasks").text
    assert all(active.count(word) == 1 for word in ("Рейс", "Долг", "Звонок", "Чтение"))
    assert "Закрыта" not in active and "Отменена" not in active


def test_settings_follow_owner_across_restart_and_keep_original_deadlines(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    app.message("/task Завтра в 15:00 Звонок", 11)
    app.message("/task Завтра Письмо", 12)
    app.feed(
        incoming(
            text="/settings 11:00 UTC",
            **{"from": {"id": OWNER + 1, "is_bot": False, "first_name": "Test"}},
        )
    )
    app.feed(incoming(text="/settings 11:00 UTC", chat={"id": OWNER, "type": "group"}))
    assert len(app.messages) == 2
    assert "10:00 Europe/Moscow" in app.message("/settings").text
    app.message("/settings 09:30 Asia/Tokyo", 20)
    app.restart()
    assert "09:30 Asia/Tokyo" in app.message("/settings").text
    app.message("/settings 23:90 ../bad", 21)
    assert "09:30 Asia/Tokyo" in app.message("/settings").text
    app.message("/task Завтра Чтение", 22)
    today = app.message("/today").text
    assert (
        "21:00" in today
        and "Звонок" in today
        and "Письмо" in today
        and "Чтение" not in today
    )
    assert "07.10.2026 · Завтра Чтение" in app.message("/week").text
    (card,) = app.tick("2026-10-06T12:00Z")
    assert "Звонок" in card.text


def test_daily_digest_claims_local_day_once_and_follows_settings(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    app.now = app.sent
    app.message("/task Завтра Письмо", 3)
    app.message("/task Сегодня Долг", 4)
    app.message("/task Завтра в 08:00 Звонок", 5)
    app.tick("2026-10-06T05:00Z")
    assert not app.tick("2026-10-06T06:59:59Z")
    (digest,) = app.tick("2026-10-06T07:00Z", workers=2)
    assert (
        digest.text.index("Просроченные")
        < digest.text.index("Долг")
        < digest.text.index("Письмо")
    )
    assert digest.text.count("Звонок") == 1
    app.message("/settings 10:30 Europe/Moscow", 6)
    app.restart()
    assert not app.tick("2026-10-06T07:30Z")
    app.message("/settings 09:00 Asia/Tokyo", 7)
    app.restart()
    assert not app.tick("2026-10-06T23:59:59Z")
    (next_day,) = app.tick("2026-10-07T00:00Z")
    assert "07.10.2026" in next_day.text and "Письмо" in next_day.text
    assert not app.tick("2026-10-07T07:30Z")


def test_friday_digest_warnings_are_merged(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    answer = app.message("/task К пятнице подготовить отчёт", 3)
    assert "09.10.2026" in answer.text and "накануне" in answer.text
    (empty,) = app.tick("2026-10-07T07:00Z")
    assert "Нет задач" in empty.text
    (prior,) = app.tick("2026-10-08T07:00Z")
    assert "Срок завтра" in prior.text and prior.text.count("отчёт") == 1
    app.sent = app.now = datetime.fromisoformat("2026-10-08T12:00Z")
    app.message("/task К пятнице подготовить доклад", 4)
    assert not app.tick("2026-10-08T12:01Z")
    (due,) = app.tick("2026-10-09T07:00Z")
    assert "Срок сегодня" in due.text
    assert due.text.count("отчёт") == due.text.count("доклад") == 1


def test_obsidian_digest_refresh_preserves_manual_edits(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/task Завтра Обед", 3)
    app.message("/task Чтение", 4)
    app.tick("2026-10-06T07:00Z")
    path = tmp_path / "Сводки" / "Задачи.md"
    original = path.read_text()
    assert "type: digest" in original
    for heading, name in [
        ("Сегодня", "Обед"),
        ("Семь дней", "Обед"),
        ("Просроченные", "Нет задач"),
        ("Без срока", "Чтение"),
        ("Все активные", "Чтение"),
    ]:
        section = original.split(f"## {heading}\n", 1)[1].split("\n##", 1)[0]
        assert section.count(name) == 1
    assert "](../Inbox/" in original
    app.message("/task Поход", 5)
    app.message("/tasks")
    assert "Поход" in path.read_text()
    manual = (
        path.read_text().replace("type: digest", "type: task\nstatus: active")
        + "\nМоя правка"
    )
    path.write_text(manual)
    app.restart()
    reply = app.message("/tasks")
    assert "правк" in reply.text and "Моя правка" not in reply.text
    (next_day,) = app.tick("2026-10-07T07:00Z")
    assert "Обед" in next_day.text and "Моя правка" not in next_day.text
    assert path.read_text() == manual


def test_foreign_digest_is_never_replaced(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    path = tmp_path / "Сводки" / "Задачи.md"
    path.parent.mkdir()
    path.write_text("---\ntype: digest\n---\nЧужой документ")
    reply = app.message("/tasks")
    assert "правк" in reply.text and "Чужой документ" not in reply.text
    assert path.read_text().endswith("Чужой документ")


def test_daily_rechecks_after_markdown_publication(tmp_path: Path) -> None:
    import os
    from unittest.mock import patch

    app = Scenario(tmp_path)
    app.message("/task Завтра Отчёт")
    (path,) = tmp_path.rglob("*.md")
    fsync = os.fsync

    def close(fd: int) -> None:
        fsync(fd)
        path.write_text(path.read_text().replace("status: active", "status: completed"))

    with patch("os.fsync", close):
        (digest,) = app.tick("2026-10-06T07:00Z")
    assert "Отчёт" not in digest.text and "Нет задач" in digest.text
