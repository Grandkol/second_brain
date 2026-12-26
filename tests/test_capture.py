import asyncio
import logging
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import pytest
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.methods import SendMessage
from aiogram.types import Chat, Message, Update
from ruamel.yaml import YAML

from second_brain.bot import create_dispatcher, main

DATABASE = "host=db dbname=postgres user=postgres password=test connect_timeout=5"
TOKEN = "123456:synthetic-token"
OWNER = 7845123456
TEXT = "  Синтетическая запись 🔑\n\n- secret-marker  "
MARKDOWN = (
    "---\nid: fake\nsource: other\n---\n\n"
    "## Список 🔑\n- **English**\n- [Пример](https://example.invalid/page)\n"
    "- ../../outside.md\n\n  \n"
)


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


def assert_saved_note(note: Path, body: str) -> bytes:
    data = note.read_bytes()
    content = data.decode("utf-8")
    note_id = UUID(content.splitlines()[1].removeprefix("id: "))
    assert content == (
        f"---\nid: {note_id}\ncreated: 2024-01-01T00:00:00+00:00\n"
        f"source: telegram\n---\n{body}"
    )
    assert note.name == f"20240101-000000-{note_id}.md"
    return data


def test_plain_text_then_note_confirm_two_complete_files(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert_plain_text_then_note(tmp_path, caplog, None)


def assert_plain_text_then_note(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, database: str | None
) -> None:
    caplog.set_level(logging.DEBUG)
    bot = Bot(TOKEN)
    dispatcher = create_dispatcher(OWNER, tmp_path, database)
    confirmed: dict[Path, bytes] = {}
    first = TEXT
    literal = "Завтра позвонить"
    second = incoming(
        message_id=4,
        text=f"/note {literal}",
        entities=[{"type": "bot_command", "offset": 0, "length": 5}],
    ).model_copy(update={"update_id": 2})

    async def intercept(bot: Bot, method: SendMessage, **kwargs: object) -> Message:
        assert isinstance(method, SendMessage)
        assert method.chat_id == OWNER
        (note,) = set((tmp_path / "Inbox").iterdir()) - confirmed.keys()
        assert method.text == f"Заметка сохранена на сервере\n{note.name}"
        confirmed[note] = assert_saved_note(note, text)
        return Message.model_validate(
            {
                "message_id": 3 if len(confirmed) == 1 else 5,
                "date": 1704067201,
                "text": method.text,
                "chat": {"id": OWNER, "type": "private"},
            }
        )

    with patch.object(bot.session, "make_request", side_effect=intercept) as api:
        for update, text in [(incoming(text=first), first), (second, literal)]:
            asyncio.run(dispatcher.feed_update(bot, update))
            api.assert_awaited_once()
            api.reset_mock()
    assert len(confirmed) == 2
    assert {p: p.read_bytes() for p in tmp_path.rglob("*.md")} == confirmed
    assert literal not in caplog.text
    assert "secret-marker" not in caplog.text
    assert TOKEN not in caplog.text


@pytest.mark.parametrize(
    ("text", "body"),
    [
        (TEXT, TEXT),
        ("/ — знак деления", "/ — знак деления"),
        ("  // текст комментария", "  // текст комментария"),
        ("/home/user/projects", "/home/user/projects"),
        ("/note/path", "/note/path"),
        (MARKDOWN, MARKDOWN),
        ("/note\n" + MARKDOWN, MARKDOWN),
        ("/note\n\n  text  \n", "\n  text  \n"),
        ("/note\t\ttext", "\ttext"),
        ("/note /note example", "/note example"),
        ("/note /task example", "/task example"),
    ],
    ids=[
        "multiline",
        "division",
        "comment",
        "path",
        "note-path",
        "markdown",
        "note-markdown",
        "blank-line",
        "indentation",
        "nested-note",
        "nested-task",
    ],
)
def test_note_body_is_preserved(text: str, body: str, tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    bot = Bot(TOKEN)
    dispatcher = create_dispatcher(OWNER, vault)
    with (
        patch.object(bot.session, "make_request") as api,
        patch("socket.getaddrinfo", side_effect=AssertionError) as resolve,
        patch("socket.socket.connect", side_effect=AssertionError) as connect,
    ):
        asyncio.run(dispatcher.feed_update(bot, incoming(text=text)))
        api.assert_awaited_once()
        resolve.assert_not_called()
        connect.assert_not_called()
    (note,) = (p for p in tmp_path.rglob("*") if p.is_file())
    assert note.parent == vault / "Inbox"
    assert_saved_note(note, body)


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
        incoming(chat={"id": OWNER + 1, "type": "private"}),
        incoming(text="/task secret-marker", **{"from": other}),
        incoming(text="/task secret-marker", chat={"id": -1, "type": "group"}),
        incoming(text="/note", chat={"id": -1, "type": "group"}),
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


EMPTY_HINT = "Пришлите текст"
COMMAND_HINT = "Команда пока не поддерживается"
FORMAT_HINT = "Формат пока не поддерживается"


def assert_rejection(
    update: Update, vault: Path, caplog: pytest.LogCaptureFixture, *extra_markers: str
) -> str:
    caplog.set_level(logging.DEBUG)
    bot = Bot(TOKEN)
    dispatcher = create_dispatcher(OWNER, vault)
    with patch.object(bot.session, "make_request") as api:
        asyncio.run(dispatcher.feed_update(bot, update))
        api.assert_awaited_once()
        reply = api.await_args_list[0].args[1]
    assert isinstance(reply, SendMessage)
    assert reply.chat_id == OWNER
    assert "сохранена на сервере" not in reply.text
    for marker in (TOKEN, "secret-marker", *extra_markers):
        assert marker not in caplog.text
        assert marker not in reply.text
    return reply.text


@pytest.mark.parametrize(
    ("update", "hint"),
    [
        (incoming(text="  \n "), EMPTY_HINT),
        (incoming(text=""), EMPTY_HINT),
        (incoming(text="/note"), EMPTY_HINT),
        (incoming(text="/note \n  "), EMPTY_HINT),
        (incoming(text="/task"), "Пришлите текст задачи после /task"),
        (incoming(text="/private_on"), COMMAND_HINT),
        (incoming(text="/private_on\u00a0secret-marker"), COMMAND_HINT),
        (incoming(text="/private_off"), COMMAND_HINT),
        (incoming(text="/save_private"), COMMAND_HINT),
        (incoming(text="/private secret-marker"), COMMAND_HINT),
        (incoming(text="/help@test_bot example"), COMMAND_HINT),
        (incoming(text="/notebook"), COMMAND_HINT),
        (
            incoming(
                text="/help!",
                entities=[{"type": "bot_command", "offset": 0, "length": 5}],
            ),
            COMMAND_HINT,
        ),
        (
            incoming(
                forward_origin={
                    "type": "hidden_user",
                    "sender_user_name": "Test",
                    "date": 1704067199,
                }
            ),
            FORMAT_HINT,
        ),
        (incoming(text="/note secret-marker", forward_date=1704067199), FORMAT_HINT),
        (
            incoming(
                text=None,
                document={"file_id": "1", "file_unique_id": "2"},
                caption="/note secret-marker",
            ),
            FORMAT_HINT,
        ),
        (
            incoming(
                text=None,
                voice={"file_id": "1", "file_unique_id": "2", "duration": 12},
            ),
            FORMAT_HINT,
        ),
    ],
    ids=[
        "whitespace",
        "empty",
        "no-body",
        "blank-body",
        "task",
        "private-on",
        "nonbreaking-space",
        "private-off",
        "save-private",
        "private",
        "mention",
        "unknown",
        "command-entity",
        "forward",
        "legacy-forward",
        "caption",
        "voice",
    ],
)
def test_rejected_input_gets_hint_without_writing(
    update: Update, hint: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    existing = tmp_path / "existing.md"
    existing.write_bytes(b"untouched")
    reply = assert_rejection(update, tmp_path, caplog)
    assert hint in reply
    assert list(tmp_path.iterdir()) == [existing]
    assert existing.read_bytes() == b"untouched"


@pytest.mark.parametrize(
    "update",
    [
        incoming(
            text=None,
            pinned_message=incoming(message_id=1, date=1704067199).message,
        ),
        incoming(
            text=None,
            message_auto_delete_timer_changed={"message_auto_delete_time": 86400},
        ),
    ],
    ids=["pinned-message", "auto-delete-timer"],
)
def test_service_messages_are_ignored(update: Update, tmp_path: Path) -> None:
    bot = Bot(TOKEN)
    dispatcher = create_dispatcher(OWNER, tmp_path)
    with patch.object(bot.session, "make_request") as api:
        asyncio.run(dispatcher.feed_update(bot, update))
        api.assert_not_awaited()
    assert not list(tmp_path.iterdir())


def test_telegram_edit_leaves_original_note_unchanged(tmp_path: Path) -> None:
    bot = Bot(TOKEN)
    dispatcher = create_dispatcher(OWNER, tmp_path)
    edit = incoming("edited_message", edit_date=1704067300, text="/note changed")
    with patch.object(bot.session, "make_request") as api:
        asyncio.run(dispatcher.feed_update(bot, incoming()))
        (note,) = (tmp_path / "Inbox").iterdir()
        original = note.read_bytes()
        api.reset_mock()
        asyncio.run(
            dispatcher.feed_update(bot, edit.model_copy(update={"update_id": 2}))
        )
        api.assert_not_awaited()
    assert list(tmp_path.rglob("*.md")) == [note]
    assert note.read_bytes() == original


@pytest.mark.parametrize("linked_inbox", [False, True])
def test_unavailable_vault_does_not_confirm_or_leak_data(
    tmp_path: Path, linked_inbox: bool, caplog: pytest.LogCaptureFixture
) -> None:
    vault = tmp_path / "secret-path-marker"
    external = tmp_path / "outside"
    external.mkdir()
    if linked_inbox:
        vault.mkdir()
        (vault / "Inbox").symlink_to(external, target_is_directory=True)
    reply = assert_rejection(incoming(), vault, caplog, vault.name)
    assert "Не удалось" in reply
    assert vault.exists() == linked_inbox
    assert not list(external.iterdir())


def bot_environment(tmp_path: Path) -> dict[str, str]:
    return {
        "TELEGRAM_BOT_TOKEN": TOKEN,
        "TELEGRAM_OWNER_ID": str(OWNER),
        "TEST_VAULT_PATH": str(tmp_path),
        "TEST_DATABASE_URL": DATABASE,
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
        ("TEST_DATABASE_URL", None),
        ("TEST_DATABASE_URL", " "),
    ],
    ids=[
        "missing-token",
        "invalid-token",
        "missing-owner",
        "invalid-owner",
        "zero-owner",
        "negative-owner",
        "missing-vault",
        "relative-vault",
        "current-directory",
        "filesystem-root",
        "missing-database",
        "blank-database",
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


def assert_saved_task(task: Path, body: str) -> UUID:
    document = task.read_text(encoding="utf-8")
    assert document.startswith("---\n")
    header, content = document[4:].split("\n---\n", 1)
    assert content == body
    properties = YAML(typ="safe").load(header)
    task_id = UUID(properties["id"])
    assert task.name == f"20240101-000000-{task_id}.md"
    assert properties == {
        "type": "task",
        "id": str(task_id),
        "created": "2024-01-01T00:00:00+00:00",
        "source": "telegram",
        "status": "active",
    }
    return task_id


def test_task_and_note_have_separate_complete_files_before_reply(
    tmp_path: Path,
) -> None:
    assert_task_and_note(tmp_path, None)


def assert_task_and_note(tmp_path: Path, database: str | None) -> None:
    bot = Bot(TOKEN)
    dispatcher = create_dispatcher(OWNER, tmp_path, database)
    body = "Изучить Rust"
    confirmed: set[Path] = set()

    async def intercept(bot: Bot, method: SendMessage, **kwargs: object) -> Message:
        assert isinstance(method, SendMessage) and method.chat_id == OWNER
        (path,) = set((tmp_path / "Inbox").iterdir()) - confirmed
        if not confirmed:
            assert_saved_task(path, body)
            assert "Задача" in method.text and "без срока" in method.text
            assert "напоминан" in method.text and path.name not in method.text
            assert body in method.text
        else:
            assert_saved_note(path, body)
            assert method.text == f"Заметка сохранена на сервере\n{path.name}"
        confirmed.add(path)
        return Message(
            message_id=100 + len(confirmed),
            date=datetime.fromtimestamp(1704067201, UTC),
            text=method.text,
            chat=Chat(id=OWNER, type="private"),
        )

    with patch.object(bot.session, "make_request", side_effect=intercept):
        for index, command in enumerate(("/task", "/note"), start=1):
            update = incoming(
                message_id=index,
                text=f"{command} {body}",
                entities=[{"type": "bot_command", "offset": 0, "length": 5}],
            ).model_copy(update={"update_id": index})
            asyncio.run(dispatcher.feed_update(bot, update))
    assert set(tmp_path.rglob("*.md")) == confirmed
    assert len({path.stem[-36:] for path in confirmed}) == 2
