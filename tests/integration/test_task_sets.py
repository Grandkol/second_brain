from datetime import datetime
from pathlib import Path
from shutil import copytree
from time import monotonic
from typing import NamedTuple
from uuid import UUID

import pytest

from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_mixed import ProviderCapture, documents

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


class Case(NamedTuple):
    text: str
    tasks: dict[str, str | None]
    note: str = ""


CASES = {
    "17": Case(
        "Купить кисти, забрать холст", {"Купить кисти": None, "забрать холст": None}
    ),
    "18": Case(
        "Вымыть кисти, убрать краски, закрыть окно",
        {"Вымыть кисти": None, "убрать краски": None, "закрыть окно": None},
    ),
    "19": Case(
        "Завтра в 10 купить ленту, в 14 забрать макет",
        {
            "Завтра в 10 купить ленту": "2026-10-06T10:00",
            "в 14 забрать макет": "2026-10-06T14:00",
        },
    ),
    "20": Case(
        "Купить глину, забрать форму", {"Купить глину": None, "забрать форму": None}
    ),
    "21": Case(
        "Для стенда выбрал дерево. Завтра купить доски",
        {"Завтра купить доски": "2026-10-06"},
        "Для стенда выбрал дерево.",
    ),
    "22": Case(
        "Решил поставить стенд у окна. Завтра купить доски и забрать крепёж",
        {"Завтра купить доски": "2026-10-06", "забрать крепёж": "2026-10-06"},
        "Решил поставить стенд у окна.",
    ),
    "23": Case(
        "Для стенда подходит синий. Купить краску, выбрать кисти, забрать валик",
        {"Купить краску": None, "выбрать кисти": None, "забрать валик": None},
        "Для стенда подходит синий.",
    ),
    "24": Case(
        "Решил попробовать FastAPI для нового проекта. Завтра посмотреть документацию, в пятницу начать делать прототип",
        {
            "Завтра посмотреть документацию": "2026-10-06",
            "в пятницу начать делать прототип": "2026-10-09",
        },
        "Решил попробовать FastAPI для нового проекта.",
    ),
    "25": Case(
        "Заметка о макете. Масштаб 1 к 50. Связанная задача по этой заметке — завтра проверить масштаб",
        {"завтра проверить масштаб": "2026-10-06"},
        "Заметка о макете. Масштаб 1 к 50.",
    ),
    "26": Case(
        "Выбрал акварель. Завтра провеирть палитру",
        {"Завтра проверить палитру": "2026-10-06"},
        "Выбрал акварель.",
    ),
}


@pytest.mark.parametrize("number", CASES)
def test_set_capture(tmp_path: Path, number: str) -> None:
    case = CASES[number]
    wire = ProviderCapture({"note": 1, "tasks": list(range(2, 2 + len(case.tasks)))})
    server = tmp_path / "server"
    server.mkdir()
    app = Scenario(server, provider=wire.provider("Fast"))
    app.sent = app.now = datetime.fromisoformat("2026-10-05T18:00+03:00")
    private = number == "20"
    if private:
        app.message("/save_private", 1)
    count = len(app.messages)
    start = monotonic()
    card = app.message(case.text)
    assert monotonic() - start <= 1
    assert len(app.messages) == count + 1
    peer = copytree(server, tmp_path / "desktop")
    app.message(case.text)
    for vault in (peer, server):
        files = documents(vault)
        assert set(files) == set(case.tasks) | ({case.note} if case.note else set())
        assert len({UUID(item["id"]) for item in files.values()}) == len(files)
        assert all(
            item["original_message"] == case.text
            and item.get("private", False) is private
            for item in files.values()
        )
        if case.note:
            assert files[case.note].get("type", "note") == "note"
        for text, due in case.tasks.items():
            task = files[text]
            assert task["type"] == "task" and task["status"] == "active"
            assert task.get("due") == due and "due_kind" not in task
            assert task.get("reminders", []) == (["due"] if due and "T" in due else [])
            if case.note:
                assert task["source_id"] == files[case.note]["id"]
                assert task["source_id"] in task["source_link"]
            else:
                assert "source_id" not in task
            assert text.split()[-1] in card.text
    assert documents(server) == documents(peer)
    assert "✅" in card.text and ("🔒" in card.text) is private
    assert "Подробнее" in visible(card) and "Отменить всё" in visible(card)
    assert "Создать" not in visible(card)
    for due in case.tasks.values():
        if due and "T" in due:
            (signal,) = [
                m for m in app.tick(due + "+03:00", workers=2) if "Сводка" not in m.text
            ]
            assert due[-5:] in signal.text and not app.tick(due + "+03:00")
    assert len(wire.bodies) <= int(bool(case.note))
    assert ("$14,97" if wire.bodies else "$15,00") in app.message("/budget", 4).text
    app.verified(number, start, card, card, cents=3 * len(wire.bodies))


