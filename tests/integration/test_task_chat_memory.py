"""Owner control of chat memory, provenance and retention."""

from pathlib import Path

import psycopg
import pytest

from tests.integration.scenario import Scenario, visible

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def test_memory_keeps_explicit_facts_and_confirms_observations(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("В этом ответе будь краток", 1)
    assert "короткие ответы" not in app.message("/memory", 2).text
    app.message("В этом ответе будь краток", 3)
    suggestion = app.message("Что ты помнишь обо мне?", 4)
    assert "Наблюдение" in suggestion.text
    assert "Учтено" not in app.message("Объясни базилик", 5).text
    app.click(app.message("/memory", 18), "Подтвердить 1")
    app.message("Я предпочитаю Linux", 6)
    app.message("/new", 7)
    app.restart()
    profile = app.message("/memory", 8)
    assert "Linux" in profile.text and "06.10.2026" in profile.text
    assert "Реплика 1" in visible(profile) and "Исправить 2" in visible(profile)
    app.click(profile, "Реплика 2")
    assert "Я предпочитаю Linux" in app.messages[-1].text
    app.message("Теперь я перешёл на Mac", 9)
    profile = app.message("/memory", 10)
    assert "Mac" in profile.text and "Linux" not in profile.text
    assert "короткие ответы" in app.message("Объясни базилик", 11).text
    app.click(app.message("/memory", 12), "Отключить на этот диалог")
    assert "короткие ответы" not in app.message("Объясни базилик", 13).text
    app.message("/new", 14)
    assert "короткие ответы" in app.message("Объясни базилик", 15).text
    app.message("/private_on", 16)
    assert "Mac" not in app.message("/memory", 17).text
    assert not list(tmp_path.rglob("*.md"))


def test_category_grants_do_not_open_other_facts_or_restore_an_old_approval(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from tests.integration.test_task_chat import ChatWire

    wire = ChatWire()
    app = Scenario(tmp_path, provider=wire.provider("0.11"))
    app.message("/ai чат вкл", 1)
    app.message("Я предпочитаю Python", 2)
    app.message("Я предпочитаю Linux", 3)
    app.message("Запомни здоровье Мята", 4)
    assert "секрет" in app.message("Запомни ключ API Нектар", 5).text
    app.message("/new", 6)
    question = "Посоветуй язык программирования"
    app.click(app.message(question, 7), "Продолжить")
    assert "Python" not in str(wire.payload())
    panel = app.message("/memory", 8)
    assert "Нектар" not in panel.text
    for category in (
        "Здоровье",
        "Стиль общения",
        "Профессия и интересы",
        "Финансы",
        "Проекты",
        "Личная жизнь",
    ):
        assert "Разрешить · " + category in visible(panel)
    app.click(panel, "Разрешить · Технологии")
    approved = app.message(question, 9)
    app.click(approved, "Продолжить")
    assert "Python" in str(wire.payload())
    assert all(
        t not in str(wire.bodies) + caplog.text for t in ("Мята", "Нектар", "Linux")
    )
    stale = app.message(question, 10)
    app.click(app.message("/memory", 11), "Закрыть · Технологии")
    app.click(app.message("/memory", 12), "Разрешить · Технологии")
    app.click(stale, "Продолжить")
    assert len(wire.bodies) == 2
    assert "рассеянный" not in app.message("/chats", 13).text
    assert not list(tmp_path.rglob("*.md"))


def test_forgetting_a_preference_or_conversation_keeps_manual_originals(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_search import record

    record(tmp_path / "Article.md", "Python для лаборатории.")
    app = Scenario(tmp_path)
    app.message("Я предпочитаю Python", 1)
    assert "Python" in app.message("/memory", 2).text
    app.message("Забудь, что я предпочитаю Python", 3)
    assert "Python" not in app.message("/memory", 4).text
    assert "лаборатории" in app.message("/ask Python", 5).text
    app.message("/new", 6)
    app.message("Что мы решили про мастерскую?", 7)
    app.message("Подтверждаю SQLite для мастерской.", 8)
    app.message("/new", 9)
    assert "SQLite" in app.message("Что мы решили про мастерскую?", 10).text
    app.click(app.message("/chats", 11), "Забыть 2")
    app.restart()
    assert "SQLite" not in app.message("Что мы решили про мастерскую?", 12).text
    listing = app.message("/chats", 13)
    assert "Не используется" in listing.text
    app.click(listing, "Просмотреть 2")
    assert "SQLite" in app.messages[-1].text
    app.click(app.message("/search SQLite", 14), "Диалоги")
    assert "SQLite" not in app.messages[-1].text
    app.click(app.message("/chats", 15), "Вернуть 2")
    assert "SQLite" in app.message("Что мы решили про мастерскую?", 16).text
    assert len(list(tmp_path.rglob("*.md"))) == 1


def test_forget_topic_requires_a_review_and_ignores_changed_sources(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_search import record

    article = record(tmp_path / "Хранилище.md", "Для мастерской я выбрал PostgreSQL.")
    changed = record(tmp_path / "Проект.md", "План для мастерской.")
    app = Scenario(tmp_path)
    app.message("Что мы решили про мастерскую?", 1)
    app.message("Подтверждаю SQLite для мастерской.", 2)
    request = "Забудь всё про мастерскую"
    preview = app.message(request, 3)
    assert (
        "Хранилище" in preview.text
        and "SQLite" in preview.text
        and "Проект" in preview.text
    )
    app.click(preview, "Отмена")
    assert "SQLite" in app.message("Что мы решили про мастерскую?", 4).text
    preview = app.message(request, 5)
    changed.write_text(changed.read_text() + " Вентиляция.")
    app.click(preview, "Исключить выбранные")
    assert "пропущено" in app.messages[-1].text
    app.restart()
    assert "SQLite" not in app.message("Что мы решили про мастерскую?", 6).text
    assert "PostgreSQL" not in app.message("/ask PostgreSQL", 7).text
    assert "Вентиляция" in app.message("/ask Вентиляция", 8).text
    assert "PostgreSQL" in app.message("/search PostgreSQL", 9).text
    assert article.is_file()


def test_deletion_and_forgetting_survive_restoring_a_stale_snapshot(
    tmp_path: Path,
    database: "psycopg.Connection[tuple[object,...]]",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.integration.test_task_chat import ChatWire
    from tests.integration.test_task_search import record

    wire = ChatWire()
    vault = tmp_path / "Vault"
    vault.mkdir()
    journal = tmp_path / "policy"
    monkeypatch.setenv("CHAT_RESTRICTIONS_DIR", str(journal))
    independent = record(vault / "Травы.md", "Салат.")
    app = Scenario(vault, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    app.message("Я предпочитаю Linux", 2)
    app.message("/new", 3)
    app.message("Объясни Эстрагон", 4)
    app.message("/new", 5)
    app.message("Я предпочитаю Rust", 6)
    database.execute("CREATE DATABASE snapshot_chat TEMPLATE recovery")
    try:
        app.click(app.message("/chats", 7), "Удалить 2")
        preview = app.messages[-1]
        assert all(w in preview.text for w in ("Telegram", "провайдер", "резервные"))
        app.click(preview, "Отмена")
        assert "Эстрагон" in app.message("/chats", 8).text
        app.click(app.messages[-1], "Удалить 2")
        app.click(app.messages[-1], "Подтвердить удаление")
        app.message("Забудь этот разговор", 9)
        assert "Эстрагон" not in app.message("/chats", 10).text
        assert "Rust" not in app.message("/memory", 11).text
        assert "$0,10" in app.message("/budget", 12).text
        assert independent.is_file()
        database.execute("DROP DATABASE recovery")
        database.execute("CREATE DATABASE recovery TEMPLATE snapshot_chat")
        app.restart()
        assert "Эстрагон" not in app.message("/chats", 13).text
        profile = app.message("/memory", 14)
        assert "Linux" in profile.text and "Rust" not in profile.text
        monkeypatch.setenv("CHAT_RESTRICTIONS_DIR", str(tmp_path / "missing"))
        database.execute("DROP DATABASE recovery")
        database.execute("CREATE DATABASE recovery TEMPLATE snapshot_chat")
        app.restart()
        paused = app.message("/memory", 15)
        assert (
            "сверк" in paused.text
            and "Linux" not in paused.text
            and "Rust" not in paused.text
        )
        assert "Эстрагон" not in app.message("/chats", 16).text
        app.message("Посоветуй язык программирования", 17)
        assert len(wire.bodies) == 1
        assert "Салат" in app.message("/search Салат", 18).text
    finally:
        database.execute("DROP DATABASE snapshot_chat")


def test_temporary_voice_and_replies_never_reach_a_snapshot_or_replay(
    tmp_path: Path,
) -> None:
    from datetime import timedelta
    from io import BytesIO
    from unittest.mock import patch

    from aiogram import Bot
    from psycopg import sql

    from second_brain.voice import Speech
    from tests.integration.scenario import DB
    from tests.integration.test_task_chat import ChatWire
    from tests.integration.test_task_voice import AUDIO, speak

    wire = ChatWire()
    vault = tmp_path / "server"
    vault.mkdir()
    spool = tmp_path / "spool"
    app = Scenario(
        vault,
        speech=Speech(spool, lambda _: "Объясни Эстрагон"),
        provider=wire.provider(),
    )
    app.message("/ai чат вкл", 1)
    app.message("/ask Тыква", 2)
    intro = app.message("Не запоминай этот разговор", 3)
    assert "🔒" in intro.text and "модел" in intro.text and "30 минут" in intro.text
    with patch.object(Bot, "download", return_value=BytesIO(AUDIO)):
        speak(app, 4)
        assert "рассеянный" in app.messages[-1].text
        follow = app.message("А почему?", 5)
        assert "Эстрагон" in follow.text
        app.click(follow, "Завершить")
        app.restart()
        speak(app, 4)
    app.message("/temporary", 6)
    app.message("/ask\nОбъясни Можжевельник", 7)
    app.now += timedelta(minutes=30)
    assert "Можжевельник" not in app.message("/chats", 8).text
    app.message("/private_on", 9)
    app.message("/temporary", 10)
    assert "🔒" in app.message("Объясни Аквилегия", 11).text
    assert "Аквилегия" in app.message("А почему?", 12).text
    app.restart()
    assert "Аквилегия" not in app.message("/chats", 13).text
    app.message("/private_off", 14)
    listing = app.message("/chats", 15)
    assert "Тыква" in listing.text
    assert len(wire.bodies) == 2 and "Аквилегия" not in str(wire.bodies)
    app.click(app.message("/search Эстрагон", 16), "Диалоги")
    assert "Эстрагон" not in app.messages[-1].text
    assert "$0,20" in app.message("/budget", 17).text
    assert not list(spool.iterdir()) and not list(vault.rglob("*.md"))
    with psycopg.connect(DB) as db:
        for (table,) in db.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname='public'"
        ):
            data = db.execute(
                sql.SQL("SELECT to_json(t)::text FROM {} t").format(
                    sql.Identifier(table)
                )
            )
            assert not any(
                word in row
                for (row,) in data
                for word in (
                    "Эстрагон",
                    "Можжевельник",
                    "Аквилегия",
                    "рассеянный",
                    "voice-file",
                )
            )


def test_disabling_memory_discards_late_personalized_answer(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from tests.integration.test_task_chat import Slow

    wire = Slow()
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    app.message("Я предпочитаю Python", 2)
    app.click(app.message("/memory", 3), "Разрешить · Технологии")
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(app.message, "Посоветуй язык программирования", 4)
        assert wire.started.wait(5)
        try:
            assert "Python" in str(wire.payload())
            app.click(app.message("/memory", 5), "Отключить на этот диалог")
            app.click(app.message("/memory", 6), "Включить на этот диалог")
        finally:
            wire.release.set()
        future.result()
    assert all("рассеянный" not in msg.text for msg in app.messages)
    assert "$0,10" in app.message("/budget", 7).text


def test_reinstatement_is_explicit_and_deletion_clears_dependent_answers(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    app.message("Я предпочитаю Python", 1)
    app.click(app.message("/memory", 2), "Забыть 1")
    app.restart()
    assert "Python" not in app.message("/memory", 3).text
    app.message("Верни предпочтение Python", 4)
    assert "Python" in app.message("/memory", 5).text
    app.message("/new", 6)
    app.message("Что мы решили про мастерскую?", 7)
    app.message("Подтверждаю SQLite для мастерской.", 8)
    app.message("/new", 9)
    assert "SQLite" in app.message("Что мы решили про мастерскую?", 10).text
    app.click(app.message("/chats", 11), "Продолжить 2")
    preview = app.message("Удали этот разговор", 12)
    assert "мастерскую" in preview.text and "провайдер" in preview.text
    app.click(preview, "Подтвердить удаление")
    app.restart()
    assert "SQLite" not in app.message("Что мы решили про мастерскую?", 13).text
    assert "Python" in app.message("/memory", 14).text
    assert not list(tmp_path.rglob("*.md"))


def test_temporary_followups_respect_reply_privacy_and_expiry(tmp_path: Path) -> None:
    from datetime import timedelta

    from tests.integration.test_task_chat import ChatWire
    from tests.integration.test_task_search import answer, record

    wire = ChatWire()
    record(tmp_path / "Условия.md", "Розмарин растёт у окна.")
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    app.message("/temporary", 2)
    app.message("/save_private", 3)
    locked = app.message("Объясни мирт", 4)
    app.feed(answer(app, locked, "Как лучше его поливать?", 5))
    assert "🔒" in app.messages[-1].text and not wire.bodies
    assert "у окна" in app.message("Посоветуй розмарин", 6).text
    app.message("Объясни подробнее", 7)
    assert "розмарин" in str(wire.payload())
    app.now += timedelta(minutes=30)
    app.message("/chats", 8)
    app.message("Объясни подробнее", 9)
    assert "розмарин" not in str(wire.payload())
    assert len(wire.bodies) == 3


def test_manual_history_can_page_through_a_forgotten_conversation(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    app.message("/ask Старейшая реплика", 1)
    for i in range(2, 12):
        app.message(f"/ask Цветок {i}", i)
    app.message("Забудь этот разговор", 12)
    listing = app.message("/chats", 13)
    app.click(listing, "Просмотреть")
    preview = app.messages[-1]
    assert "Цветок 11" in preview.text
    for _ in range(11):
        if "Старейшая реплика" in preview.text:
            break
        app.click(preview, "Ранее")
        preview = app.messages[-1]
    assert "Старейшая реплика" in preview.text
    assert "Не используется" in app.message("/chats", 14).text


def test_credential_markers_are_filtered_before_history_and_memory(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_chat import ChatWire

    wire = ChatWire()
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    response = app.message("Объясни token=DEMO_VALUE", 2)
    preference = app.message("Запомни технологии access_token=DEMO_VALUE", 3)
    app.restart()
    assert not wire.bodies
    assert "секрет" in response.text and "секрет" in preference.text
    assert (
        "DEMO_VALUE"
        not in app.message("/memory", 4).text + app.message("/chats", 5).text
    )


def test_temporary_followups_recheck_every_ancestor(tmp_path: Path) -> None:
    from tests.integration.test_task_chat import ChatWire
    from tests.integration.test_task_search import answer, record

    wire = ChatWire()
    record(tmp_path / "Условия.md", "Розмарин растёт у окна.")
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    app.message("/temporary", 2)
    first = app.message("Посоветуй розмарин", 3)
    app.message("Объясни подробнее", 4)
    assert "розмарин" in str(wire.payload())
    (tmp_path / ".private").touch()
    app.message("Объясни подробнее", 5)
    app.feed(answer(app, first, "Объясни уход", 6))
    assert len(wire.bodies) == 2


def test_quoted_orders_do_not_change_memory(tmp_path: Path) -> None:
    from tests.test_capture import incoming

    app = Scenario(tmp_path)
    app.message("Я предпочитаю Linux", 1)
    for i, quote in enumerate(("Забудь этот разговор", "Я предпочитаю Mac"), 2):
        app.feed(
            incoming(
                text=quote,
                message_id=i,
                entities=[{"type": "blockquote", "offset": 0, "length": len(quote)}],
            )
        )
    assert "Linux" in app.message("/memory", 4).text
    assert "Не используется" not in app.message("/chats", 5).text


def test_restoring_a_database_without_any_chat_history_requires_journal_match(
    tmp_path: Path,
    database: "psycopg.Connection[tuple[object,...]]",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.integration.test_task_search import record

    vault = tmp_path / "Vault"
    vault.mkdir()
    monkeypatch.setenv("CHAT_RESTRICTIONS_DIR", str(tmp_path / "journal"))
    record(vault / "Проект.md", "План для мастерской.")
    database.execute("CREATE DATABASE before_chat TEMPLATE recovery")
    try:
        app = Scenario(vault)
        app.click(app.message("Забудь всё про мастерскую", 1), "Исключить выбранные")
        assert "План" not in app.message("/ask мастерской", 2).text
        database.execute("DROP DATABASE recovery")
        database.execute("CREATE DATABASE recovery TEMPLATE before_chat")
        app.restart()
        assert "сверк" in app.message("/memory", 3).text
        assert "План" not in app.message("/ask мастерской", 4).text
        assert "План" in app.message("/search мастерской", 5).text
    finally:
        database.execute("DROP DATABASE before_chat")


def test_closing_a_parent_note_blocks_reply_preferences(tmp_path: Path) -> None:
    from tests.integration.test_task_chat import ChatWire
    from tests.integration.test_task_search import answer, record

    wire = ChatWire()
    record(tmp_path / "Код.md", "Орхидея для проекта.")
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    source = app.message("/ask Орхидея", 2)
    assert "Орхидея" in source.text
    app.feed(answer(app, source, "Я предпочитаю Python", 3))
    app.click(app.message("/memory", 4), "Разрешить · Технологии")
    app.message("/new", 5)
    app.message("Посоветуй язык программирования", 6)
    assert "Python" in str(wire.payload())
    (tmp_path / ".private").touch()
    app.message("Посоветуй язык программирования", 7)
    assert "Python" not in str(wire.payload())
    assert "Python" not in app.message("/memory", 8).text


def test_brief_request_changes_only_the_next_answer(tmp_path: Path) -> None:
    from tests.integration.test_task_chat import ChatWire

    wire = ChatWire()
    wire.reply = {"answer": "Ароматная трава. " * 20 + "Последняя фраза."}
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    app.message("В этом ответе будь краток", 2)
    app.message("/search розмарин", 3)
    brief = app.message("Объясни базилик", 4)
    assert "Ароматная трава" in brief.text and "Последняя фраза." not in brief.text
    app.click(brief, "Подробнее")
    assert "Последняя фраза." in app.messages[-1].text
    assert "Последняя фраза." in app.message("Объясни укроп", 5).text
    assert "короткие ответы" not in app.message("/memory", 6).text
