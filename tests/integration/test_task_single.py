from datetime import datetime
from decimal import Decimal
from pathlib import Path
from shutil import copytree
from time import monotonic
from typing import NamedTuple

import pytest

from second_brain.ai import Model, Provider
from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_acceptance import fields
from tests.integration.test_task_ai import Wire
from tests.integration.test_task_privacy import reply

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


class Case(NamedTuple):
    text: str
    kind: str = "note"
    due: str | None = None
    private: bool = False
    answer: str = ""


CASES = {
    "01": Case("Мне интересна история маяков"),
    "02": Case("Выставка 2 октября запомнилась макетами"),
    "03": Case("Цвета\nСиний и белый"),
    "04": Case("/note https://example.test/a"),
    "05": Case("Цитата из книги «Позвонить завтра»"),
    "06": Case("Эскиз для выставки", private=True),
    "07": Case("/task Купить бумагу", "task"),
    "08": Case("Завтра купить молоко", "task", "2026-10-06"),
    "09": Case("Завтра в 12 купить корм коту", "task", "2026-10-06T12:00"),
    "10": Case("Через 20 минут выключить таймер", "task", "2026-10-05T18:20"),
    "11": Case("Завтра вечером открыть выставку", "task", "2026-10-06T20:00"),
    "12": Case("28 числа в 12 позвонить в музей", "task", "2026-10-28T12:00"),
    "13": Case("Сдать макет до 9 октября", "task", "2026-10-09"),
    "14": Case("Завтра с 14 до 16 встреча с художником", "task", "2026-10-06T14:00"),
    "15": Case("Каждый день в 19 поливать кактус", "task", "2026-10-05T19:00"),
    "16": Case("/task Завтра в 8 купить краски", "task", "2026-10-06T08:00", True),
    "39": Case(
        "Завтра в пятницу забрать заказ",
        "task",
        "2026-10-09",
        answer="В пятницу, 9 октября",
    ),
    "40": Case("Напомни в пятницу", "task", "2026-10-09", answer="Забрать макет"),
}


@pytest.mark.parametrize("number", CASES)
def test_single_capture(tmp_path: Path, number: str) -> None:
    case = CASES[number]
    wire = Wire()
    server = tmp_path / "server"
    server.mkdir()
    app = Scenario(
        server,
        provider=Provider(
            (Model("quick", "Fast", fixed=Decimal("0.03")),), transport=wire
        ),
    )
    app.sent = app.now = datetime.fromisoformat("2026-10-05T18:00+03:00")
    app.message("/settings напоминания встреча в срок", 1)
    app.message("/settings напоминания крайний срок отключить", 2)
    app.message("/settings пропуски продолжить", 3)
    if case.private:
        app.message("/save_private", 4)
    start = len(app.messages)
    before = monotonic()
    card = app.message(case.text, 5)
    assert monotonic() - before <= 1
    assert len(app.messages) == start + 1
    actions = 0
    if case.answer:
        assert not list(server.rglob("*.md"))
        assert "Нет задач" in app.message("/tasks", 6).text
        if number == "39":
            assert (
                "Когда забрать заказ?" in card.text
                and "Завтра, 6 октября" in visible(card)
            )
            app.click(card, case.answer)
        else:
            assert "О чём напомнить" in card.text and "9 октября" in card.text
            reply(app, case.answer, 7, app.ids[id(card)])
        actions += 1
        card = app.messages[-1]
    documents = [p for p in server.rglob("*.md") if p.name != "Задачи.md"]
    (document,) = documents
    result = {**fields(document), "body": document.read_text().split("\n---\n", 1)[1]}
    assert result.get("type", "note") == case.kind
    assert result.get("private", False) is case.private
    assert ("🔒" in card.text) is case.private and "✅" in card.text
    original = case.text.removeprefix("/task ").removeprefix("/note ")
    assert original in str(result.get("original_text", result["body"]))
    if number == "40":
        assert case.answer in str(result["body"])
    else:
        assert result["body"] == original
    assert result.get("due") == case.due
    assert result.get("event_end") == ("2026-10-06T16:00" if number == "14" else None)
    assert result.get("due_kind") == ("deadline" if number == "13" else None)
    assert result.get("repeat") == ("daily" if number == "15" else None)
    assert result.get("missed_policy") == ("skip" if number == "15" else None)
    assert "source_id" not in result
    assert result.get("reminders", []) == (
        ["due"] if case.due and "T" in case.due else []
    )
    copytree(server, tmp_path / "desktop")
    path = tmp_path / "desktop" / document.relative_to(server)
    assert (
        path.read_bytes()
        == (server / path.relative_to(tmp_path / "desktop")).read_bytes()
    )
    if case.due and "T" in case.due:
        assert "Напоминание в срок" in card.text
        (signal,) = app.tick(case.due + "+03:00", workers=2)
        assert case.due[-5:] in signal.text
        assert not app.tick(case.due + "+03:00")
    assert not wire.bodies and "$15,00" in app.message("/budget", 8).text
    assert "Изменить" in visible(card) and "Отменить" in visible(card)
    app.verified(number, before, app.messages[start], card, actions=actions)


