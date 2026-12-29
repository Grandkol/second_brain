from pathlib import Path
from uuid import uuid4

import pytest
from aiogram.methods import SendMessage
from aiogram.types import ForceReply

from tests.integration.scenario import Scenario, visible
from tests.test_capture import incoming

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def choose(
    app: Scenario, label: str, message: SendMessage | None = None
) -> SendMessage:
    app.click(message or app.messages[-1], label)
    return app.messages[-1]


def settings(app: Scenario) -> SendMessage:
    return choose(app, "Организация знаний", app.message("/settings", 1))


def answer(
    app: Scenario,
    text: str,
    message_id: int = 100,
    *,
    question: SendMessage | None = None,
) -> SendMessage:
    question = question or app.messages[-1]
    assert isinstance(question.reply_markup, ForceReply)
    prompt = incoming(
        message_id=app.ids[id(question)],
        text=question.text,
        **{"from": {"id": app.bot.id, "is_bot": True, "first_name": "Demo"}},
    ).message
    app.feed(incoming(text=text, message_id=message_id, reply_to_message=prompt))
    return app.messages[-1]


def test_approve_edited_dictionary_without_rewriting_history(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    old = tmp_path / "old.md"
    original = f"---\nid: {uuid4()}\n---\nFastAPI и Rust".encode()
    old.write_bytes(original)
    start = settings(app)
    for root in (
        "Разработка",
        "Искусственный интеллект",
        "Обучение",
        "Работа и бизнес",
        "Финансы",
        "Здоровье",
        "Личное",
        "Идеи",
    ):
        assert root in start.text
    choose(app, "Отложить")
    app.restart()
    choose(app, "Изменить", settings(app))
    assert "трёх" in answer(app, "Один/Два/Три/Четыре").text
    choose(app, "Изменить", settings(app))
    preview = answer(app, "Разработка/Языки/Rust, Обучение\n#Rust, #Python", 101)
    assert "Rust" in preview.text
    choose(app, "Принять")
    app.restart()
    assert "Rust" in settings(app).text
    assert "FastAPI" not in app.messages[-1].text
    choose(app, "Приостановить")
    app.restart()
    assert "Возобновить" in visible(settings(app))
    assert old.read_bytes() == original


def enable(app: Scenario) -> None:
    choose(app, "Принять", settings(app))


def test_background_updates_only_the_receipt_and_keeps_capture_undo(
    tmp_path: Path,
) -> None:
    from time import monotonic

    app = Scenario(tmp_path)
    enable(app)
    started = monotonic()
    receipt = app.message("/note FastAPI на Python и AI-агенты")
    assert app.attempted[id(receipt)] - started < 1 and "сохранена" in receipt.text
    assert "tags" not in app.read()
    count = len(app.messages)
    app.restart()
    assert len(app.messages) == count + 1 and app.edits == [app.ids[id(receipt)]]
    result = app.messages[-1]
    assert "Разработка → Backend" in result.text and "FastAPI" in result.text
    assert "Открыть заметку" in visible(result) and "Изменить" in visible(result)
    assert app.read()["categories"] == [
        "Разработка/Backend",
        "Искусственный интеллект/AI-агенты",
    ]
    assert app.read()["tags"] == ["Python", "FastAPI"]
    app.message("/note FastAPI на Python и AI-агенты")
    app.restart()
    assert len(app.messages) == count + 1
    assert "корзине" in choose(app, "Отменить", result).text
    assert not list(tmp_path.rglob("*.md"))


def test_manual_labels_win_and_undo_removes_only_automatic_additions(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    enable(app)
    app.message("/note FastAPI на Python")
    app.restart()
    original = app.messages[-1]
    question = choose(app, "Изменить")
    assert "#FastAPI" in question.text
    preview = answer(app, "Разработка/Backend, Обучение\n#Ручной, #Python")
    assert "FastAPI" in preview.text and "Ручной" in preview.text
    updated = choose(app, "Сохранить разметку")
    assert app.read()["tags"] == ["Ручной", "Python"]
    assert app.read()["categories"] == ["Разработка/Backend", "Обучение"]
    assert "устарело" in choose(app, "Отменить разметку", original).text
    app.restart()
    choose(app, "Отменить разметку", updated)
    assert app.read()["categories"] == ["Обучение"]
    assert app.read()["tags"] == ["Ручной"]
    (path,) = tmp_path.rglob("*.md")
    path.write_text(path.read_text() + " о FastAPI и Python")
    before = path.read_bytes()
    app.restart()
    choose(app, "Отменить разметку", updated)
    assert path.read_bytes() == before


def test_uneditable_receipt_and_private_search_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from aiogram import Bot
    from aiogram.methods import EditMessageText

    from tests.test_capture import OWNER

    app = Scenario(tmp_path)
    enable(app)
    app.message("/save_private", 3)
    app.message("/note Секретмаркер FastAPI", 4)
    previous = len(app.messages)
    normal = app.exchange
    attempted = []

    async def unavailable(bot: Bot, method: object, **kwargs: object) -> object:
        if isinstance(method, EditMessageText):
            attempted.append(method.text or "")
            raise OSError
        return await normal(bot, method, **kwargs)

    monkeypatch.setattr(app, "exchange", unavailable)
    app.restart()
    app.restart()
    assert len(attempted) == 1 and "🔒" in attempted[0]
    assert len(app.messages) == previous and "Секретмаркер" not in caplog.text
    result = app.message("/private Секретмаркер", 5)
    card = choose(app, "Разметка", result)
    assert "🔒" in card.text and "FastAPI" in card.text
    app.click(card, "Отменить разметку", sender=OWNER + 1)
    app.click(card, "Отменить разметку", group=True)
    assert app.read()["tags"] == ["FastAPI"]
    (path,) = tmp_path.rglob("*.md")
    path.write_text(
        path.read_text().replace("private: true", "private: false") + " новая версия"
    )
    assert "устарело" in choose(app, "Отменить разметку", card).text
    current = choose(app, "Разметка", app.message("/search Секретмаркер", 6))
    choose(app, "Отменить разметку", current)
    assert not app.read().get("tags")
    assert "новая версия" in str(app.read()["body"])


def test_explicit_run_on_old_obsidian_note_after_pause(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    old = tmp_path / "old.md"
    old.write_text(f"---\nid: {uuid4()}\n---\nАрхитектура FastAPI")
    enable(app)
    choose(app, "Приостановить")
    old.write_text(old.read_text() + " на Python")
    before = old.read_bytes()
    app.restart()
    choose(app, "Возобновить", settings(app))
    app.restart()
    assert old.read_bytes() == before
    card = choose(app, "Разметка", app.message("/search Архитектура"))
    choose(app, "Классифицировать", card)
    assert app.read()["tags"] == ["Python", "FastAPI"]


def test_obsidian_comments_and_manual_removal_survive_sync(tmp_path: Path) -> None:
    from shutil import copyfile

    vault = tmp_path / "vault"
    vault.mkdir()
    app = Scenario(vault)
    enable(app)
    before = len(app.messages)
    peer = tmp_path / "desktop.md"
    path = vault / "draft.md"
    identifier = uuid4()
    body = "FastAPI  \r\n\r\n![[photo.png]]  \r\n"
    peer.write_bytes(
        (
            f"---\r\nid: {identifier}\r\ntags: manual  # tag\r\ncategories:\r\n  - Design # item\r\n  # details\r\n  - Notes\r\ncustom:   'Keep' # other\r\n---\r\n"
            + body
        ).encode("utf-8-sig")
    )
    copyfile(peer, path)
    app.restart()
    assert len(app.messages) == before
    assert app.read()["tags"] == ["manual", "FastAPI"]
    assert app.read()["categories"] == ["Design", "Notes", "Разработка/Backend"]
    raw = path.read_bytes().decode("utf-8-sig")
    assert "# tag" in raw and "# item" in raw and "# details" in raw
    assert raw.endswith("custom:   'Keep' # other\r\n---\r\n" + body)
    copyfile(peer, path)
    app.restart()
    path = path.rename(vault / "renamed.md")
    path.write_bytes(path.read_bytes() + b"\r\nPython FastAPI")
    app.restart()
    assert app.read()["tags"] == ["manual", "Python"]
    assert app.read()["categories"] == ["Design", "Notes"]


def test_recover_after_exchange_and_reject_unsafe_targets(tmp_path: Path) -> None:
    from tests.disk import fail_directory_sync

    vault = tmp_path / "vault"
    vault.mkdir()
    app = Scenario(vault)
    enable(app)
    receipt = app.message("/note FastAPI")
    (path,) = vault.rglob("*.md")
    duplicate = f"---\nid: {uuid4()}\n---\nFastAPI"
    broken = {
        "dupe.md": duplicate,
        "dupe2.md": duplicate,
        "broken.md": f"---\nid: {uuid4()}\ntags: [\n---\nPython",
        "invalid.md": f"---\nid: {uuid4()}\ntags: 5\n---\nPython",
        "conflict.md": f"---\nid: {uuid4()}\n---\nPython",
        "conflict.sync-conflict-20260101.md": "Python",
        "ambiguous.md": f"---\nid: {uuid4()}\nsource_id: {uuid4()}\n---\nPython",
    }
    for name, value in broken.items():
        (vault / name).write_text(value)
    outside = tmp_path / "outside.md"
    outside.write_text(f"---\nid: {uuid4()}\n---\nPython")
    (vault / "link.md").symlink_to(outside)
    with fail_directory_sync(path.parent, OSError()):
        app.restart()
    assert "tags:" in path.read_text()
    published = path.read_bytes()
    app.restart()
    app.restart()
    assert app.edits == [app.ids[id(receipt)]]
    assert path.read_bytes() == published
    assert "Отменить разметку" in visible(app.messages[-1])
    assert "tags:" not in outside.read_text()
    for name, value in broken.items():
        assert (vault / name).read_text() == value
    choose(app, "Отменить разметку")
    assert path.read_text().count("FastAPI") == 1


def test_ambiguous_names_and_uncertain_mentions_need_review(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    choose(app, "Изменить", settings(app))
    answer(
        app,
        "Разработка/Исследования, Обучение/Исследования, Разработка/Backend\n#FastAPI, #Python, #C",
    )
    choose(app, "Принять")
    app.message("/note Исследования не про Python. Возможно FastAPI? #Новый C++ C#")
    (path,) = tmp_path.rglob("*.md")
    original = path.read_bytes()
    app.restart()
    assert path.read_bytes() == original
    assert "предложени" in app.messages[-1].text.lower()


def test_privacy_change_while_staging_invalidates_action(tmp_path: Path) -> None:
    import os
    import stat
    from unittest.mock import patch

    app = Scenario(tmp_path)
    enable(app)
    app.message("/note FastAPI")
    app.restart()
    receipt = app.messages[-1]
    (path,) = tmp_path.rglob("*.md")
    before = path.read_bytes()
    sync = os.fsync

    def close(folder: int) -> None:
        if stat.S_ISREG(os.fstat(folder).st_mode):
            (path.parent / ".private").touch()
        sync(folder)

    with patch("os.fsync", close):
        response = choose(app, "Отменить разметку", receipt)
    assert path.read_bytes() == before
    assert "устарело" in response.text
    app.restart()
    assert path.read_bytes() == before
    assert "🔒" in choose(app, "Разметка", app.message("/private FastAPI", 9)).text


def test_markdown_without_database_history_remains_searchable_and_read_only(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_search import record

    note = record(
        tmp_path / "restored.md", "FastAPI", "categories: [Обучение]\ntags: [manual]\n"
    )
    app = Scenario(tmp_path)
    assert "restored" in app.message("/search manual", 1).text
    note.write_text(note.read_text() + " на Python")
    before = note.read_bytes()
    app.message("/note FastAPI", 2)
    app.restart()
    assert note.read_bytes() == before
    (new,) = (tmp_path / "Inbox").rglob("*.md")
    assert "tags:" not in new.read_text()
    assert "Принять" in visible(settings(app))


def test_save_private_answer_stays_closed_on_redelivery(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    question = choose(app, "Изменить", settings(app))
    prompt = incoming(
        message_id=app.ids[id(question)],
        text=question.text,
        **{"from": {"id": app.bot.id, "is_bot": True, "first_name": "Demo"}},
    ).message
    app.message("/save_private", 10)
    event = incoming(text="#ЛичныйМаркер", message_id=11, reply_to_message=prompt)
    app.feed(event)
    assert "🔒" in app.messages[-1].text
    app.restart()
    app.feed(event)
    assert "ЛичныйМаркер" not in visible(app.messages[-1])
    assert not list(tmp_path.rglob("*.md"))
    assert "🔒" not in app.message("/note Открытая", 12).text


@pytest.mark.parametrize(
    "command",
    ["/private_on", "/note Текст", "Идея записать"],
    ids=["privacy", "note", "quote"],
)
def test_prompt_only_claims_bound_answers(tmp_path: Path, command: str) -> None:
    app = Scenario(tmp_path)
    question = choose(app, "Изменить", settings(app))
    if command.startswith("/"):
        response = answer(app, command)
    else:
        quote = incoming(message_id=55, text=question.text).message
        app.feed(incoming(text=command, message_id=56, reply_to_message=quote))
        response = app.messages[-1]
    if command == "/private_on":
        assert "Приватный режим включён" in response.text
        assert "🔒" in app.message("/note Пример", 101).text
    else:
        assert "Заметка сохранена" in response.text
        assert app.read()["body"] == command.removeprefix("/note ")


def test_interrupted_publication_preserves_later_owner_changes(tmp_path: Path) -> None:
    from tests.disk import fail_directory_sync

    app = Scenario(tmp_path)
    enable(app)
    app.message("/note FastAPI на Python")
    (note,) = tmp_path.rglob("*.md")
    with fail_directory_sync(note.parent, OSError()):
        app.restart()
    assert app.read()["tags"] == ["Python", "FastAPI"]
    note.write_text(note.read_text().replace('"Python", ', '"Вручную", '))
    edited = note.read_bytes()
    app.restart()
    app.restart()
    assert note.read_bytes() == edited
    card = choose(app, "Разметка", app.message("/search FastAPI", 8))
    preview = choose(app, "Отменить разметку", card)
    assert "FastAPI" in preview.text and note.read_bytes() == edited
    choose(app, "Подтвердить отмену", preview)
    assert app.read()["tags"] == ["Вручную"]
    note.write_text(note.read_text() + " Python")
    app.restart()
    assert app.read()["tags"] == ["Вручную"]
