from datetime import datetime, timedelta
from pathlib import Path
from shutil import copyfile

import pytest

from tests.disk import fail_directory_sync
from tests.integration.scenario import Scenario, visible
from tests.test_capture import incoming

pytestmark = pytest.mark.usefixtures("database")


def test_only_requested_advance_reminders(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    card = app.message("2026-10-06 в 15:00 встреча, напомни за два часа и за 15 минут")
    assert "06.10.2026 13:00" in card.text and "06.10.2026 14:45" in card.text
    assert "встреча" in visible(app.message("/today", 3))
    app.restart()
    assert not app.tick("2026-10-06T09:59:59Z")
    assert len(app.tick("2026-10-06T10:00Z", workers=2)) == 1
    assert not app.tick("2026-10-06T11:44:59Z")
    assert len(app.tick("2026-10-06T11:45Z")) == 1
    assert not app.tick("2026-10-06T12:00Z")


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("встреча", ("06T12", "07T11", "07T12")),
        ("запись к врачу", ("06T12", "07T11", "07T12")),
        ("поездка", ("06T12", "07T09")),
        ("перелёт", ("06T12", "07T09")),
        ("звонок", ("07T12",)),
        ("покупка", ("07T12",)),
    ],
    ids=["meeting", "doctor", "trip", "flight", "call", "shopping"],
)
def test_category_schedule(
    tmp_path: Path, title: str, expected: tuple[str, ...]
) -> None:
    app = Scenario(tmp_path)
    card = app.message(f"/task 2026-10-07 в 15:00 {title}")
    assert card.text.count("Напоминание") == len(expected)
    app.restart()
    for hour in ("06T12", "07T09", "07T11", "07T12"):
        moment = datetime.fromisoformat(f"2026-10-{hour}:00Z")
        assert not app.tick((moment - timedelta(seconds=1)).isoformat())
        assert len(app.tick(moment.isoformat())) == int(hour in expected)
        assert not app.tick((moment + timedelta(seconds=1)).isoformat())


@pytest.mark.parametrize(
    "title", ["Оплата счёта", "День рождения"], ids=["bill", "birthday"]
)
def test_calendar_alerts_without_task_hour(tmp_path: Path, title: str) -> None:
    app = Scenario(tmp_path)
    card = app.message(f"/task 2026-10-07 {title}")
    assert app.read()["due"] == "2026-10-07"
    assert "00:00" not in card.text and "накануне" in card.text
    birthday = title == "День рождения"
    assert ("07.10.2026 09:00" in card.text) == birthday
    app.restart()
    assert not app.tick("2026-10-06T06:59:59Z")
    (prior,) = app.tick("2026-10-06T07:00Z")
    assert "Срок завтра" in prior.text and title in prior.text
    assert not app.tick("2026-10-07T05:59:59Z")
    assert len(app.tick("2026-10-07T06:00Z")) == int(birthday)
    (today,) = app.tick("2026-10-07T07:00Z")
    assert title in today.text
    assert ("Срок сегодня" in today.text) != birthday


@pytest.mark.parametrize(
    "title",
    [
        "встреча",
        "врач",
        "поездка",
        "перелёт",
        "оплата",
        "день рождения",
        "звонок",
        "покупка",
    ],
    ids=["meeting", "doctor", "trip", "flight", "bill", "birthday", "call", "shopping"],
)
def test_category_changes_only_affect_new_defaults(tmp_path: Path, title: str) -> None:
    app = Scenario(tmp_path)
    subject = "оплата счёта" if title == "оплата" else title
    command = f"/settings напоминания {title}"
    assert "напоминания" in app.message("/settings", 2).text.lower()
    assert "30 мин" in app.message(command + " за 30 минут", 3).text
    app.restart()
    changed = app.message(f"/task 2026-10-07 в 15:00 {subject}", 4)
    assert "14:30" in changed.text and changed.text.count("Напоминание") == 1
    app.message(command + " отключить", 5)
    app.restart()
    disabled = app.message(f"/task 2026-10-07 в 15:00 {subject}", 6)
    assert "Без отдельного" in disabled.text
    explicit = app.message(f"/task 2026-10-07 в 15:00 {subject}, напомни за 5 минут", 7)
    assert "14:55" in explicit.text
    assert not app.tick("2026-10-06T12:00Z")
    assert not app.tick("2026-10-07T11:29:59Z")
    assert len(app.tick("2026-10-07T11:30Z")) == 1
    assert len(app.tick("2026-10-07T11:55Z")) == 1
    assert not app.tick("2026-10-07T12:00Z")