def test_undo_one_of_two_identical_tasks(tmp_path: Path) -> None:
    from tests.test_capture import OWNER

    app = Scenario(tmp_path)
    text = CASES["09"].text
    card = app.message(text, 2)
    (first,) = (tmp_path / "Inbox").glob("*.md")
    app.message(text, 3)
    app.click(card, "Отменить", sender=OWNER + 1)
    app.click(card, "Отменить", group=True)
    assert len(app.messages) == 2 and fields(first)["status"] == "active"
    app.click(card, "Отменить")
    assert fields(first)["status"] == "cancelled"
    assert "отменена" in app.messages[-1].text
    app.restart()
    app.click(card, "Отменить")
    app.message(text, 2)
    assert visible(app.message("/tasks", 5)).count("корм коту") == 1
    assert len(app.tick("2026-10-06T09:00Z", workers=2)) == 1
    assert len(list((tmp_path / "Inbox").glob("*.md"))) == 2


def test_note_undo_and_restore_across_restart(tmp_path: Path) -> None:
    server = tmp_path / "server"
    server.mkdir()
    app = Scenario(server)
    card = app.message(CASES["01"].text)
    (note,) = server.rglob("*.md")
    original = note.read_bytes()
    copytree(server, tmp_path / "desktop")
    app.click(card, "Отменить")
    assert not list(server.rglob("*.md"))
    assert "корзин" in app.messages[-1].text
    app.restart()
    app.message(CASES["01"].text)
    assert not list(server.rglob("*.md"))
    app.click(card, "Отменить")
    app.click(app.messages[-1], "Восстановить")
    app.click(card, "Отменить")
    (restored,) = server.rglob("*.md")
    assert restored.read_bytes() == original


@pytest.mark.parametrize(
    "change", ["link", "task-link", "sync-conflict", "note", "task", "symlink"]
)
def test_new_relationship_or_version_blocks_undo(tmp_path: Path, change: str) -> None:
    from shutil import copyfile

    server = tmp_path / "server"
    server.mkdir()
    app = Scenario(server)
    card = app.message(CASES["09" if change.startswith("task") else "01"].text)
    (source,) = server.rglob("*.md")
    desktop = copytree(server, tmp_path / "desktop")
    peer = desktop / source.relative_to(server)
    if change.endswith("link") and change != "symlink":
        peer = desktop / "Связь.md"
        peer.write_text(f"[[Inbox/{source.stem}|Источник]]")
    elif change == "sync-conflict":
        peer = copyfile(peer, peer.with_suffix(".sync-conflict-20261006.md"))
    elif change == "symlink":
        source.unlink()
        source.symlink_to(peer)
    else:
        peer.write_text(peer.read_text().replace("12:00", "13:00") + " Правка")
    if change != "symlink":
        copyfile(peer, server / peer.relative_to(desktop))
    app.click(card, "Отменить")
    assert all(
        (server / p.relative_to(desktop)).read_bytes() == p.read_bytes()
        for p in desktop.rglob("*.md")
    )
    if change in ("task", "note"):
        assert "Правка" in app.messages[-1].text
    else:
        assert "Сверьте" in app.messages[-1].text


