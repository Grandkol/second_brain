import asyncio
import os
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from aiogram import Bot

from second_brain.voice import Speech
from tests.integration.scenario import Scenario
from tests.integration.test_task_batches import task_files
from tests.integration.test_task_voice import AUDIO, speak

pytestmark = pytest.mark.usefixtures("database")


@pytest.mark.parametrize("hours", [1, 24])
def test_voice_resume_confirmed_batch_after_partial_storage(
    tmp_path: Path, hours: int
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    spool = tmp_path / "spool"
    phrase = "Завтра в 10 позвонить, в 14 забрать заказ"
    app = Scenario(vault, speech=Speech(spool, lambda _: phrase))
    app.message("/settings голос всегда", 1)
    app.message("/save_private", 2)
    link = os.link

    def interrupt(*args: Any, **kwargs: Any) -> None:
        if list(vault.rglob("*.md")):
            raise OSError("disk")
        link(*args, **kwargs)

    with patch.object(Bot, "download", return_value=BytesIO(AUDIO)) as download:
        with patch("os.link", side_effect=interrupt):
            speak(app)
        (first,) = vault.rglob("*.md")
        first.write_text(first.read_text() + " в офис")
        original = first.read_bytes()
        app.now += timedelta(hours=hours)
        app.restart()
        download.assert_awaited_once()
    (audio,) = vault.rglob("*.ogg")
    tasks = task_files(vault)
    assert len(tasks) == 2 and first.read_bytes() == original
    assert all(
        t["private"] and audio.name in str(t["audio_link"]) for t in tasks.values()
    )
    assert not list(spool.iterdir())


def test_cleanup_during_telegram_retry_download(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    spool = tmp_path / "spool"
    heard = []

    def transcribe(data: bytes) -> str:
        heard.append(data)
        return "Заметка о туманности"

    app = Scenario(vault, speech=Speech(spool, transcribe))
    with patch.object(Bot, "download", side_effect=OSError):
        speak(app)
    warning = app.messages[-1]
    app.now += timedelta(hours=24) - timedelta(seconds=1)

    async def delayed(file_id: str) -> BytesIO:
        app.now += timedelta(seconds=1)
        await asyncio.to_thread(app.restart)
        return BytesIO(AUDIO)

    with patch.object(Bot, "download", side_effect=delayed):
        app.click(warning, "Повторить")
    app.restart()
    assert not list(spool.iterdir()) and not heard and not list(vault.rglob("*.md"))


@pytest.mark.parametrize("retry_button", [True, False])
def test_lost_voice_response_keeps_retry(tmp_path: Path, retry_button: bool) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    phrase = "Завтра в 10 позвонить"
    attempts = []

    def transcribe(data: bytes) -> str:
        attempts.append(data)
        if retry_button and len(attempts) == 1:
            raise OSError()
        return phrase

    app = Scenario(vault, speech=Speech(tmp_path / "spool", transcribe))
    with patch.object(Bot, "download", return_value=BytesIO(AUDIO)) as download:
        with patch.object(app, "exchange", side_effect=OSError):
            if retry_button:
                with pytest.raises(OSError):
                    speak(app)
            else:
                speak(app)
        app.restart()
        if retry_button:
            assert app.messages and "24" in app.messages[-1].text
            app.click(app.messages[-1], "Повторить")
        else:
            speak(app)
            assert not app.messages
        download.assert_awaited_once()
        assert app.read()["body"] == phrase


def test_restart_delivers_while_voice_is_blocked(tmp_path: Path) -> None:
    import subprocess
    from threading import Event

    from aiogram.methods import GetMe, GetUpdates, SendMessage
    from aiogram.types import User

    from second_brain.bot import run_bot
    from tests.integration.scenario import DB
    from tests.test_capture import OWNER

    vault = tmp_path / "server"
    vault.mkdir()
    spool = tmp_path / "spool"

    def interrupt(data: bytes) -> str:
        raise asyncio.CancelledError

    app = Scenario(vault, speech=Speech(spool, interrupt))
    app.message("Завтра в 01:00 проверить сервер", 1)
    with (
        patch.object(Bot, "download", return_value=BytesIO(AUDIO)),
        pytest.raises(asyncio.CancelledError),
    ):
        speak(app)
    delivered = Event()

    def transcribe(
        *args: object, **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        app.now += timedelta(minutes=30)
        assert delivered.wait(4)
        return subprocess.CompletedProcess(
            ["python"], 0, stdout="Заметка о туманности".encode()
        )

    async def exchange(bot: Bot, method: object, **kwargs: object) -> object:
        if isinstance(method, GetMe):
            return User(id=bot.id, is_bot=True, first_name="Test")
        if isinstance(method, GetUpdates):
            raise asyncio.CancelledError
        if isinstance(method, SendMessage) and "проверить сервер" in method.text:
            delivered.set()
        return await app.exchange(bot, method)

    with (
        patch.dict(
            os.environ,
            VOICE_PYTHON="/python",
            VOICE_MODEL_DIR="/model",
            VOICE_SPOOL_DIR=str(spool),
        ),
        patch("subprocess.run", side_effect=transcribe),
        patch.object(app.bot.session, "make_request", side_effect=exchange),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(run_bot(app.bot, OWNER, vault, DB, clock=lambda: app.now))
    assert delivered.is_set() and len(list(vault.rglob("*.md"))) == 2


def test_private_voice_action_uses_original_time_and_confirmation(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_privacy import Recognizer

    vault = tmp_path / "server"
    vault.mkdir()
    spool = tmp_path / "spool"
    phrases = iter(["Напомни об отчёте ещё раз через час", "Я уже оплатил интернет"])
    fast = Recognizer()
    app = Scenario(vault, speech=Speech(spool, lambda _: next(phrases)), fast=fast)
    app.now = app.sent + timedelta(minutes=20)
    app.message("/private_on", 1)
    app.message("/task Подготовить отчёт завтра в 14")
    with patch.object(Bot, "download", side_effect=lambda *a, **k: BytesIO(AUDIO)):
        speak(app)
        preview = app.messages[-1]
        assert (
            "🔒" in preview.text
            and "00:30" in preview.text
            and "Добавить напоминание" in preview.text
        )
        assert app.read()["due"] == "2026-10-06T14:00"
        app.restart()
        speak(app)
        app.click(preview, "Подтвердить")
        app.click(preview, "Подтвердить")
        assert len(app.tick("2026-10-05T21:30Z")) == 1
        app.message("/task Оплатить интернет", 4)
        speak(app, 5)
        done = app.messages[-1]
        assert "выполненной" in done.text and len(task_files(vault)) == 2
        app.message("/private_off", 6)
        app.click(done, "Подтвердить")
        assert task_files(vault)["Оплатить интернет"]["status"] == "active"
        assert not fast.calls and not list(spool.iterdir())


def test_private_voice_action_does_not_transfer_to_ordinary_dialog(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    phrase = "Я уже оплатил интернет"
    app = Scenario(vault, speech=Speech(tmp_path / "spool", lambda _: phrase))
    app.message("/private_on", 1)
    app.message("/task Оплатить интернет")
    with patch.object(Bot, "download", side_effect=OSError):
        speak(app)
    warning = app.messages[-1]
    app.message("/private_off", 4)
    start = len(app.messages)
    with patch.object(Bot, "download", return_value=BytesIO(AUDIO)):
        app.click(warning, "Повторить")
    assert all("интернет" not in msg.text for msg in app.messages[start:])
    assert app.read()["status"] == "active"


@pytest.mark.parametrize("voice", [True, False])
@pytest.mark.parametrize(
    ("phrase", "expected"),
    [
        ("Позвонить в два банка завтра", "2026-10-06"),
        ("Разложить книги в два ряда", None),
        ("Завтра в десять часов тридцать минут позвонить", "2026-10-06T10:30"),
    ],
    ids=["quantity-day", "quantity", "minutes"],
)
def test_spoken_quantity_or_full_minutes(
    tmp_path: Path, voice: bool, phrase: str, expected: str | None
) -> None:
    from tests.integration.test_task_personal_time import answer

    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault, speech=Speech(tmp_path / "spool", lambda _: phrase))
    if voice:
        with patch.object(Bot, "download", return_value=BytesIO(AUDIO)):
            speak(app)
    else:
        app.message(phrase)
    if "минут" in phrase:
        assert "Уточните" in app.messages[-1].text and not list(vault.rglob("*.md"))
        answer(app, "10:30", app.ids[id(app.messages[-1])])
    assert app.read().get("due") == expected and app.read()["body"] == phrase
