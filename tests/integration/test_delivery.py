import asyncio
import logging
import os
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path
from unittest.mock import patch

import psycopg
import pytest
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.methods import SendMessage
from aiogram.types import InlineKeyboardMarkup, User

from second_brain.bot import create_dispatcher, main
from tests.test_capture import (
    DATABASE,
    OWNER,
    TEXT,
    TOKEN,
    assert_saved_note,
    bot_environment,
    incoming,
)


async def deliver(
    vault: Path,
    message_id: int,
    start: asyncio.Barrier | None = None,
    *,
    token: str = TOKEN,
    owner: int = OWNER,
    update_id: int = 1,
) -> str:
    bot = Bot(token)
    dispatcher = create_dispatcher(owner, vault, DATABASE)
    with patch.object(bot.session, "make_request") as api:
        update = incoming(
            message_id=message_id,
            chat={"id": owner, "type": "private"},
            **{"from": {"id": owner, "is_bot": False, "first_name": "Test"}},
        ).model_copy(update={"update_id": update_id})
        if start is not None:
            await start.wait()
        await dispatcher.feed_update(bot, update)
        api.assert_awaited_once()
        reply = api.await_args_list[0].args[1]
    assert isinstance(reply, SendMessage)
    assert reply.chat_id == owner
    assert "secret-marker" not in reply.text
    assert reply.text == "✅ Заметка сохранена"
    assert isinstance(reply.reply_markup, InlineKeyboardMarkup)
    (action,) = [
        button.callback_data
        for row in reply.reply_markup.inline_keyboard
        for button in row
        if button.text == "Открыть заметку"
    ]
    assert action
    return action


def test_redelivery_keeps_one_original_file(tmp_path: Path) -> None:
    first = asyncio.run(deliver(tmp_path, 101))
    (note,) = tmp_path.rglob("*.md")
    original = assert_saved_note(note, TEXT)
    repeat = asyncio.run(deliver(tmp_path, 101, update_id=2))
    assert list(tmp_path.rglob("*.md")) == [note]
    assert note.read_bytes() == original
    assert repeat == first


def test_two_handlers_create_one_note(tmp_path: Path) -> None:
    async def concurrent_delivery() -> list[str]:
        start = asyncio.Barrier(2)
        handlers = [deliver(tmp_path, 102, start) for _ in range(2)]
        return await asyncio.gather(*handlers)

    replies = asyncio.run(concurrent_delivery())
    (note,) = tmp_path.rglob("*.md")
    assert_saved_note(note, TEXT)
    assert replies[0] == replies[1]


def redeliver(vault: Path, message_id: int) -> str:
    return asyncio.run(deliver(vault, message_id))


def test_equal_messages_survive_process_restart(tmp_path: Path) -> None:
    ids = (103, 104)
    actions = [redeliver(tmp_path, message_id) for message_id in ids]
    assert len(set(actions)) == 2
    notes = {note: assert_saved_note(note, TEXT) for note in tmp_path.rglob("*.md")}
    assert len(notes) == len(set(notes.values())) == 2
    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as process:
        replies = [process.submit(redeliver, tmp_path, mid).result() for mid in ids]
    assert {note: note.read_bytes() for note in tmp_path.rglob("*.md")} == notes
    assert replies == actions


def test_same_message_id_is_scoped_to_bot_and_chat(tmp_path: Path) -> None:
    asyncio.run(deliver(tmp_path, 105))
    asyncio.run(deliver(tmp_path, 105, token="987654:synthetic-token"))
    asyncio.run(deliver(tmp_path, 105, owner=OWNER + 1))
    assert len({assert_saved_note(note, TEXT) for note in tmp_path.rglob("*.md")}) == 3


def test_repeats_respect_owner_changes(tmp_path: Path) -> None:
    action = redeliver(tmp_path, 106)
    (note,) = tmp_path.rglob("*.md")
    original_name = note.name
    edited = note.read_bytes().replace(TEXT.encode(), b"Edited")

    def verify(expected: dict[Path, bytes]) -> None:
        reply = redeliver(tmp_path, 106)
        assert reply == action
        assert original_name not in reply
        assert {file: file.read_bytes() for file in tmp_path.rglob("*.md")} == expected

    note.write_bytes(edited)
    verify({note: edited})
    note = note.rename(note.with_name("renamed.md"))
    verify({note: edited})
    note = note.rename(tmp_path / note.name)
    verify({note: edited})
    note.unlink()
    verify({})


def test_telegram_failure_at_startup_has_safe_diagnostics(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    env = bot_environment(tmp_path)
    with (
        patch.dict("os.environ", env, clear=True),
        patch.object(AiohttpSession, "make_request", side_effect=OSError(TOKEN)) as api,
    ):
        with pytest.raises(SystemExit) as stopped:
            main()
        api.assert_awaited_once()
    assert stopped.value.code
    assert TOKEN not in str(stopped.value)
    assert TOKEN not in caplog.text


def test_polling_and_reply_failures_keep_secrets_out_of_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    env = bot_environment(tmp_path)
    exchange = [
        User(id=123456, is_bot=True, first_name="Test"),
        OSError(f"getUpdates {TOKEN}"),
        [incoming()],
        OSError(f"sendMessage {TEXT}"),
        asyncio.CancelledError(),
    ]
    with (
        patch.dict("os.environ", env, clear=True),
        patch.object(AiohttpSession, "make_request", side_effect=exchange) as api,
    ):
        with pytest.raises(asyncio.CancelledError):
            main()
        assert isinstance(api.await_args_list[3].args[1], SendMessage)
    assert len(list((tmp_path / "Inbox").glob("*.md"))) == 1
    assert TOKEN not in caplog.text
    assert "secret-marker" not in caplog.text


def test_concurrent_retry_completes_interrupted_publication(tmp_path: Path) -> None:
    inbox = tmp_path / "Inbox"
    fsync = os.fsync
    published: list[os.stat_result] = []

    def interrupt(fd: int) -> None:
        fsync(fd)
        if not os.path.samestat(os.fstat(fd), inbox.stat()):
            return
        (note,) = inbox.iterdir()
        if not published:
            published.append(note.stat())
            raise asyncio.CancelledError
        # Simulate the server expiring idle transactions during slow disk I/O.
        with psycopg.connect(DATABASE) as db:
            db.execute(
                "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
                "WHERE datname = current_database() AND state = 'idle in transaction'"
            )

    async def concurrent_delivery() -> list[str | BaseException]:
        start = asyncio.Barrier(2)
        handlers = [deliver(tmp_path, 107, start) for _ in range(2)]
        return await asyncio.gather(*handlers, return_exceptions=True)

    with patch("os.fsync", interrupt):
        results = asyncio.run(concurrent_delivery())

    (note,) = inbox.iterdir()
    assert os.path.samestat(note.stat(), published[0])
    assert_saved_note(note, TEXT)
    assert sum(isinstance(item, asyncio.CancelledError) for item in results) == 1
    assert sum(isinstance(item, str) for item in results) == 1
