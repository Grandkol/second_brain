import os
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID

import psycopg
import pytest
from ruamel.yaml import YAML

from tests.integration.scenario import Scenario
from tests.test_capture import COMMAND_HINT, OWNER

pytestmark = pytest.mark.usefixtures("database")


@pytest.mark.parametrize(
    ("text", "due"),
    [
        ("Завтра позвонить", "2026-10-06"),
        ("Завтра в 15:00 позвонить в мастерскую", "2026-10-06T15:00"),
        ("Через два часа проверить сервер", "2026-10-06T01:30"),
        ("К пятнице подготовить отчёт", "2026-10-09"),
        ("Изучить Rust", None),
    ],
    ids=["day", "time", "interval", "friday", "undated"],
)
def test_plain_request_is_a_task(tmp_path: Path, text: str, due: str | None) -> None:
    app = Scenario(tmp_path)
    reply = app.message(text)
    assert "Задача" in reply.text
    result = app.read()
    assert result["type"] == "task" and result["body"] == text
    assert result.get("due") == due


def test_literal_note_and_invalid_commands_never_schedule(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    text = "Завтра в 15:00 позвонить"
    assert "Заметка" in app.message(f"/note {text}", 2).text
    assert "Новая задача" in app.message("/task", 3).text
    assert COMMAND_HINT in app.message(f"/unknown {text}", 4).text
    app.restart()
    note = app.read()
    assert note["body"] == text and "type" not in note
    assert "Нет задач" in app.message("/tasks", 5).text
    assert not app.tick("2026-10-06T12:00Z")


def test_thought_is_a_note(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    text = "Идея для статьи — как подготовить отчёт к пятнице"
    reply = app.message(text)
    assert "Заметка" in reply.text
    assert app.read()["body"] == text and "type" not in app.read()


@pytest.mark.parametrize(
    ("label", "kind"),
    [("Создать задачу", "task"), ("Сохранить заметку", "note")],
    ids=["task", "note"],
)
def test_choice_is_durable_and_only_owner_can_choose(
    tmp_path: Path, label: str, kind: str
) -> None:
    app = Scenario(tmp_path)
    text = "Может, завтра в 15:00 проверить сервер?"
    question = app.message(text)
    app.restart()
    app.click(question, label, sender=OWNER + 1)
    app.click(question, label, group=True)
    assert app.messages == [question]
    assert not list(tmp_path.rglob("*.md"))
    app.click(question, label)
    reply = app.messages[-1]
    result = app.read()
    assert result.get("type", "note") == kind and result["body"] == text
    assert ("Задача" if kind == "task" else "Заметка") in reply.text
    app.click(question, "Создать оба", query="again")
    app.message(text)
    assert app.read() == result
    assert len(app.tick("2026-10-06T12:00Z")) == int(kind == "task")


def test_type_precedes_date_question(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    question = app.message("Может, завтра в 15:00 или 16:00 позвонить?")
    app.click(question, "Создать задачу")
    date = app.messages[-1]
    assert "Уточните дату" in date.text
    app.restart()
    app.click(question, "Сохранить заметку")
    assert not list(tmp_path.rglob("*.md"))
    app.click(date, "Без срока")
    assert app.read()["type"] == "task" and "due" not in app.read()


MATERIAL = "**Прочитать** завтра в 15:00\n[Текст](https://example.invalid/page)  "


def pair(vault: Path) -> tuple[Path, Path]:
    files = list(vault.rglob("*.md"))
    assert len(files) == 2
    (task,) = (p for p in files if "type: task" in p.read_text())
    (source,) = set(files) - {task}
    return source, task


def properties(path: Path) -> dict[str, object]:
    header, body = path.read_text()[4:].split("\n---\n", 1)
    assert body == MATERIAL
    return dict(YAML(typ="safe").load(header))


@pytest.mark.parametrize(
    "button", ["Выполнено", "Отменить задачу"], ids=["done", "cancel"]
)
def test_pair_survives_rename_and_task_closure(tmp_path: Path, button: str) -> None:
    app = Scenario(tmp_path)
    question = app.message(MATERIAL)
    app.restart()
    assert not list(tmp_path.rglob("*.md"))
    app.click(question, "Создать оба")
    reply = app.messages[-1]
    source, task = pair(tmp_path)
    assert source.name not in reply.text and task.name not in reply.text
    assert "Заметка сохранена" in reply.text and "Задача сохранена" in reply.text
    original = source.read_bytes()
    source_id = UUID(str(properties(source)["id"]))
    info = properties(task)
    assert source_id != UUID(str(info["id"]))
    assert info["source_link"] == f"[[Inbox/{source.stem}]]"
    assert info["source_id"] == str(source_id)
    renamed = source.rename(tmp_path / "Источник.md")
    app.click(question, "Создать оба", query="again")
    app.message(MATERIAL)
    app.click(reply, button)
    if button == "Отменить задачу":
        app.click(app.messages[-1], "Подтвердить отмену")
    assert properties(task)["status"] == (
        "completed" if button == "Выполнено" else "cancelled"
    )
    assert properties(task)["source_id"] == str(source_id)
    assert pair(tmp_path) == (renamed, task)
    assert renamed.read_bytes() == original
    assert not app.tick("2026-10-06T12:00Z")


@pytest.mark.parametrize("stage", ["between", "after", "classification"])
def test_restart_completes_only_missing_publications(
    tmp_path: Path, stage: str
) -> None:
    from second_brain.knowledge import process
    from second_brain.task_versions import TaskSession
    from tests.integration.scenario import DB
    from tests.integration.test_task_knowledge_search import approve

    app = Scenario(tmp_path)
    if stage == "classification":
        approve(app, "#Текст")
    question = app.message(MATERIAL)
    link = os.link

    def interrupt(*args: Any, **kwargs: Any) -> None:
        if len(list(tmp_path.rglob("*.md"))) == 1:
            if stage == "after":
                link(*args, **kwargs)
            raise OSError("disk")
        link(*args, **kwargs)

    with patch("os.link", side_effect=interrupt):
        app.click(question, "Создать оба")
    warning = app.messages[-1].text
    assert "Заметка сохранена" in warning and "не подтвержден" in warning
    assert "Задача сохранена" not in warning
    before = {p: p.stat().st_ino for p in tmp_path.rglob("*.md")}
    assert len(before) == (2 if stage == "after" else 1)
    process(TaskSession(DB, tmp_path, app.bot.id, OWNER))
    assert all(p.stat().st_ino == inode for p, inode in before.items())
    app.restart()
    app.restart()
    source, task = pair(tmp_path)
    if stage == "classification":
        assert properties(source)["tags"] == ["Текст"]
    else:
        assert all(p.stat().st_ino == inode for p, inode in before.items())
    assert properties(task)["source_id"] == properties(source)["id"]
    assert (
        source.name not in app.messages[-1].text
        and task.name not in app.messages[-1].text
    )
    assert (
        "Заметка сохранена" in app.messages[-1].text
        and "Задача сохранена" in app.messages[-1].text
    )
    app.message(MATERIAL)
    app.click(question, "Создать оба", query="again")
    assert pair(tmp_path) == (source, task)
    original = source.read_bytes()
    (reminder,) = app.tick("2026-10-06T12:00Z")
    app.click(reminder, "Готово")
    assert properties(task)["status"] == "completed"
    assert properties(task)["source_id"] == properties(source)["id"]
    assert source.read_bytes() == original
    assert "Нет задач" in app.message("/tasks", 3).text


def test_source_changed_before_confirmation_stops_schedule(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    question = app.message(MATERIAL)
    link = os.link

    def change_source(*args: Any, **kwargs: Any) -> None:
        link(*args, **kwargs)
        if len(list(tmp_path.rglob("*.md"))) == 2:
            source, _ = pair(tmp_path)
            source.write_text("Новое содержимое")

    with patch("os.link", side_effect=change_source):
        app.click(question, "Создать оба")
    app.restart()
    assert all("Задача сохранена" not in msg.text for msg in app.messages)
    assert pair(tmp_path)[0].read_text() == "Новое содержимое"
    assert not app.tick("2026-10-06T12:00Z")


def test_identical_messages_have_independent_pairs(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    for message_id in (2, 3):
        choice = app.message(MATERIAL, message_id=message_id)
        app.click(choice, "Создать оба")
    documents = [properties(p) for p in tmp_path.rglob("*.md")]
    sources = {p["id"] for p in documents if "type" not in p}
    assert len({p["id"] for p in documents}) == len(documents) == 4
    assert len(sources) == 2
    assert {p["source_id"] for p in documents if "source_id" in p} == sources
    assert len(app.tick("2026-10-06T12:00Z")) == 2


def test_database_loss_after_source_preserves_pair(
    tmp_path: Path, database: psycopg.Connection[tuple[object, ...]]
) -> None:
    app = Scenario(tmp_path)
    question = app.message(MATERIAL)
    fsync = os.fsync

    def disconnect(fd: int) -> None:
        fsync(fd)
        if os.path.samestat(os.fstat(fd), (tmp_path / "Inbox").stat()):
            database.execute(
                "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
                "WHERE datname = 'recovery'"
            )

    with patch("os.fsync", disconnect):
        app.click(question, "Создать оба")
    (note,) = tmp_path.rglob("*.md")
    inode = note.stat().st_ino
    assert "Заметка сохранена" in app.messages[-1].text
    assert "не подтверждены" in app.messages[-1].text
    app.restart()
    source, task = pair(tmp_path)
    assert source.stat().st_ino == inode
    assert properties(task)["source_id"] == properties(source)["id"]
    assert len(app.tick("2026-10-06T12:00Z")) == 1


def test_task_objects_remain_one_instruction(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    text = "Купить хлеб и сладости"
    app.message(text)
    assert app.read()["body"] == text and app.read()["type"] == "task"


def test_date_with_unclear_intent_needs_choice(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    question = app.message("Завтра в 10 футбол")
    assert not list(tmp_path.rglob("*.md"))
    app.click(question, "Создать задачу")
    assert app.read()["due"] == "2026-10-06T10:00"


def test_cancel_both_and_restore_note(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.click(app.message(MATERIAL), "Создать оба")
    card = app.messages[-1]
    source, task = pair(tmp_path)
    original = source.read_bytes()
    app.restart()
    app.click(card, "Отменить всё")
    app.restart()
    app.click(card, "Отменить всё")
    assert not source.exists() and properties(task)["status"] == "cancelled"
    assert not app.tick("2026-10-06T12:00Z")
    app.click(app.messages[-1], "Восстановить")
    assert source.read_bytes() == original
