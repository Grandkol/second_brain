from datetime import timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pytest
from aiogram import Bot

from second_brain.voice import Speech
from tests.integration.scenario import Scenario
from tests.integration.test_task_batches import task_files
from tests.integration.test_task_personal_time import answer
from tests.integration.test_task_privacy import Recognizer
from tests.integration.test_task_voice import AUDIO, speak
from tests.test_capture import incoming

pytestmark = pytest.mark.usefixtures("database")

PLAN = "Завтра в 10 позвонить, в 14 забрать заказ, вечером купить продукты"


def respond(app: Scenario, prompt: int, number: int = 4) -> None:
    speak(app, number, reply_to_message=incoming(message_id=prompt).message)


@pytest.mark.parametrize(
    "correction",
    [
        "В пятнадцать.",
        "В 15-0. 0.",
        "15-0.0.",
        "В 15-00.",
        "В пятнадцать ноль-ноль",
        "Пятнадцать тире ноль. Ноль.",
        "15-0-0",
        "В 15-0-0.",
    ],
    ids=[
        "hour",
        "split-zero",
        "short",
        "dash",
        "words",
        "spoken-dash",
        "split-dashes",
        "full-dashes",
    ],
)
def test_voice_time_only_edit_keeps_task_and_original_audio(
    tmp_path: Path, correction: str
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    spool = tmp_path / "spool"
    fast = Recognizer()
    phrases = iter([PLAN, correction])
    app = Scenario(vault, speech=Speech(spool, lambda _: next(phrases)), fast=fast)
    app.message("/settings голос всегда", 1)
    app.message("/private_on", 2)
    with patch.object(
        Bot, "download", side_effect=[BytesIO(AUDIO), BytesIO(b"correction")]
    ) as download:
        speak(app)
        app.click(app.messages[-1], "Изменить 2")
        prompt = 100 + len(app.messages)
        app.restart()
        respond(app, prompt)
        preview = app.messages[-1]
        assert correction in app.messages[-2].text
        assert (
            "15:00" in preview.text
            and "забрать заказ" in preview.text
            and "🔒" in preview.text
        )
        assert not list(vault.rglob("*.md")) and not list(vault.rglob("*.ogg"))
        assert len(list(spool.glob("*.ogg"))) == 1
        app.restart()
        respond(app, prompt)
        app.click(preview, "Создать все")
        app.click(preview, "Создать все")
        assert download.await_count == 2
    tasks = task_files(vault)
    assert [tasks[item]["due"] for item in PLAN.split(", ")] == [
        "2026-10-06T10:00",
        "2026-10-06T15:00",
        "2026-10-06T20:00",
    ]
    assert all(t["private"] and t["original_message"] == PLAN for t in tasks.values())
    (audio,) = vault.rglob("*.ogg")
    assert audio.read_bytes() == AUDIO and not list(spool.iterdir()) and not fast.calls


@pytest.mark.parametrize(
    "phrase",
    [
        "15-0",
        "В 15-0.",
        "Пятнадцать тире ноль.",
        "В 15-17.",
        "Неразборчиво.",
        "В 25-00.",
    ],
    ids=["single", "prefixed", "words", "range", "unknown", "invalid-hour"],
)
def test_uncertain_voice_edit_requests_text_without_changing_row(
    tmp_path: Path, phrase: str
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    fast = Recognizer()
    app = Scenario(
        vault, speech=Speech(tmp_path / "spool", lambda _: phrase), fast=fast
    )
    app.click(app.message(PLAN), "Изменить 2")
    with patch.object(Bot, "download", return_value=BytesIO(AUDIO)):
        respond(app, 102)
    assert phrase in app.messages[-2].text
    assert "текстом" in app.messages[-1].text and not list(vault.rglob("*.md"))
    prompt = 100 + len(app.messages)
    app.restart()
    answer(app, "в 16", prompt)
    app.click(app.messages[-1], "Создать все")
    assert task_files(vault)["в 14 забрать заказ"]["due"] == "2026-10-06T16:00"
    assert not list(vault.rglob("*.ogg")) and not fast.calls


@pytest.mark.parametrize("reason", ["cancel", "replaced", "mode", "expired"])
def test_stale_voice_reply_does_not_disclose_or_create(
    tmp_path: Path, reason: str
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    fast = Recognizer()
    heard = []

    def transcribe(data: bytes) -> str:
        heard.append(data)
        if len(heard) == 1:
            raise OSError()
        return PLAN if len(heard) == 2 else "Скрытый текст"

    app = Scenario(vault, speech=Speech(tmp_path / "spool", transcribe), fast=fast)
    app.message("/private_on", 1)
    with patch.object(
        Bot, "download", side_effect=lambda *a, **k: BytesIO(AUDIO)
    ) as download:
        speak(app)
        app.click(app.messages[-1], "Повторить")
        app.click(app.messages[-1], "Изменить 2")
        prompt = 100 + len(app.messages)
        if reason == "cancel":
            app.click(app.messages[-1], "Отмена")
        elif reason == "replaced":
            answer(app, "в 16", prompt)
        elif reason == "mode":
            app.message("/private_off", 5)
        else:
            app.now += timedelta(hours=24)
        app.restart()
        start = len(app.messages)
        respond(app, prompt, 7)
        app.restart()
        assert download.await_count == 1 and len(heard) == 2
        assert all(
            "Скрытый" not in msg.text and "заказ" not in msg.text
            for msg in app.messages[start:]
        )
    assert (
        not list(vault.rglob("*.md"))
        and not list(vault.rglob("*.ogg"))
        and not fast.calls
    )


def test_voice_time_corrects_new_and_existing_date_prompts(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    phrases = iter(["В пятнадцать ноль-ноль.", "В 16-0-0."])
    fast = Recognizer()
    app = Scenario(
        vault, speech=Speech(tmp_path / "spool", lambda _: next(phrases)), fast=fast
    )
    initial = "Завтра в 25 позвонить"
    app.message(initial)
    with patch.object(Bot, "download", side_effect=lambda *a, **k: BytesIO(AUDIO)):
        respond(app, 101)
        assert app.read()["body"] == initial and app.read()["due"] == "2026-10-06T15:00"
        app.click(app.messages[-1], "Выбрать дату")
        prompt = 100 + len(app.messages)
        app.restart()
        respond(app, prompt, 5)
        preview = app.messages[-1]
        assert "16:00" in preview.text and app.read()["due"] == "2026-10-06T15:00"
        app.click(preview, "Применить")
        respond(app, prompt, 6)
        assert app.read()["due"] == "2026-10-06T16:00"
        assert not list(vault.rglob("*.ogg")) and not fast.calls


def test_voice_retry_updates_existing_edit_after_restart(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    spool = tmp_path / "spool"
    fast = Recognizer()
    phrases = iter(["", "В пятнадцать забрать посылку."])
    app = Scenario(vault, speech=Speech(spool, lambda _: next(phrases)), fast=fast)
    app.click(app.message(PLAN), "Изменить 2")
    with patch.object(Bot, "download", return_value=BytesIO(AUDIO)) as download:
        respond(app, 102)
        warning = app.messages[-1]
        assert "текстом" in warning.text and "24" in warning.text
        app.restart()
        app.click(warning, "Повторить")
        preview = app.messages[-1]
        assert "забрать посылку" in preview.text and "15:00" in preview.text
        assert not list(vault.rglob("*.md")) and not list(spool.iterdir())
        app.click(warning, "Повторить")
        app.click(preview, "Создать все")
        download.assert_awaited_once()
    tasks = task_files(vault)
    assert (
        len(tasks) == 3
        and tasks["В пятнадцать забрать посылку."]["original_text"]
        == "в 14 забрать заказ"
    )
    assert not list(vault.rglob("*.ogg")) and not fast.calls