def test_set_details(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    card = app.message(
        "Решил изменить проект. " + ", ".join(f"Купить ленту №{i}" for i in range(15))
    )
    assert "№14" not in card.text
    app.click(card, "Подробнее")
    first = app.messages[-1]
    app.click(first, "Далее")
    last = app.messages[-1]
    assert "№14" in visible(last)
    app.click(last, "Назад")
    assert visible(first) == visible(app.messages[-1])
    app.click(first, "Открыть заметку")
    assert "Решил изменить проект." in app.messages[-1].text
    assert "Перенести срок" in visible(app.open_task(last))


@pytest.mark.parametrize("change", ["undo", "restart", "link", "edit", "conflict"])
def test_set_undo(tmp_path: Path, change: str) -> None:
    from shutil import copyfile

    from tests.disk import fail_directory_sync

    server = tmp_path / "server"
    server.mkdir()
    app = Scenario(server)
    note = "Решил изменить проект."
    text = note + " " + CASES["19"].text
    card = app.message(text)
    files = documents(server)
    desktop = copytree(server, tmp_path / "desktop")
    tasks = [p for p in desktop.rglob("*.md") if "type: task" in p.read_text()]
    if change in {"link", "edit", "conflict"}:
        peer = tasks[-1]
        if change == "link":
            peer = desktop / "Связь.md"
            peer.write_text(f"[[{tasks[0].stem}]]")
        elif change == "edit":
            peer.write_text(peer.read_text() + " Правка")
        else:
            peer = copyfile(peer, peer.with_suffix(".sync-conflict-20261006.md"))
        copyfile(peer, server / peer.relative_to(desktop))
        app.click(card, "Отменить всё")
        assert "Сверьте" in app.messages[-1].text or "Правка" in app.messages[-1].text
        assert all(
            (server / p.relative_to(desktop)).read_bytes() == p.read_bytes()
            for p in desktop.rglob("*.md")
        )
        return
    if change == "restart":
        with fail_directory_sync(server / "Inbox", OSError("disk")):
            app.click(card, "Отменить всё")
        assert "Не удалось" in app.messages[-1].text
        app.restart()
    else:
        app.click(card, "Отменить всё")
    app.restart()
    app.click(card, "Отменить всё")
    restore = app.messages[-1]
    assert "корзин" in restore.text and "2" in restore.text
    app.message(text)
    remaining = documents(server)
    assert note not in remaining and len(remaining) == 2
    assert all(t["status"] == "cancelled" for t in remaining.values())
    app.click(restore, "Восстановить")
    assert documents(server)[note] == files[note]
    assert "Нет задач" in app.message("/tasks", 5).text
    assert all(
        "Нет задач" in signal.text
        for signal in app.tick("2026-10-06T10:00+03:00", workers=2)
    )


def test_one_private_answer_completes_set(tmp_path: Path) -> None:
    from tests.integration.test_task_privacy import reply

    wire = ProviderCapture({})
    app = Scenario(tmp_path, provider=wire.provider("Fast"))
    question = app.message("Завтра в 25 проверить макет, забрать холст")
    assert "Ответьте" in question.text and "забрать холст" in question.text
    assert not documents(tmp_path)
    app.message("/save_private", 3)
    reply(app, "в 15", 4, app.ids[id(question)])
    assert "Отменить всё" in visible(app.messages[-1])
    saved = documents(tmp_path)
    assert len(saved) == 2 and all(r["private"] for r in saved.values())
    assert {r.get("due") for r in saved.values()} == {"2026-10-06T15:00", None}
    reply(app, "в 16", 5, app.ids[id(question)])
    assert documents(tmp_path) == saved and not wire.bodies


def test_partial_stop(tmp_path: Path) -> None:
    import os
    from typing import Any
    from unittest.mock import patch

    app = Scenario(tmp_path)
    link = os.link

    def interrupt(*args: Any, **kwargs: Any) -> None:
        if documents(tmp_path):
            raise OSError("disk")
        link(*args, **kwargs)

    with patch("os.link", side_effect=interrupt):
        report = app.message(CASES["19"].text)
    assert "частично" in report.text
    app.click(report, "Отменить всё")
    app.restart()
    app.message(CASES["19"].text)
    assert app.read()["status"] == "cancelled"


def test_structure_separate_from_original(tmp_path: Path) -> None:
    wire = ProviderCapture({"note": 1, "tasks": [2, 3, 4]})
    app = Scenario(tmp_path, provider=wire.provider("Fast"))
    original = "Структурируй эту мысль. Мне нужен макет. Как его проверить?"
    card = app.message(original)
    assert app.read()["body"] == original
    app.click(card, "Подробнее")
    details = app.messages[-1].text
    assert (
        "Мысли" in details and "Вопросы" in details and "Как его проверить?" in details
    )
    assert "Дополнения" not in details and app.read()["body"] == original
    card = app.message(CASES["23"].text, 3)
    app.click(card, "Подробнее")
    assert "Мысли" in app.messages[-1].text and len(wire.bodies) == 1


@pytest.mark.parametrize("reason", ["missing", "extra", "target", "refused"])
def test_reject_untrusted_plan(tmp_path: Path, reason: str) -> None:
    from typing import Any

    class Wire(ProviderCapture):
        def exchange(
            self,
            url: str,
            headers: dict[str, str],
            body: dict[str, Any],
            timeout: float,
        ) -> tuple[int, dict[str, Any]]:
            self.bodies.append(body)
            if reason == "refused" or "JSON" not in body["input"][0]["content"]:
                return 400, {"error": {"code": "invalid_request_error"}}
            from tests.integration.ai_stub import completed

            return completed(self.value)

    wire = Wire({"note": 1, "tasks": [2, 3]})
    if reason == "missing":
        wire.value["tasks"] = [2]
    elif reason == "extra":
        wire.value["tasks"] = [2, 3, 4]
    else:
        wire.value["source_id"] = "1699ccde-1257-45ee-a0b5-c166104a5329"
    app = Scenario(tmp_path, provider=wire.provider("Fast"))
    text = "Макет выбран. Завтра проверить 12 деталей, в пятницу отправить отчёт Анне"
    plan = app.message(text)
    assert not documents(tmp_path) and "Исключить 1" in visible(plan)
    app.restart()
    app.message(text)
    (request,) = wire.bodies
    assert request["store"] is False and "JSON" in request["input"][0]["content"]
    assert (
        "12 деталей" in request["input"][1]["content"]
        and "Анне" in request["input"][1]["content"]
    )
    app.click(plan, "Сохранить оригинал")
    assert app.read()["body"] == text


def test_cancel_during_publication(tmp_path: Path) -> None:
    import os
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Timer
    from typing import Any
    from unittest.mock import patch

    from aiogram import Bot
    from aiogram.methods import SendMessage

    status = Event()
    release = Event()

    class Held(Scenario):
        async def exchange(self, bot: Bot, method: object, **kwargs: object) -> object:
            result = await super().exchange(bot, method, **kwargs)
            if isinstance(method, SendMessage):
                status.set()
            return result

    app = Held(tmp_path)
    owner = Scenario(tmp_path)
    link = os.link

    def hold(*args: Any, **kwargs: Any) -> None:
        link(*args, **kwargs)
        assert release.wait(5)

    with ThreadPoolExecutor() as pool, patch("os.link", side_effect=hold):
        work = pool.submit(app.message, CASES["18"].text)
        try:
            assert status.wait(3)
            Timer(0.5, release.set).start()
            owner.click(app.messages[0], "Отменить всё")
        finally:
            release.set()
        work.result()
    app.restart()
    assert app.read()["status"] == "cancelled"


def test_concurrent_restart_after_partial_set(tmp_path: Path) -> None:
    import os
    from concurrent.futures import ThreadPoolExecutor
    from typing import Any
    from unittest.mock import patch

    wire = ProviderCapture({"note": 1, "tasks": [2, 3, 4]})
    app = Scenario(tmp_path, provider=wire.provider("Fast"))
    second = Scenario(tmp_path, provider=app.provider)
    link = os.link

    def interrupt(*args: Any, **kwargs: Any) -> None:
        if documents(tmp_path):
            raise OSError("disk")
        link(*args, **kwargs)

    with patch("os.link", side_effect=interrupt):
        report = app.message(CASES["23"].text)
    assert "частично" in report.text
    (first,) = tmp_path.rglob("*.md")
    inode = first.stat().st_ino
    with ThreadPoolExecutor() as pool:
        workers = [pool.submit(instance.restart) for instance in (app, second)]
        for worker in workers:
            worker.result()
    files = documents(tmp_path)
    assert len(files) == 4 and first.stat().st_ino == inode and len(wire.bodies) == 1
    assert {r.get("source_id") for r in files.values()} == {
        None,
        files[CASES["23"].note]["id"],
    }


@pytest.mark.parametrize(
    "tail",
    [
        "Завтра Анне проверить 12 деталей, забрать образцы",
        "Завтра не отправить 12 писем, проверить документы",
        "Завтра проверить 12 деталей, если успею забрать образцы",
        "Завтра проверить документы, забрать образцы?",
    ],
    ids=["assignee", "negation", "condition", "question"],
)
def test_disputed_set_needs_owner(tmp_path: Path, tail: str) -> None:
    wire = ProviderCapture({"note": 1, "tasks": [2, 3]})
    app = Scenario(tmp_path, provider=wire.provider("Fast"))
    card = app.message("Макет выбран. " + tail)
    assert "✅" not in card.text and not documents(tmp_path)
    assert "Отмена" in visible(card)
    app.click(card, "Отмена")
    app.restart()
    assert not documents(tmp_path)


def test_restart_interrupted_set_restore(tmp_path: Path) -> None:
    from tests.disk import fail_directory_sync

    app = Scenario(tmp_path)
    card = app.message(CASES["24"].text)
    note = CASES["24"].note
    original = documents(tmp_path)[note]
    app.click(card, "Отменить всё")
    with fail_directory_sync(tmp_path / "Inbox", OSError("disk")):
        app.click(app.messages[-1], "Восстановить")
    assert "Не удалось" in app.messages[-1].text
    app.restart()
    assert "восстановлена" in app.messages[-1].text
    assert documents(tmp_path)[note] == original


def test_nearby_mixed_signal_skips_model(tmp_path: Path) -> None:
    wire = ProviderCapture({"note": 1, "tasks": [2]})
    app = Scenario(tmp_path, provider=wire.provider("Fast"))
    app.sent = app.now = datetime.fromisoformat("2026-10-05T18:00:55+03:00")
    card = app.message("Для выставки подходит синий. Позвонить сегодня в 18:01")
    assert not wire.bodies and not documents(tmp_path)
    assert "сигнал не назначен" in card.text.lower()
    assert not app.tick("2026-10-05T18:01:03+03:00")
