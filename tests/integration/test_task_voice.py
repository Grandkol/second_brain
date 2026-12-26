import asyncio
import logging
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from shutil import copytree
from threading import Event
from unittest.mock import patch

import pytest
from aiogram import Bot

from second_brain.reminders import send_due
from second_brain.voice import Speech
from tests.integration.scenario import DB, Scenario
from tests.integration.test_task_batches import task_files
from tests.integration.test_task_personal_time import answer
from tests.integration.test_task_privacy import Recognizer
from tests.test_capture import OWNER, incoming

pytestmark = pytest.mark.usefixtures("database")

AUDIO = b"synthetic Ogg voice"
VOICE = {"file_id": "voice-file", "file_unique_id": "one", "duration": 4}


def speak(app: Scenario, message_id: int = 3, /, **fields: object) -> None:
    app.feed(
        incoming(text=None, date=app.sent, message_id=message_id, voice=VOICE, **fields)
    )


def test_owner_voice_and_text_have_same_schedule(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    phrase = "Завтра вечером позвонить"
    app = Scenario(vault, speech=Speech(tmp_path / "spool", lambda audio: phrase))
    app.message("/settings вечером 21:00", 1)
    app.message(phrase)
    with patch.object(Bot, "download") as download:
        download.return_value = BytesIO(AUDIO)
        speak(
            app, **{"from": {"id": OWNER + 1, "is_bot": False, "first_name": "Guest"}}
        )
        speak(app, chat={"id": OWNER, "type": "group"})
        download.assert_not_awaited()
        speak(app)
        speak(app)
        app.restart()
        download.assert_awaited_once()
    assert phrase in app.messages[-2].text
    files = list(vault.rglob("*.md"))
    assert len(files) == 2 and not list(vault.rglob("*.ogg"))
    for path in files:
        text = path.read_text()
        assert text.endswith(phrase)
        assert "2026-10-06T21:00" in text and "Europe/Moscow" in text
    assert (
        sum(
            msg.text.startswith("🔔 Сейчас · 21:00") and "позвонить" in msg.text
            for msg in app.tick("2026-10-06T18:00+00:00")
        )
        == 2
    )


def test_private_note_links_one_private_original_and_setting_survives_restart(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    spool = tmp_path / "spool"
    phrase = "Заметка о туманности"
    app = Scenario(vault, speech=Speech(spool, lambda audio: phrase))
    app.message("/save_private", 1)
    with patch.object(Bot, "download", side_effect=lambda *a, **k: BytesIO(AUDIO)):
        speak(app)
        speak(app)
        app.restart()
        peer = copytree(vault, tmp_path / "peer")
        (original,) = peer.rglob("*.ogg")
        (note,) = peer.rglob("*.md")
        assert (
            original.read_bytes() == AUDIO and original.with_name(".private").exists()
        )
        assert "private: true" in note.read_text() and phrase in note.read_text()
        assert f"[[{original.relative_to(peer)}]]" in note.read_text()
        assert not list(spool.iterdir())
        assert "никогда" in app.message("/settings голос никогда", 4).text
        app.restart()
        speak(app, 5)
    assert len(list(vault.rglob("*.md"))) == 2 and len(list(vault.rglob("*.ogg"))) == 1
    assert not list(spool.iterdir())


def test_private_spoken_plan_can_be_cancelled_edited_and_confirmed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    spool = tmp_path / "spool"
    phrase = "Завтра в десять позвонить, в четырнадцать забрать заказ, вечером купить продукты."
    fast = Recognizer()
    app = Scenario(vault, speech=Speech(spool, lambda audio: phrase), fast=fast)
    app.message("/settings голос всегда", 1)
    app.message("/private_on", 2)
    with patch.object(Bot, "download", side_effect=lambda *a, **k: BytesIO(AUDIO)):
        speak(app)
        first = app.messages[-1]
        assert "10:00" in first.text and "14:00" in first.text
        app.click(first, "Отмена")
        assert not list(spool.iterdir()) and not list(vault.rglob("*.ogg"))
        speak(app, 4)
        assert phrase in app.messages[-2].text
        app.click(app.messages[-1], "Изменить 2")
        answer(app, "в 15 забрать посылку", 100 + len(app.messages))
        preview = app.messages[-1]
        assert "15:00" in preview.text and not list(vault.rglob("*.md"))
        app.restart()
        app.click(preview, "Создать все")
        app.click(preview, "Создать все")
        speak(app, 4)
    app.restart()
    assert not list(spool.iterdir())
    (audio,) = vault.rglob("*.ogg")
    tasks = task_files(vault)
    assert len(tasks) == 3 and {item["due"] for item in tasks.values()} == {
        "2026-10-06T10:00",
        "2026-10-06T15:00",
        "2026-10-06T20:00",
    }
    for item in tasks.values():
        assert item["private"] is True and item["original_message"] == phrase
        assert audio.name in str(item["audio_link"])
    assert not fast.calls and "забрать" not in caplog.text


def test_private_retry_uses_the_same_recording_and_settings_after_midnight(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    spool = tmp_path / "spool"
    heard = []
    phrase = "Завтра вечером позвонить"

    def transcribe(data: bytes) -> str:
        heard.append(data)
        if len(heard) == 1:
            raise OSError("sensitive-audio")
        return phrase

    fast = Recognizer()
    app = Scenario(vault, speech=Speech(spool, transcribe), fast=fast)
    app.now = app.sent
    app.message("/settings вечером 21:00", 1)
    app.message("/save_private", 2)
    with patch.object(Bot, "download", return_value=BytesIO(AUDIO)) as download:
        speak(app)
        warning = app.messages[-1]
        assert "24" in warning.text and not list(vault.rglob("*.md"))
        (cached,) = spool.iterdir()
        assert cached.read_bytes() == AUDIO and cached.stat().st_mode & 0o077 == 0
        app.restart()
        app.now += timedelta(hours=1)
        app.sent = app.now
        app.message("/settings вечером 22:00", 4)
        app.message("/settings 10:00 Asia/Tokyo", 5)
        app.click(warning, "Повторить", sender=OWNER + 1)
        app.click(warning, "Повторить", group=True)
        assert heard == [AUDIO]
        app.click(warning, "Повторить")
        app.click(warning, "Повторить")
        app.restart()
        assert heard == [AUDIO, AUDIO] and download.await_count == 1
    task = app.read()
    assert task["due"] == "2026-10-06T21:00" and task["timezone"] == "Europe/Moscow"
    assert task["private"] is True and not list(spool.iterdir()) and not fast.calls
    assert phrase not in caplog.text and "sensitive-audio" not in caplog.text


@pytest.mark.parametrize("restart", [False, True], ids=["exact", "outage"])
def test_failed_retry_never_extends_retention_or_removes_saved_files(
    tmp_path: Path, restart: bool
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    spool = tmp_path / "spool"
    attempts = []

    def transcribe(data: bytes) -> str:
        attempts.append(data)
        if len(attempts) == 1:
            return "Заметка о туманности"
        raise ValueError("unreadable")

    app = Scenario(vault, speech=Speech(spool, transcribe))
    app.message("Завтра вечером позвонить", 1)
    with patch.object(
        Bot, "download", side_effect=lambda *a, **k: BytesIO(AUDIO)
    ) as download:
        speak(app, 2)
        original = {p: p.read_bytes() for p in vault.rglob("*") if p.is_file()}
        assert len(original) >= 3
        speak(app)
        warning = app.messages[-1]
        app.now += timedelta(hours=24) - timedelta(seconds=1)
        app.restart()
        app.click(warning, "Повторить")
        last = app.messages[-1]
        assert list(spool.iterdir()) and attempts == [AUDIO] * 3
        app.now += timedelta(hours=12) if restart else timedelta(seconds=1)
        if restart:
            app.restart()
            assert not list(spool.iterdir())
        app.click(last, "Повторить")
        assert "истёк" in app.messages[-1].text
        speak(app)
        assert (
            not list(spool.iterdir())
            and attempts == [AUDIO] * 3
            and download.await_count == 2
        )
        assert all(p.read_bytes() == data for p, data in original.items())


def test_control_signal_arrives_during_recognition_and_bad_hour_needs_correction(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    started = Event()
    release = Event()

    def transcribe(data: bytes) -> str:
        started.set()
        if not release.wait(5):
            raise TimeoutError
        return "Завтра в двадцать пять купить хлеб."

    app = Scenario(vault, speech=Speech(tmp_path / "spool", transcribe))
    app.message("Завтра в 01:00 проверить сервер", 1)

    async def concurrent() -> None:
        job = asyncio.create_task(
            app.dispatcher.feed_update(
                app.bot, incoming(text=None, date=app.sent, voice=VOICE)
            )
        )
        try:
            assert await asyncio.to_thread(started.wait, 5)
            app.now += timedelta(minutes=30)
            await send_due(app.bot, OWNER, app.vault, DB, app.now)
            assert "проверить сервер" in app.messages[-1].text and not job.done()
        finally:
            release.set()
            await job

    with (
        patch.object(Bot, "download", return_value=BytesIO(AUDIO)),
        patch.object(app.bot.session, "make_request", side_effect=app.exchange),
    ):
        asyncio.run(concurrent())
    assert "Такого времени нет" in app.messages[-1].text
    answer(app, "в 15", 100 + len(app.messages))
    assert "06.10.2026 15:00" in app.messages[-1].text


def test_recheck_source_after_failure_and_keep_unknown_replies_local(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    vault = tmp_path / "server"
    vault.mkdir()
    phrase = "Материал"
    heard = []

    def transcribe(data: bytes) -> str:
        heard.append(data)
        if len(heard) == 1:
            raise OSError()
        return phrase

    fast = Recognizer()
    fast.response = {"kind": "note"}
    app = Scenario(vault, speech=Speech(tmp_path / "spool", transcribe), fast=fast)
    app.message("/note Источник", 1)
    (source,) = vault.rglob("*.md")
    with patch.object(Bot, "download", side_effect=lambda *a, **k: BytesIO(AUDIO)):
        speak(app, 2, reply_to_message=incoming(message_id=1).message)
        warning = app.messages[-1]
        source.write_text(
            source.read_text().replace(
                "source: telegram", "source: telegram\nprivate: true"
            )
        )
        app.restart()
        app.click(warning, "Повторить")
        speak(app, 3, reply_to_message=incoming(message_id=404).message)
        speak(app, 4, reply_to_message=incoming(message_id=3).message)
        assert not fast.calls and len(list(vault.rglob("*.md"))) == 4
        assert all("private: true" in p.read_text() for p in vault.rglob("*.md"))
        fast.on_retry = lambda: None
        speak(app, 5)
        assert fast.requests == [(phrase, app.sent, "Europe/Moscow")] * 2
        assert phrase not in caplog.text and AUDIO.decode() not in caplog.text


def test_confirmed_plan_retries_original_without_following_symlinks(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    spool = tmp_path / "spool"
    outside = tmp_path / "outside"
    outside.mkdir()
    phrase = "Завтра в 10 позвонить, в 14 забрать заказ"
    app = Scenario(vault, speech=Speech(spool, lambda audio: phrase))
    app.message("/settings голос всегда", 1)
    with patch.object(Bot, "download", return_value=BytesIO(AUDIO)) as download:
        speak(app)
        preview = app.messages[-1]
        blocked = vault / "Голос"
        blocked.symlink_to(outside, target_is_directory=True)
        app.click(preview, "Создать все")
        warning = app.messages[-1]
        assert "24" in warning.text and not list(outside.iterdir())
        blocked.unlink()
        app.restart()
        app.click(warning, "Повторить")
        download.assert_awaited_once()
        assert len(task_files(vault)) == 2 and len(list(vault.rglob("*.ogg"))) == 1
        assert not list(spool.iterdir())


def test_spoken_minutes_require_confirmation_instead_of_rounding(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    phrase = "Завтра в десять тридцать позвонить."
    app = Scenario(vault, speech=Speech(tmp_path / "spool", lambda audio: phrase))
    with patch.object(Bot, "download", return_value=BytesIO(AUDIO)):
        speak(app)
    assert "Уточните" in app.messages[-1].text and not list(vault.rglob("*.md"))
    answer(app, "10:30", 100 + len(app.messages))
    assert app.read()["due"] == "2026-10-06T10:30" and app.read()["body"] == phrase
