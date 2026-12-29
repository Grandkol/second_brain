import asyncio
import os
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import psycopg
import pytest
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import GetMe, GetUpdates, SendMessage
from aiogram.types import Update, User

from second_brain.bot import main
from tests.disk import fail_directory_sync
from tests.test_capture import (
    DATABASE,
    OWNER,
    TEXT,
    assert_plain_text_then_note,
    assert_saved_note,
    assert_saved_task,
    assert_task_and_note,
    bot_environment,
    incoming,
)


@pytest.mark.usefixtures("database")
def test_registered_text_and_note_are_complete_before_each_reply(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert_plain_text_then_note(tmp_path, caplog, DATABASE + " dbname=recovery")


class Telegram:
    def __init__(self, vault: Path, bot_id: int) -> None:
        self.env = bot_environment(vault)
        self.env["TEST_DATABASE_URL"] = DATABASE + " dbname=recovery"
        self.env["TELEGRAM_BOT_TOKEN"] = f"{bot_id}:secret-marker"
        self.on_send: Callable[[SendMessage], None] | None = None
        self.on_get_me: Callable[[], None] | None = None
        self.on_receive: Callable[[], None] | None = None
        self.replies: list[str] = []
        self.offsets: list[int | None] = []

    def run(self, *updates: Update) -> None:
        self.replies.clear()
        self.offsets.clear()

        async def exchange(bot: Bot, method: object, **kwargs: object) -> object:
            if isinstance(method, GetMe):
                if self.on_get_me:
                    self.on_get_me()
                return User(id=bot.id, is_bot=True, first_name="Test")
            if isinstance(method, GetUpdates):
                self.offsets.append(method.offset)
                if updates and len(self.offsets) == 1:
                    if self.on_receive:
                        self.on_receive()
                    return list(updates)
                raise asyncio.CancelledError
            assert isinstance(method, SendMessage)
            assert method.chat_id == int(self.env["TELEGRAM_OWNER_ID"])
            assert "secret-marker" not in method.text
            if self.on_send:
                self.on_send(method)
            self.replies.append(method.text)
            return True

        with (
            patch.dict("os.environ", self.env, clear=True),
            patch.object(AiohttpSession, "make_request", side_effect=exchange),
            pytest.raises(asyncio.CancelledError),
        ):
            main()


def test_database_outage_does_not_acknowledge_batch(
    database: psycopg.Connection[tuple[object, ...]],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    telegram = Telegram(tmp_path, 200001)

    def disconnect() -> None:
        database.execute("ALTER DATABASE recovery ALLOW_CONNECTIONS false")

    telegram.on_receive = disconnect
    with pytest.raises(SystemExit) as stopped:
        telegram.run(
            incoming(),
            incoming(message_id=3).model_copy(update={"update_id": 2}),
        )
    assert "баз" in str(stopped.value)
    assert telegram.offsets == [None]
    telegram.on_receive = None
    (warning,) = telegram.replies
    assert "баз" in warning and "сохранена" not in warning
    assert not list(tmp_path.iterdir())
    assert "secret-marker" not in caplog.text
    database.execute("ALTER DATABASE recovery ALLOW_CONNECTIONS true")
    telegram.run(incoming())
    assert telegram.offsets == [None, 2]
    (note,) = tmp_path.rglob("*.md")
    assert_saved_note(note, TEXT)


@pytest.mark.usefixtures("database")
def test_restart_after_registration_needs_no_redelivery(tmp_path: Path) -> None:
    telegram = Telegram(tmp_path, 200002)
    attempted: list[str] = []

    def interrupt(src: str, dst: str, *, dst_dir_fd: int) -> None:
        attempted.append(dst)
        raise asyncio.CancelledError

    with patch("os.link", interrupt):
        telegram.run(incoming())
    assert telegram.offsets == [None]
    assert not telegram.replies
    assert not list(tmp_path.rglob("*.md"))
    other_bot = Telegram(tmp_path, 200003)
    other_bot.run()
    assert not other_bot.replies
    telegram.env["TELEGRAM_OWNER_ID"] = str(OWNER + 1)
    telegram.run()
    assert not telegram.replies
    assert not list(tmp_path.rglob("*.md"))

    telegram.env["TELEGRAM_OWNER_ID"] = str(OWNER)
    telegram.run()
    (note,) = tmp_path.rglob("*.md")
    assert attempted == [note.name]
    assert_saved_note(note, TEXT)
    assert telegram.replies == ["✅ Заметка сохранена"]
    telegram.run()
    assert not telegram.replies


def interrupt_after_publication(tmp_path: Path, telegram: Telegram) -> Path:
    inbox = tmp_path / "Inbox"
    with fail_directory_sync(inbox, asyncio.CancelledError()):
        telegram.run(incoming())
    assert telegram.offsets == [None]
    assert not telegram.replies
    (note,) = inbox.iterdir()
    assert_saved_note(note, TEXT)
    return note


@pytest.mark.usefixtures("database")
def test_restart_syncs_existing_note_before_confirmation(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    telegram = Telegram(tmp_path, 200004)
    note = interrupt_after_publication(tmp_path, telegram)
    inode = note.stat().st_ino
    with fail_directory_sync(note.parent, OSError("secret-marker")):
        telegram.run()
    (warning,) = telegram.replies
    assert "Проверьте" in warning and "сохранена" not in warning
    assert "secret-marker" not in caplog.text
    telegram.run()
    assert telegram.replies == ["✅ Заметка сохранена"]
    assert list(note.parent.iterdir()) == [note]
    assert note.stat().st_ino == inode
    assert_saved_note(note, TEXT)
    telegram.run()
    assert not telegram.replies


@pytest.mark.usefixtures("database")
@pytest.mark.parametrize(
    "change", ["edited", "moved", "duplicate", "link", "moved-bom"]
)
def test_restart_preserves_ambiguous_documents_and_warns_owner(
    change: str, tmp_path: Path
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    telegram = Telegram(vault, 200005)
    note = interrupt_after_publication(vault, telegram)
    original = note.read_bytes()
    moved = vault / "Archive" / "renamed.md"
    moved.parent.mkdir()
    if change == "edited":
        note.write_bytes(original + b"\nOwner edit")
    elif change == "moved":
        note.rename(moved)
        moved.write_bytes(original + b"\nOwner edit")
    elif change == "moved-bom":
        note.rename(moved)
        moved.write_bytes(b"\xef\xbb\xbf" + original)
    elif change == "duplicate":
        moved.write_bytes(original)
    else:
        external = tmp_path / "external.md"
        note.rename(external)
        note.symlink_to(external)

    def snapshot() -> dict[Path, bytes | Path]:
        return {
            p: p.readlink() if p.is_symlink() else p.read_bytes()
            for p in tmp_path.rglob("*")
            if not p.is_dir()
        }

    expected = snapshot()
    telegram.run()
    (warning,) = telegram.replies
    assert "сохранена" not in warning and "Сверьте" in warning
    assert note.stem[-36:] in warning
    assert snapshot() == expected
    telegram.run()
    assert telegram.replies == [warning]


@pytest.mark.usefixtures("database")
def test_restart_retries_lost_answer_without_recreating_note(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    telegram = Telegram(tmp_path, 200006)

    def reject_answer(method: SendMessage) -> None:
        raise TelegramBadRequest(method=method, message="secret-marker")

    telegram.on_send = reject_answer
    telegram.run(incoming())
    assert not telegram.replies
    assert "secret-marker" not in caplog.text
    (note,) = tmp_path.rglob("*.md")
    original = assert_saved_note(note, TEXT)
    moved = note.rename(tmp_path / "edited.md")
    moved.write_bytes(original + b"\nEdit")

    telegram.on_send = None
    telegram.run()
    (reply,) = telegram.replies
    assert reply == "✅ Заметка сохранена"
    telegram.run()
    assert not telegram.replies
    assert list(tmp_path.rglob("*.md")) == [moved]
    assert moved.read_bytes() == original + b"\nEdit"


@pytest.mark.parametrize("command", ["", "/task "], ids=["note", "task"])
def test_database_loss_after_publication_retains_original_capture(
    command: str, database: psycopg.Connection[tuple[object, ...]], tmp_path: Path
) -> None:
    telegram = Telegram(tmp_path, 200007)
    fsync = os.fsync

    def disconnect(fd: int) -> None:
        fsync(fd)
        if os.path.samestat(os.fstat(fd), (tmp_path / "Inbox").stat()):
            database.execute(
                "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
                "WHERE datname = 'recovery'"
            )

    with patch("os.fsync", disconnect), pytest.raises(SystemExit) as stopped:
        telegram.run(incoming(text=command + TEXT))
    assert "баз" in str(stopped.value)
    (warning,) = telegram.replies
    assert "баз" in warning and "сохранена" not in warning
    (note,) = tmp_path.rglob("*.md")
    if command:
        assert_saved_task(note, TEXT)
    else:
        assert_saved_note(note, TEXT)
    inode = note.stat().st_ino
    telegram.run()
    if command:
        (reply,) = telegram.replies
        assert "Задача сохранена" in reply and note.name not in reply
    else:
        assert telegram.replies == ["✅ Заметка сохранена"]
    assert list(note.parent.iterdir()) == [note]
    assert note.stat().st_ino == inode


@pytest.mark.usefixtures("database")
def test_registration_io_error_stops_before_acknowledgement(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    telegram = Telegram(tmp_path, 200008)
    with (
        patch("os.urandom", side_effect=OSError("secret-marker")),
        pytest.raises(SystemExit) as stopped,
    ):
        telegram.run(incoming())
    assert telegram.offsets == [None]
    (warning,) = telegram.replies
    assert "сохранена" not in warning and "Проверьте" in warning
    assert not list(tmp_path.iterdir())
    assert "secret-marker" not in caplog.text + str(stopped.value)
    telegram.run(incoming())
    assert telegram.offsets == [None, 2]
    (note,) = tmp_path.rglob("*.md")
    assert_saved_note(note, TEXT)


def test_database_loss_during_startup_warns_owner_before_polling(
    database: psycopg.Connection[tuple[object, ...]], tmp_path: Path
) -> None:
    telegram = Telegram(tmp_path, 200009)

    def disconnect() -> None:
        database.execute("ALTER DATABASE recovery ALLOW_CONNECTIONS false")

    telegram.on_get_me = disconnect
    with pytest.raises(SystemExit) as stopped:
        telegram.run()
    assert "баз" in str(stopped.value)
    assert not telegram.offsets
    (warning,) = telegram.replies
    assert "Проверьте" in warning and "баз" in warning and "сохранена" not in warning


def test_lost_session_and_interrupted_retry_do_not_create_false_conflict(
    database: psycopg.Connection[tuple[object, ...]], tmp_path: Path
) -> None:
    telegram = Telegram(tmp_path, 200010)
    retry = Telegram(tmp_path, 200010)
    link = os.link

    def lose_session(src: str, dst: str, *, dst_dir_fd: int) -> None:
        if dst.endswith(".md"):
            database.execute(
                "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
                "WHERE datname = 'recovery'"
            )
            with (
                patch("os.link", link),
                fail_directory_sync(tmp_path / "Inbox", asyncio.CancelledError()),
            ):
                retry.run()
            assert not retry.replies
        link(src, dst, dst_dir_fd=dst_dir_fd)

    with patch("os.link", lose_session), pytest.raises(SystemExit):
        telegram.run(incoming())
    (note,) = (tmp_path / "Inbox").iterdir()
    assert_saved_note(note, TEXT)
    assert all("сохранена" not in reply for reply in telegram.replies)
    telegram.run()
    assert telegram.replies == ["✅ Заметка сохранена"]
    assert list(note.parent.iterdir()) == [note]


@pytest.mark.usefixtures("database")
def test_registered_task_and_note_are_complete_before_each_reply(
    tmp_path: Path,
) -> None:
    assert_task_and_note(tmp_path, DATABASE + " dbname=recovery")


@pytest.mark.usefixtures("database")
def test_task_survives_restart_and_redelivery_after_owner_edit(tmp_path: Path) -> None:
    vault = tmp_path / "pending"
    telegram = Telegram(vault, 200011)
    body = "/note Изучить Rust\n  https://example.invalid/\n\n  secret-marker  "
    update = incoming(text=f"/task\n{body}")
    telegram.run(update)
    (warning,) = telegram.replies
    assert "Проверьте" in warning and "сохранена" not in warning
    assert not vault.exists()

    vault.mkdir()
    telegram.run()
    (task,) = vault.rglob("*.md")
    task_id = assert_saved_task(task, body)
    (reply,) = telegram.replies
    assert task.name not in reply and "Задача сохранена" in reply

    edited = task.read_bytes().replace(b"status: active", b"status: cancelled")
    assert edited != task.read_bytes()
    moved = task.rename(vault / "edited.md")
    moved.write_bytes(edited)
    telegram.run(update)
    (reply,) = telegram.replies
    assert str(task_id) not in reply and "Задача" in reply and task.name not in reply
    assert list(vault.rglob("*.md")) == [moved]
    assert moved.read_bytes() == edited

    telegram.run(incoming(message_id=3, text=f"/task\n{body}"))
    (other,) = set(vault.rglob("*.md")) - {moved}
    assert assert_saved_task(other, body) != task_id


@pytest.mark.usefixtures("database")
def test_scheduler_io_error_does_not_cancel_registration(
    tmp_path: Path,
) -> None:
    telegram = Telegram(tmp_path, 200015)
    with patch("second_brain.bot.send_due", side_effect=OSError("disk")) as due:
        telegram.run(incoming())
    due.assert_awaited()
    assert telegram.offsets == [None, 2]
    (note,) = tmp_path.rglob("*.md")
    assert_saved_note(note, TEXT)


@pytest.mark.usefixtures("database")
def test_voice_registration_io_error_stops_before_download(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    telegram = Telegram(vault, 200014)
    telegram.env.update(
        VOICE_PYTHON="/python",
        VOICE_MODEL_DIR="/model",
        VOICE_SPOOL_DIR=str(tmp_path / "spool"),
    )
    voice = {"file_id": "voice-file", "file_unique_id": "one", "duration": 4}
    with (
        patch("os.urandom", side_effect=OSError("secret-marker")),
        patch.object(Bot, "download") as download,
        pytest.raises(SystemExit) as stopped,
    ):
        telegram.run(incoming(text=None, voice=voice))
    assert telegram.offsets == [None]
    download.assert_not_awaited()
    (warning,) = telegram.replies
    assert "Проверьте" in warning and "сохранена" not in warning
    assert not list(vault.iterdir())
    assert "secret-marker" not in caplog.text + str(stopped.value)


def test_database_outage_does_not_acknowledge_replies(
    database: psycopg.Connection[tuple[object, ...]], tmp_path: Path
) -> None:
    telegram = Telegram(tmp_path, 200020)

    def disconnect() -> None:
        database.execute("ALTER DATABASE recovery ALLOW_CONNECTIONS false")

    telegram.on_receive = disconnect
    try:
        with pytest.raises(SystemExit):
            telegram.run(incoming(message_id=3, reply_to_message=incoming().message))
        assert telegram.offsets == [None] and "баз" in telegram.replies[-1]
    finally:
        database.execute("ALTER DATABASE recovery ALLOW_CONNECTIONS true")
