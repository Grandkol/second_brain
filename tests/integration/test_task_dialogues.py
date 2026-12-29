"""Owner-facing text, voice, privacy and conversation switching."""

from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pytest
from aiogram import Bot

from second_brain.voice import Speech
from tests.integration.scenario import Scenario
from tests.integration.test_task_chat import ChatWire
from tests.integration.test_task_mixed import MIXED, documents
from tests.integration.test_task_search import answer
from tests.integration.test_task_voice import AUDIO, speak

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def test_question_lookup_and_commands_preserve_capture_routes(tmp_path: Path) -> None:
    wire = ChatWire()
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    assert "Объяснение AI" in app.message("Объясни базилик", 2).text
    assert "ответа нет" in app.message("Что мы решили про базилик?", 3).text
    assert not documents(tmp_path)
    assert "Заметка" in app.message("Идея про базилик", 4).text
    app.restart()
    assert "Найдена заметка" in app.message("Найди базилик", 5).text
    prompt = app.message("/search", 6)
    app.feed(answer(app, prompt, "/note Почему?", 7))
    assert "Почему?" in documents(tmp_path)
    when = app.message("/task Позвонить завтра в 10 или 11", 8)
    app.feed(answer(app, when, "завтра в 15:00", 9))
    assert "15:00" in app.messages[-1].text
    assert "Задача" in app.message("Завтра проверить рассаду", 10).text
    assert "Связь" in app.message(MIXED, 11).text
    assert len(documents(tmp_path)) == 4 and len(wire.bodies) == 1


def test_ambiguous_request_waits_for_one_durable_choice(tmp_path: Path) -> None:
    wire = ChatWire()
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    app.message("/save_private", 2)
    ambiguous = "Базилик или укроп?"
    prompt = app.message(ambiguous, 3)
    app.restart()
    assert not wire.bodies and not documents(tmp_path)
    app.click(prompt, "Спросить")
    assert "🔒" in app.messages[-1].text
    app.click(prompt, "Сохранить")
    app.message(ambiguous, 3)
    assert not documents(tmp_path) and not wire.bodies
    prompt = app.message(ambiguous, 4)
    app.message("/save_private", 5)
    app.click(prompt, "Сохранить")
    assert "private" not in app.read() and app.read()["body"] == ambiguous
    assert "🔒" in app.message("Объясни базилик", 6).text
    assert not wire.bodies