def test_choose_between_categories_before_writing(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/settings напоминания врач отключить")
    question = app.message("/task 2026-10-07 в 15:00 позвонить врачу", 3)
    assert "категорию" in question.text and not list(tmp_path.rglob("*.md"))
    app.restart()
    app.click(question, "Врач", group=True)
    assert not list(tmp_path.rglob("*.md"))
    app.click(question, "Звонок")
    assert app.read()["reminders"] == ["due"]
    app.click(question, "Врач", query="stale")
    assert len(app.tick("2026-10-07T12:00Z")) == 1


def test_replace_then_disable_one_schedule(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    card = app.message("/task 2026-10-07 в 15:00 встреча")
    app.click(card, "Напоминания")
    assert "списком" in app.messages[-1].text
    app.restart()
    with fail_directory_sync(tmp_path / "Inbox", OSError()):
        app.feed(
            incoming(
                text="за час и в 14:00 и за 15 минут",
                message_id=4,
                date=app.now,
                reply_to_message=incoming(message_id=102).message,
            )
        )
    app.restart()
    assert app.read()["due"] == "2026-10-07T15:00"
    assert not app.tick("2026-10-06T12:00Z")
    (only,) = app.tick("2026-10-07T11:00Z", workers=2)
    app.click(only, "Открыть задачу")
    assert "14:45" in app.messages[-1].text
    app.click(app.messages[-1], "Напоминания")
    app.click(app.messages[-1], "Отключить")
    assert "Без отдельного" in app.messages[-1].text
    app.restart()
    assert not app.tick("2026-10-07T11:45Z")
    assert not app.tick("2026-10-07T12:00Z")


@pytest.mark.parametrize("editor", ["obsidian", "telegram"])
def test_move_preserves_absolute_and_recalculates_advance(
    tmp_path: Path, editor: str
) -> None:
    server, desktop = tmp_path / "server", tmp_path / "desktop"
    server.mkdir()
    desktop.mkdir()
    app = Scenario(server)
    card = app.message("/task 2026-10-06 в 15:00 встреча, напомни в 01:30 и за час")
    (path,) = server.rglob("*.md")
    peer = copyfile(path, desktop / "Тест.md")
    if editor == "obsidian":
        peer.write_text(
            peer.read_text()
            .replace("2026-10-06T15:00", "2026-10-07T17:00")
            .replace("status: active", "status: active\nproject: Тест")
        )
        copyfile(peer, path)
    else:
        app.reschedule(card, "Выбрать дату")
        app.feed(
            incoming(
                text="2026-10-07 17:00",
                message_id=4,
                date=app.now,
                reply_to_message=incoming(message_id=100 + len(app.messages)).message,
            )
        )
        preview = app.messages[-1]
        assert "06.10.2026 01:30" in preview.text and "07.10.2026 16:00" in preview.text
        assert "Напоминание в срок" not in preview.text
        app.click(preview, "Применить")
        copyfile(path, peer)
    app.restart()
    assert not app.tick("2026-10-05T21:40Z")
    assert not app.tick("2026-10-05T21:40:02Z")
    assert not app.tick("2026-10-05T22:29:59Z")
    (early,) = app.tick("2026-10-05T22:30Z")
    app.click(early, "Открыть задачу")
    assert "07.10.2026 16:00" in app.messages[-1].text
    assert not app.tick("2026-10-06T11:00Z")
    assert not app.tick("2026-10-06T12:00Z")
    assert len(app.tick("2026-10-07T13:00Z", workers=2)) == 1
    assert not app.tick("2026-10-07T14:00Z")
    assert path.read_bytes() == peer.read_bytes()


def test_no_backfill_for_past_category_warnings(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    card = app.message("/task 2026-10-06 в 15:00 встреча")
    assert "05.10.2026" not in card.text
    assert "06.10.2026 14:00" in card.text
    app.restart()
    assert not app.tick("2026-10-05T21:40Z")
    assert len(app.tick("2026-10-06T11:00Z")) == 1
    assert len(app.tick("2026-10-06T12:00Z")) == 1


def test_snooze_merged_due_and_absolute_reminder(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/task 2026-10-06 в 15:00 встреча, напомни в 15:00 и в срок")
    (only,) = app.tick("2026-10-06T12:00Z", workers=2)
    app.click(only, "Напомнить через час")
    app.restart()
    assert not app.tick("2026-10-06T12:00:10Z")
    assert len(app.tick("2026-10-06T13:00Z")) == 1


def test_calendar_clock_gap_requires_clarification(tmp_path: Path) -> None:
    app = Scenario(tmp_path, "Europe/Berlin")
    app.message("/settings напоминания день рождения в день срока в 02:30")
    result = app.message("/task 2027-03-28 день рождения", 3)
    assert "Уточните" in result.text
    assert not list(tmp_path.rglob("*.md"))
