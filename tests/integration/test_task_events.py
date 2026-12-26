from datetime import datetime
from pathlib import Path
from shutil import copyfile

import pytest

from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_batches import task_files
from tests.test_capture import incoming

pytestmark = pytest.mark.usefixtures("database")


@pytest.mark.parametrize(
    ("phrase", "expected"),
    [
        ("до 28 декабря", "2027-12-28"),
        ("к пятнице", "2027-03-05"),
        ("не позднее 28 февраля в 18", "2027-02-28T18:00"),
        ("до конца месяца", "2027-02-28"),
        ("в течение трёх дней", "2027-03-02"),
    ],
    ids=["date", "friday", "timed", "february", "elapsed"],
)
def test_deadline_is_a_boundary(tmp_path: Path, phrase: str, expected: str) -> None:
    app = Scenario(tmp_path)
    app.sent = datetime.fromisoformat("2027-02-27T23:30+03:00")
    app.now = datetime.fromisoformat("2027-02-28T00:30+03:00")
    card = app.message(f"Сдать отчёт {phrase}")
    assert "Крайний срок" in card.text
    assert app.read()["due"] == expected
    assert app.read()["due_kind"] == "deadline"
    assert "00:00" not in card.text


def test_countdown_in_both_digests(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    card = app.message("К пятнице сдать отчёт")
    meeting = app.message("В пятницу встреча", 3)
    assert "Крайний срок" not in meeting.text
    digest = tmp_path / "Сводки" / "Задачи.md"
    for day, expected in [
        (8, "остался 1 день"),
        (9, "сегодня"),
        (10, "просрочено на 1 день"),
    ]:
        (daily,) = app.tick(f"2026-10-{day:02d}T07:00Z")
        for text in [daily.text, digest.read_text()]:
            assert "Крайний срок" in text
            assert expected in text
            assert "00:00" not in text
        if day == 9:
            assert daily.text.count("Крайний срок") == 1
            assert "встреча" in daily.text
    app.click(card, "Выполнено")
    assert "отчёт" not in visible(app.message("/tasks", 5))
    assert "отчёт" not in digest.read_text()


def test_deadline_rules_can_be_changed_and_muted(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    settings = app.message("/settings напоминания крайний срок за 2 дня и в день срока")
    assert "Крайний срок · за 2 дн." in settings.text
    app.restart()
    custom = app.message("К пятнице купить билеты", 3)
    assert "за 2 дн." in custom.text and "накануне" not in custom.text
    muted = app.message("К пятнице сдать диплом", 4)
    app.click(muted, "Напоминания")
    app.click(app.messages[-1], "Отключить")
    assert "Крайний срок" in app.messages[-1].text
    explicit = app.message("До 9 октября в 15 сдать отчёт, напомни за час", 5)
    assert "14:00" in explicit.text and "за 2 дн." not in explicit.text
    assert "осталось 86 ч 30 мин" in app.message("/tasks", 6).text
    app.restart()
    (early,) = app.tick("2026-10-07T07:00Z")
    assert (
        "билеты" in early.text
        and "диплом" not in early.text
        and "отчёт" not in early.text
    )
    (empty,) = app.tick("2026-10-08T07:00Z")
    assert "Нет задач" in empty.text
    (due,) = app.tick("2026-10-09T07:00Z")
    assert "диплом" not in due.text and due.text.count("Срок сегодня") == 1
    app.click(due, "Весь день")
    day = app.messages[-1].text
    assert "диплом" in day and day.count("Срок сегодня") == 1
    assert len(app.tick("2026-10-09T11:00Z")) == 1
    assert not app.tick("2026-10-09T12:00Z")


def test_event_in_two_vaults(tmp_path: Path) -> None:
    vault, desktop = tmp_path / "server", tmp_path / "desktop"
    vault.mkdir()
    desktop.mkdir()
    app = Scenario(vault)
    event = app.message("Завтра с 14 до 16 встреча")
    assert "14:00–16:00" in event.text and "2 ч" in event.text
    assert app.read()["due"] == "2026-10-06T14:00"
    assert app.read()["event_end"] == "2026-10-06T16:00"
    (server,) = vault.rglob("*.md")
    copy = copyfile(server, desktop / "Тест.md")
    app.restart()
    assert "14:00–16:00" in app.open_task(app.message("/tasks", 3)).text
    copy.write_text(
        copy.read_text().replace("T14:00", "T17:00").replace("T16:00", "T18:30")
    )
    copyfile(copy, server)
    app.restart()
    assert not app.tick("2026-10-05T21:40Z")
    assert not app.tick("2026-10-05T21:40:02Z")
    app.restart()
    card = app.open_task(app.message("/tasks", 4))
    assert "17:00–18:30" in card.text and "1 ч 30 мин" in card.text
    assert not app.tick("2026-10-06T10:00Z")
    assert not app.tick("2026-10-06T11:00Z")
    assert len(app.tick("2026-10-06T13:00Z")) == 1
    assert len(app.tick("2026-10-06T14:00Z")) == 1
    assert copy.read_bytes() == server.read_bytes()


def test_touching_events_and_overlap_choice(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    invalid = app.message("/task Завтра с 16 до 14 репетиция")
    assert "Уточните" in invalid.text and not list(tmp_path.rglob("*.md"))
    app.message("Завтра с 2 до 4 репетиция", 3)
    adjacent = app.message("Завтра с 16:00 до 17:00 хор", 4)
    assert "пересеч" not in adjacent.text.lower()
    app.click(adjacent, "Отменить задачу")
    app.click(app.messages[-1], "Подтвердить отмену")
    warning = app.message("Завтра 15:30–16:30 концерт", 5)
    assert "Пересечение · 30 мин" in warning.text
    for value in (
        "репетиция",
        "концерт",
        "06.10.2026 14:00–16:00",
        "06.10.2026 15:30–16:30",
    ):
        assert value in warning.text
    files = {f: f.read_bytes() for f in tmp_path.rglob("*.md")}
    app.restart()
    app.click(warning, "Оставить оба")
    assert "Оба события" in app.messages[-1].text
    app.click(warning, "Перенести", query="stale")
    assert all(f.read_bytes() == original for f, original in files.items())
    listing = app.message("/tasks", 6)
    assert "14:00–16:00" in listing.text and "15:30–16:30" in listing.text


@pytest.mark.parametrize("decision", ["move-first", "move-second", "cancel", "stale"])
def test_move_event_after_confirmation_only(tmp_path: Path, decision: str) -> None:
    app = Scenario(tmp_path)
    app.message("Завтра с 14 до 16 репетиция")
    notice = app.message("Завтра с 15:30 до 16:30 концерт", 3)
    files = {f: f.read_bytes() for f in tmp_path.rglob("*.md")}
    app.click(notice, "Перенести", group=True)
    assert app.messages[-1] == notice
    app.click(notice, "Перенести")
    selection = app.messages[-1]
    assert "Какое событие" in selection.text
    second = decision == "move-second"
    app.click(selection, "Событие 2" if second else "Событие 1")
    app.restart()
    app.feed(
        incoming(
            text="завтра с 17 до 19" if second else "с 17 до 18",
            message_id=4,
            date=app.now,
            reply_to_message=incoming(message_id=100 + len(app.messages)).message,
        )
    )
    preview = app.messages[-1]
    expected = "07.10.2026 17:00–19:00" if second else "06.10.2026 17:00–18:00"
    assert expected in preview.text
    assert all(f.read_bytes() == original for f, original in files.items())
    if decision == "stale":
        peer = next(f for f in files if "концерт" in f.read_text())
        peer.write_text(peer.read_text().replace("концерт", "спектакль"))
        files[peer] = peer.read_bytes()
    app.restart()
    app.click(preview, "Выйти" if decision == "cancel" else "Применить")
    app.click(preview, "Применить", query="duplicate")
    if decision in ("cancel", "stale"):
        assert all(f.read_bytes() == original for f, original in files.items())
        return
    assert sum(f.read_bytes() != original for f, original in files.items()) == 1
    app.restart()
    listing = app.message("/tasks", 5)
    assert expected in app.open_task(listing, 2).text
    assert ("14:00–16:00" if second else "15:30–16:30") in app.open_task(
        listing, 1
    ).text
    assert len(app.tick("2026-10-06T11:00Z")) == int(second)
    assert len(app.tick("2026-10-06T12:30Z")) == int(not second)
    assert len(app.tick("2026-10-07T14:00Z" if second else "2026-10-06T14:00Z")) == 1


@pytest.mark.parametrize("editor", ["obsidian", "telegram"])
def test_moved_event_can_overlap(tmp_path: Path, editor: str) -> None:
    vault, desktop = tmp_path / "server", tmp_path / "desktop"
    vault.mkdir()
    desktop.mkdir()
    app = Scenario(vault)
    app.message("Завтра с 14 до 16 репетиция")
    card = app.message("Завтра с 17 до 18 концерт", 3)
    path = next(f for f in vault.rglob("*.md") if "концерт" in f.read_text())
    peer = copyfile(path, desktop / "Концерт.md")
    if editor == "obsidian":
        peer.write_text(
            peer.read_text().replace("T17:00", "T15:30").replace("T18:00", "T16:30")
        )
        copyfile(peer, path)
        app.tick("2026-10-05T21:40Z")
        app.tick("2026-10-05T21:40:02Z")
    else:
        app.reschedule(card, "Выбрать дату")
        app.feed(
            incoming(
                text="в 15:30",
                message_id=4,
                date=app.now,
                reply_to_message=incoming(message_id=100 + len(app.messages)).message,
            )
        )
        app.click(app.messages[-1], "Применить")
        copyfile(path, peer)
    assert "Пересечение · 30 мин" in app.messages[-1].text
    app.click(app.messages[-1], "Оставить оба")
    app.restart()
    assert "Оба события" in app.messages[-1].text
    assert path.read_bytes() == peer.read_bytes()
    assert len(app.tick("2026-10-06T11:00Z")) == 1
    assert len(app.tick("2026-10-06T12:30Z")) == 1
    assert not app.tick("2026-10-06T14:00Z")


def test_deadline_survives_clarification_and_offline_edit(tmp_path: Path) -> None:
    vault, desktop = tmp_path / "server", tmp_path / "desktop"
    vault.mkdir()
    desktop.mkdir()
    app = Scenario(vault)
    question = app.message("До 32 октября сдать отчёт")
    assert "Уточните" in question.text
    app.feed(
        incoming(
            text="9 октября",
            message_id=3,
            date=app.now,
            reply_to_message=incoming(message_id=101).message,
        )
    )
    assert "Крайний срок" in app.messages[-1].text
    (server,) = vault.rglob("*.md")
    copy = copyfile(server, desktop / "Срок.md")
    copy.write_text(copy.read_text().replace("2026-10-09", "2026-10-11"))
    copyfile(copy, server)
    app.restart()
    app.tick("2026-10-05T21:40Z")
    app.tick("2026-10-05T21:40:02Z")
    app.restart()
    for day in ("08", "09"):
        (empty,) = app.tick(f"2026-10-{day}T07:00Z")
        assert "Нет задач" in empty.text
    (prior,) = app.tick("2026-10-10T07:00Z")
    assert "Срок завтра" in prior.text and "Крайний срок" in prior.text
    assert "due_kind: deadline" in copy.read_text()
    assert server.read_bytes() == copy.read_bytes()


@pytest.mark.parametrize(
    ("phrase", "expected"),
    [
        ("до пятницы", "2026-10-09"),
        ("к среде", "2026-10-07"),
        ("не позднее четверга", "2026-10-08"),
        ("до 18:30 завтра", "2026-10-06T18:30"),
        ("до конца месяца", "2026-10-31"),
        (
            "без срока, купить 2-3 тетради",
            ("Подготовить доклад без срока", "купить 2-3 тетради"),
        ),
    ],
    ids=["until", "by", "latest", "exact", "month", "quantity"],
)
def test_deadline_forms(
    tmp_path: Path, phrase: str, expected: str | tuple[str, str]
) -> None:
    app = Scenario(tmp_path)
    card = app.message(f"/task Подготовить доклад {phrase}")
    if isinstance(expected, str):
        assert app.read()["due"] == expected
        assert "Крайний срок" in card.text
        return

    assert "Крайний срок" not in card.text
    for number, body in enumerate(expected, 1):
        assert f"{number}. {body}\nЗадача без срока и напоминаний" in card.text
    assert not list(tmp_path.rglob("*.md"))
    app.click(card, "Создать все")
    files = task_files(tmp_path)
    assert set(files) == set(expected)
    assert len({fields["id"] for fields in files.values()}) == 2
    for fields in files.values():
        assert "due" not in fields and "due_kind" not in fields
        assert not fields.get("reminders")
    assert not app.tick("2026-10-06T00:00Z")


def test_quantity_range_in_single_purchase_has_no_deadline(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    card = app.message("/task Купить 2-3 тетради")
    assert "Задача без срока и напоминаний" in card.text
    task = app.read()
    assert task["body"] == "Купить 2-3 тетради"
    assert "due" not in task and "due_kind" not in task
    assert not task.get("reminders")


def test_move_to_deadline_with_explicit_warning(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    card = app.message("/task Подготовить доклад")
    identifier = app.read()["id"]
    app.reschedule(card, "Выбрать дату")
    app.feed(
        incoming(
            text="к пятнице в 15, напомни за час",
            message_id=4,
            date=app.now,
            reply_to_message=incoming(message_id=100 + len(app.messages)).message,
        )
    )
    preview = app.messages[-1]
    assert "Крайний срок" in preview.text and "09.10.2026 14:00" in preview.text
    assert "due" not in app.read()
    app.click(preview, "Применить")
    assert app.read()["id"] == identifier
    assert app.read()["reminders"] == ["before 60"]
    app.restart()
    assert len(app.tick("2026-10-09T11:00Z")) == 1
    assert not app.tick("2026-10-09T12:00Z")
