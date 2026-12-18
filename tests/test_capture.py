import asyncio
import logging
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import pytest
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.methods import SendMessage
from aiogram.types import Message, Update, User

from second_brain.bot import create_dispatcher, main

TOKEN = "123456:synthetic-token"
OWNER = 7845123456
TEXT = "  Синтетическая запись 🔑\n\n- secret-marker  "


def incoming(event: str = "message", /, **fields: object) -> Update:
    return Update.model_validate(
        {
            "update_id": 1,
            event: {
                "message_id": 2,
                "date": 1704067200,
                "chat": {"id": OWNER, "type": "private"},
                "from": {"id": OWNER, "is_bot": False, "first_name": "Test"},
                "text": TEXT,
                **fields,
            },
        }
    )


@pytest.mark.parametrize(
    "text",
    [TEXT, "/ — знак деления", "  // текст комментария", "/home/user/projects"],
    ids=["multiline", "division", "comment", "path"],
)
def test_owner_receives_filename_after_complete_write(
    text: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    bot = Bot(TOKEN)
    dispatcher = create_dispatcher(OWNER, tmp_path)

    async def intercept(bot: Bot, method: SendMessage, **kwargs: object) -> Message:
        assert isinstance(method, SendMessage)
        assert method.chat_id == OWNER
        (note,) = (tmp_path / "Inbox").iterdir()
        assert method.text == f"Сохранено на сервере\n{note.name}"
        content = note.read_bytes().decode("utf-8")
        note_id = UUID(content.splitlines()[1].removeprefix("id: "))
        assert content == (
            f"---\nid: {note_id}\ncreated: 2024-01-01T00:00:00+00:00\n"
            f"source: telegram\n---\n{text}"
        )
        assert note.name == f"20240101-000000-{note_id}.md"
        return Message.model_validate(
            {
                "message_id": 3,
                "date": 1704067201,
                "text": method.text,
                "chat": {"id": OWNER, "type": "private"},
            }
        )

    with patch.object(bot.session, "make_request", side_effect=intercept) as api:
        asyncio.run(dispatcher.feed_update(bot, incoming(text=text)))
        api.assert_awaited_once()
    assert len(list(tmp_path.rglob("*.md"))) == 1
    assert "secret-marker" not in caplog.text
    assert TOKEN not in caplog.text


def test_unverified_messages_leave_vault_unchanged_and_owner_can_still_write(
    tmp_path: Path,
) -> None:
    bot = Bot(TOKEN)
    dispatcher = create_dispatcher(OWNER, tmp_path)
    existing = tmp_path / "existing.md"
    existing.write_bytes(b"untouched")
    other = {"id": OWNER + 1, "is_bot": False, "first_name": "Test"}
    rejected = [
        incoming(**{"from": other}),
        incoming(**{"from": None}),
        incoming(chat={"id": -1, "type": "group"}),
        incoming(chat={"id": -2, "type": "supergroup"}),
        incoming("channel_post", chat={"id": -123, "type": "channel"}),
    ]
    with patch.object(bot.session, "make_request") as api:
        for index, update in enumerate(rejected):
            asyncio.run(
                dispatcher.feed_update(
                    bot, update.model_copy(update={"update_id": index})
                )
            )
            api.assert_not_awaited()
            assert list(tmp_path.iterdir()) == [existing]
            assert existing.read_bytes() == b"untouched"

        asyncio.run(dispatcher.feed_update(bot, incoming()))
        api.assert_awaited_once()
        assert len(list((tmp_path / "Inbox").glob("*.md"))) == 1


def test_only_new_plain_text_is_captured(tmp_path: Path) -> None:
    bot = Bot(TOKEN)
    dispatcher = create_dispatcher(OWNER, tmp_path)
    with patch.object(bot.session, "make_request") as api:
        for update in (
            incoming(text="  \n "),
            incoming(text="/note example"),
            incoming(text="/private_on"),
            incoming(text="/help@test_bot example"),
            incoming(
                text="/help!",
                entities=[{"type": "bot_command", "offset": 0, "length": 5}],
            ),
            incoming(
                forward_origin={
                    "type": "hidden_user",
                    "sender_user_name": "Test",
                    "date": 1704067199,
                }
            ),
            incoming(
                text=None,
                document={"file_id": "1", "file_unique_id": "2"},
                caption=TEXT,
            ),
            incoming("edited_message", edit_date=1704067300),
        ):
            asyncio.run(dispatcher.feed_update(bot, update))
        api.assert_not_awaited()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("linked_inbox", [False, True])
def test_unavailable_vault_does_not_confirm_or_leak_data(
    tmp_path: Path, linked_inbox: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    vault = tmp_path / "secret-path-marker"
    external = tmp_path / "outside"
    external.mkdir()
    if linked_inbox:
        vault.mkdir()
        (vault / "Inbox").symlink_to(external, target_is_directory=True)
    bot = Bot(TOKEN)
    dispatcher = create_dispatcher(OWNER, vault)
    with patch.object(bot.session, "make_request") as api:
        asyncio.run(dispatcher.feed_update(bot, incoming()))
        api.assert_awaited_once()
        reply = api.await_args_list[0].args[1]
    assert isinstance(reply, SendMessage)
    assert reply.chat_id == OWNER
    assert "Не удалось" in reply.text
    assert "Сохранено" not in reply.text
    assert vault.exists() == linked_inbox
    assert not list(external.iterdir())
    for marker in (TOKEN, "secret-marker", vault.name):
        assert marker not in caplog.text
        assert marker not in reply.text


def bot_environment(tmp_path: Path) -> dict[str, str]:
    return {
        "TELEGRAM_BOT_TOKEN": TOKEN,
        "TELEGRAM_OWNER_ID": str(OWNER),
        "TEST_VAULT_PATH": str(tmp_path),
    }


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("TELEGRAM_BOT_TOKEN", None),
        ("TELEGRAM_BOT_TOKEN", "secret-marker"),
        ("TELEGRAM_OWNER_ID", None),
        ("TELEGRAM_OWNER_ID", "secret-marker"),
        ("TELEGRAM_OWNER_ID", "0"),
        ("TELEGRAM_OWNER_ID", "-1"),
        ("TEST_VAULT_PATH", None),
        ("TEST_VAULT_PATH", "relative"),
        ("TEST_VAULT_PATH", str(Path.cwd())),
        ("TEST_VAULT_PATH", "/"),
    ],
)
def test_invalid_settings_stop_before_telegram(
    key: str, value: str | None, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    env = bot_environment(tmp_path)
    if value is None:
        del env[key]
    else:
        env[key] = value
    with (
        patch.dict("os.environ", env, clear=True),
        patch.object(AiohttpSession, "make_request", side_effect=OSError()) as api,
    ):
        with pytest.raises(SystemExit) as stopped:
            main()
        api.assert_not_awaited()
    assert stopped.value.code
    for marker in (TOKEN, "secret-marker", str(OWNER)):
        assert marker not in str(stopped.value)
        assert marker not in caplog.text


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