def test_spoken_questions_and_one_correction_share_a_text_conversation(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    spool = tmp_path / "spool"
    phrases = iter(["Объясни базилик", "А почему?", "Объясни [неразборчиво]"])
    wire = ChatWire()
    app = Scenario(
        vault, provider=wire.provider(), speech=Speech(spool, lambda _: next(phrases))
    )
    app.message("/ai чат вкл", 1)
    with patch.object(Bot, "download", side_effect=lambda *a, **k: BytesIO(AUDIO)):
        speak(app, 2)
        assert "Принял голосовое" in app.messages[1].text
        assert "рассеянный" in app.messages[-1].text
        assert app.ids[id(app.messages[1])] == app.ids[id(app.messages[-1])]
        assert "Объяснение AI" in app.message("Объясни подробнее", 3).text
        assert "базилик" in str(wire.payload())
        speak(app, 4)
        assert "Объяснение AI" in app.messages[-1].text
        assert "базилик" in str(wire.payload())
        speak(app, 5)
        correction = app.messages[-1]
        assert "неразборчиво" in correction.text and len(wire.bodies) == 3
        fixed = answer(app, correction, "Объясни укроп", 6)
        app.feed(fixed)
        app.restart()
        app.feed(fixed)
        app.feed(answer(app, correction, "Объясни мяту", 7))
    assert len(wire.bodies) == 4 and wire.payload()["question"] == "Объясни укроп"
    assert all(
        x not in str(wire.bodies)
        for x in ("неразборчиво", "synthetic Ogg", "voice-file")
    )
    assert (
        not list(spool.iterdir())
        and not list(vault.rglob("*.ogg"))
        and not documents(vault)
    )
    assert not app.tick("2026-10-06T01:00+03:00")


def test_menu_history_switches_by_identity_and_confirms_deletion(
    tmp_path: Path,
) -> None:
    from aiogram.types import User

    app = Scenario(tmp_path)
    me = User(id=app.bot.id, is_bot=True, first_name="Demo")
    with patch.object(app.bot, "me", return_value=me):
        menu = app.message("/menu", 1)
    app.click(menu, "Спросить AI")
    app.feed(answer(app, app.messages[-1], "Ромашка", 2))
    app.click(menu, "Диалоги")
    listing = app.messages[-1]
    assert "Ромашка" in listing.text
    app.click(listing, "Переименовать")
    app.feed(answer(app, app.messages[-1], "Аптекарский огород", 3))
    app.click(app.message("/chats", 4), "Закрепить")
    assert "Новый диалог" in app.message("/new", 5).text
    app.message("/ask Тыква", 6)
    app.restart()
    listing = app.message("/chats", 7)
    assert listing.text.index("📌 Аптекарский огород") < listing.text.index("Тыква")
    assert "06.10.2026" in listing.text
    app.click(listing, "Продолжить 1")
    assert "Ромашка" in app.messages[-1].text
    app.restart()
    app.message("/ask Календула", 8)
    listing = app.message("/chats", 9)
    app.click(listing, "Удалить 1")
    confirm = app.messages[-1]
    assert "Аптекарский огород" in confirm.text
    app.message("/ask Зверобой", 10)
    app.click(confirm, "Подтвердить удаление")
    assert "Аптекарский огород" in app.message("/chats", 11).text
    app.click(app.messages[-1], "Удалить 1")
    app.click(app.messages[-1], "Подтвердить удаление")
    app.restart()
    app.message("/ask Календула", 8)
    listing = app.message("/chats", 12)
    assert "Аптекарский огород" not in listing.text and "Календула" not in listing.text
    assert "Тыква" in listing.text and not documents(tmp_path)


def test_parallel_turns_and_bound_replies_stay_in_original_history(
    tmp_path: Path,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from tests.integration.test_task_chat import Slow

    wire = Slow()
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(app.message, "Объясни базилик", 2)
        assert wire.started.wait(5)
        try:
            progress = app.messages[-1]
            app.message("/new", 3)
            app.message("/ask Тыква", 4)
        finally:
            wire.release.set()
        job.result()
    assert app.ids[id(progress)] == app.ids[id(app.messages[-1])]
    assert "Вопрос · Тыква" in app.message("/chats", 5).text
    app.feed(answer(app, progress, "Объясни подробнее", 6))
    assert "Объясни базилик" in app.messages[-1].text
    assert len(wire.bodies) == 2
    app.restart()
    listing = app.message("/chats", 7)
    assert "Вопрос · Объясни подробнее" in listing.text
    app.click(listing, "Продолжить 2")
    app.click(app.messages[-1], "Предыдущая реплика")
    assert "Вопрос · Объясни базилик" in app.messages[-1].text
    assert not documents(tmp_path)


def test_one_shot_voice_and_private_followups_never_enter_open_history(
    tmp_path: Path,
) -> None:
    from aiogram.types import User

    vault = tmp_path / "server"
    vault.mkdir()
    wire = ChatWire()
    app = Scenario(
        vault,
        provider=wire.provider(),
        speech=Speech(tmp_path / "spool", lambda _: "Объясни мирт"),
    )
    app.message("/ai чат вкл", 1)
    app.message("Объясни базилик", 2)
    app.message("/save_private", 3)
    app.message("/search розмарин", 4)
    with patch.object(
        app.bot, "me", return_value=User(id=app.bot.id, is_bot=True, first_name="Demo")
    ):
        app.message("/menu", 5)
    app.message("/ask", 6)
    with patch.object(Bot, "download", return_value=BytesIO(AUDIO)):
        speak(app, 7)
        hidden = app.messages[-1]
        assert "🔒" in hidden.text
        speak(app, 7)
    reply = answer(app, hidden, "Объясни мирт подробнее", 8)
    app.feed(reply)
    assert "🔒" in app.messages[-1].text
    app.feed(reply)
    app.message("Объясни укроп", 9)
    assert len(wire.bodies) == 2 and "мирт" not in str(wire.bodies)
    listing = app.message("/chats", 10)
    assert "базилик" in listing.text and "мирт" not in listing.text
    app.message("/private_on", 11)
    listing = app.message("/chats", 12)
    assert "мирт подробнее" in listing.text and "базилик" not in listing.text
    app.message("Объясни ель", 13)
    app.restart()
    app.message("/private_off", 14)
    app.click(listing, "Продолжить")
    assert "мирт" not in app.messages[-1].text
    normal = app.message("/chats", 15)
    assert (
        "рассеянный" in normal.text
        and "базилик" in normal.text
        and "мирт" not in normal.text
        and "ель" not in normal.text
    )
    assert len(wire.bodies) == 2 and not documents(vault)


def test_voice_keeps_its_dialogue_while_transcription_waits(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    started, release = Event(), Event()

    def transcribe(_: bytes) -> str:
        started.set()
        assert release.wait(10)
        return "Объясни базилик"

    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault, speech=Speech(tmp_path / "spool", transcribe))
    app.message("/ask Травы", 1)
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        patch.object(Bot, "download", return_value=BytesIO(AUDIO)),
    ):
        job = pool.submit(speak, app, 2)
        assert started.wait(5)
        try:
            app.message("/new", 3)
            app.message("/ask Тыква", 4)
        finally:
            release.set()
        job.result()
    listing = app.message("/chats", 5)
    assert "Вопрос · Тыква" in listing.text
    app.click(listing, "Продолжить 2")
    assert "Вопрос · Объясни базилик" in app.messages[-1].text


def test_registered_voice_answer_and_free_reply_do_not_turn_into_notes(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    wire = ChatWire()
    app = Scenario(
        vault,
        provider=wire.provider(),
        speech=Speech(tmp_path / "spool", lambda _: "Объясни базилик"),
    )
    app.message("/ai чат вкл", 1)
    prompt = app.message("/ask", 2)
    update = answer(app, prompt, "", 3)
    assert update.message
    with patch.object(Bot, "download", return_value=BytesIO(AUDIO)):
        speak(app, 3, reply_to_message=update.message.reply_to_message)
    assert "Объяснение AI" in app.messages[-1].text
    app.feed(answer(app, app.messages[-1], "Подробнее", 4))
    assert "Вопрос · Подробнее" in app.message("/chats", 5).text
    assert not documents(vault)


def test_implicit_followup_inherits_the_one_shot_question_only(tmp_path: Path) -> None:
    wire = ChatWire()
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    app.message("/save_private", 2)
    app.message("Объясни мирт", 3)
    assert "🔒" in app.message("А как лучше его поливать?", 4).text
    assert not wire.bodies
    assert "Объяснение AI" in app.message("Объясни укроп", 5).text
    assert len(wire.bodies) == 1 and "мирт" not in str(wire.bodies)
    assert "поливать" not in app.message("/chats", 6).text


def test_natural_web_request_excludes_quotes_and_stays_separate_from_lookup(
    tmp_path: Path,
) -> None:
    from dataclasses import replace
    from decimal import Decimal

    from second_brain.ai_provider import Web
    from tests.integration.test_task_chat_web import addresses
    from tests.test_capture import incoming

    queries: list[str] = []

    def search(query: str, timeout: float) -> list[dict[str, str]]:
        queries.append(query)
        return []

    wire = ChatWire()
    web = Web("lookup", Decimal("0.04"), search, addresses)
    app = Scenario(tmp_path, provider=replace(wire.provider("0.04"), web=web))
    app.message("/ai чат вкл", 1)
    app.message("/ai интернет вкл", 2)
    question = "Найди в интернете Redis"
    app.feed(
        incoming(
            text=question,
            message_id=3,
            entities=[{"type": "blockquote", "offset": 0, "length": len(question)}],
        )
    )
    app.message("Найди Redis", 4)
    assert not queries
    app.message(question, 5)
    assert queries == ["Redis"] and not documents(tmp_path)


@pytest.mark.parametrize("concurrent", [False, True])
def test_local_voice_search_does_not_consume_private_question(
    tmp_path: Path, concurrent: bool
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    started, release = Event(), Event()

    def transcribe(_: bytes) -> str:
        started.set()
        assert release.wait(15)
        return "Найди заметку про базилик"

    wire = ChatWire()
    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(
        vault, speech=Speech(tmp_path / "speech", transcribe), provider=wire.provider()
    )
    app.message("/ai чат вкл", 1)
    app.message("/save_private", 2)
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        patch.object(Bot, "download", return_value=BytesIO(AUDIO)),
    ):
        future = pool.submit(speak, app, 3)
        assert started.wait(5)
        try:
            if concurrent:
                app.message("Объясни мирт", 4)
        finally:
            release.set()
        future.result()
        if not concurrent:
            app.message("Объясни мирт", 4)
        speak(app, 3)
    app.message("Объясни укроп", 5)
    assert len(wire.bodies) == 1 and wire.payload()["question"] == "Объясни укроп"
