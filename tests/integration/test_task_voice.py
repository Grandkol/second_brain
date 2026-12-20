from io import BytesIO
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from aiogram import Bot

from second_brain.voice import Speech
from tests.integration.scenario import Scenario
from tests.integration.test_task_batches import task_files
from tests.test_capture import OWNER, incoming

pytestmark = pytest.mark.usefixtures("database")

AUDIO = b"synthetic Ogg voice"
VOICE = {"file_id":"voice-file", "file_unique_id":"one", "duration":4}


def speak(app: Scenario, message_id: int=3, **fields:object) -> None:
    app.feed(incoming(text=None, date=app.sent, message_id=message_id, voice=VOICE, **fields))


def test_owner_voice_and_text_have_same_schedule(tmp_path:Path)->None:
    vault=tmp_path/"server"
    vault.mkdir()
    phrase="Завтра вечером позвонить"
    app=Scenario(vault,speech=Speech(tmp_path/"spool",lambda audio: phrase))
    app.message("/settings вечером 21:00",1)
    app.message(phrase)
    with patch.object(Bot,"download") as download:
        download.return_value=BytesIO(AUDIO)
        speak(app,**{"from":{"id":OWNER+1,"is_bot":False,"first_name":"Guest"}})
        speak(app,chat={"id":OWNER,"type":"group"})
        download.assert_not_awaited()
        speak(app)
        speak(app)
        app.restart()
        download.assert_awaited_once()
    assert phrase in app.messages[-2].text
    files=list(vault.rglob("*.md"))
    assert len(files)==2 and not list(vault.rglob("*.ogg"))
    for path in files:
        text=path.read_text()
        assert text.endswith(phrase)
        assert "2026-10-06T21:00" in text and "Europe/Moscow" in text
    assert sum(phrase in msg.text and "Сводка" not in msg.text for msg in app.tick("2026-10-06T18:00+00:00"))==2