@pytest.mark.parametrize("number", ["01", "09"])
def test_restart_after_failed_undo_sync(tmp_path: Path, number: str) -> None:
    from tests.disk import fail_directory_sync

    app = Scenario(tmp_path)
    card = app.message(CASES[number].text)
    with fail_directory_sync(tmp_path / "Inbox", OSError("disk")):
        app.click(card, "Отменить")
    assert "Не удалось" in app.messages[-1].text
    app.restart()
    if number == "01":
        app.click(app.messages[-1], "Восстановить")
        assert app.read()["body"] == CASES[number].text
    else:
        assert (
            "отменена" in app.messages[-1].text and app.read()["status"] == "cancelled"
        )
        assert not app.tick("2026-10-06T09:00Z")


def test_replayed_receipt_keeps_actions_and_private_once(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    text = CASES["09"].text
    first = app.message(text, 2)
    app.restart()
    app.message("/save_private", 3)
    repeat = app.message(text, 2)
    assert visible(first) == visible(repeat)
    assert "🔒" in app.message("Эскиз для выставки", 4).text
    app.click(repeat, "Изменить")
    assert "Перенести срок" in visible(app.messages[-1])


def test_reply_only_to_active_question(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    question = app.message(CASES["40"].text, 2)
    app.message("Отдельная мысль", 3)
    assert app.read()["body"] == "Отдельная мысль"
    app.restart()
    app.click(question, "Отменить")
    reply(app, "Забрать макет", 4, app.ids[id(question)])
    assert app.read()["body"] == "Отдельная мысль"
    second = app.message(CASES["40"].text, 5)
    app.message("/save_private", 6)
    reply(app, "Забрать макет", 7, app.ids[id(second)])
    reply(app, "Забрать макет", 7, app.ids[id(second)])
    files = list(tmp_path.rglob("*.md"))
    assert len(files) == 2
    (task,) = (fields(p) for p in files if "макет" in p.read_text())
    assert task["due"] == "2026-10-09" and task["private"] is True


def test_restore_never_replaces_existing_file(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    card = app.message("/note Эскиз")
    (path,) = tmp_path.rglob("*.md")
    app.click(card, "Отменить")
    restore = app.messages[-1]
    path.write_text("Независимая запись")
    app.click(restore, "Восстановить")
    assert path.read_text() == "Независимая запись"
    assert "восстановлена" not in app.messages[-1].text


def test_undo_while_signal_is_being_delivered(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from aiogram import Bot
    from aiogram.methods import SendMessage

    started = Event()
    release = Event()

    class HeldTelegram(Scenario):
        async def exchange(self, bot: Bot, method: object, **kwargs: object) -> object:
            if isinstance(method, SendMessage) and "корм коту" in method.text:
                started.set()
                assert release.wait(5)
            return await super().exchange(bot, method, **kwargs)

    app = Scenario(tmp_path)
    card = app.message(CASES["09"].text)
    worker = HeldTelegram(tmp_path)
    with ThreadPoolExecutor() as pool:
        sent = pool.submit(worker.tick, "2026-10-06T09:00Z")
        try:
            assert started.wait(5)
            app.click(card, "Отменить")
        finally:
            release.set()
    assert len(sent.result()) == 1
    assert "отменена" in app.messages[-1].text
    assert not app.tick("2026-10-06T09:00Z")
    assert app.read()["status"] == "cancelled"


def test_expired_trash_cannot_be_restored(tmp_path: Path) -> None:
    from datetime import timedelta

    app = Scenario(tmp_path)
    card = app.message("/note Эскиз")
    app.click(card, "Отменить")
    restore = app.messages[-1]
    app.now += timedelta(days=90)
    app.restart()
    app.click(restore, "Восстановить")
    assert not list(tmp_path.rglob("*.md"))
    assert "недоступна" in app.messages[-1].text


def test_edits_available_for_new_series(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.sent = app.now = datetime.fromisoformat("2026-10-05T18:00+03:00")
    app.message("/settings пропуски продолжить", 1)
    card = app.message(CASES["15"].text)
    app.click(card, "Изменить")
    assert "Вся серия" in visible(app.messages[-1])
