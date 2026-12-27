from datetime import datetime
from io import BytesIO
from pathlib import Path
from shutil import copytree
from time import monotonic
from unittest.mock import patch

import pytest
from aiogram import Bot

from second_brain.voice import Speech
from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_mixed import ProviderCapture, documents
from tests.integration.test_task_sets import Case
from tests.integration.test_task_voice import AUDIO, speak

pytestmark = pytest.mark.usefixtures("database", "offline_ai")

CASES = {
    "27": Case("Заметка. На воде видны блики", {}),
    "28": Case(
        "Завтра в восемь утра купить молоко",
        {"Завтра в восемь утра купить молоко": "2026-10-06T08:00"},
    ),
    "29": Case(
        "Завтра в десять купить ленту, в четырнадцать забрать макет",
        {
            "Завтра в десять купить ленту": "2026-10-06T10:00",
            "в четырнадцать забрать макет": "2026-10-06T14:00",
        },
    ),
    "30": Case(
        "Завтра проверить 12 от чётов", {"Завтра проверить 12 отчётов": "2026-10-06"}
    ),
    "31": Case("Заметка. В наборе не 12, а 20 кистей", {}),
    "32": Case("Завтра купить глину", {"Завтра купить глину": "2026-10-06"}),
}


@pytest.mark.parametrize("number", CASES)
def test_voice_capture(tmp_path: Path, number: str) -> None:
    case = CASES[number]
    wire = ProviderCapture({"correction": "Завтра проверить 12 отчётов"})
    server = tmp_path / "server"
    server.mkdir()
    app = Scenario(
        server,
        provider=wire.provider("Fast"),
        speech=Speech(tmp_path / "spool", lambda _: case.text),
    )
    app.sent = app.now = datetime.fromisoformat("2026-10-05T18:00+03:00")
    private = number == "32"
    if private:
        app.message("/save_private", 1)
    start = len(app.messages)

    observed = []

    def download(file_id: str) -> BytesIO:
        observed.append((monotonic()-before,app.messages[start:],documents(server)))
        return BytesIO(AUDIO)

    with patch.object(Bot, "download", side_effect=download) as fetch:
        before = monotonic()
        speak(app)
        speak(app)
        fetch.assert_awaited_once()
    ((elapsed, (status,), files_before),) = observed
    assert elapsed <= 1 and not files_before
    assert status.text == ("🔒 " if private else "")+"Принял голосовое. Расшифровываю…"
    assert "Отменить" in visible(status)
    status, card = app.messages[start:]
    assert app.edits == [app.ids[id(status)]]
    assert (
        "✅" in card.text
        and ("🔒" in card.text) is private
        and "Отменить" in visible(card)
    )
    peer = copytree(server, tmp_path / "desktop")
    for vault in (server, peer):
        files = documents(vault)
        if not case.tasks:
            (audio,) = vault.rglob("*.ogg")
            assert audio.read_bytes() == AUDIO and list(files) == [
                case.text + f"\n\n![[{audio.relative_to(vault)}]]"
            ]
            assert next(iter(files.values())).get("type", "note") == "note"
        else:
            assert set(files) == set(case.tasks) and not list(vault.rglob("*.ogg"))
            for text, due in case.tasks.items():
                task = files[text]
                assert task.get("original_message", text) == case.text
                assert task["type"] == "task" and task["status"] == "active"
                assert task.get("private", False) is private and task["due"] == due
                assert task.get("reminders", []) == (
                    ["due"] if due and "T" in due else []
                )
                assert "source_id" not in task and text.split()[-1] in card.text
    for due in case.tasks.values():
        if due and "T" in due:
            (signal,) = [
                m for m in app.tick(due + "+03:00", workers=2) if "Сводка" not in m.text
            ]
            assert due[-5:] in signal.text and not app.tick(due + "+03:00")
    assert len(wire.bodies) == int(number == "30")
    if wire.bodies:
        (request,) = wire.bodies
        assert request["store"] is False and "JSON" in request["input"][0]["content"]
        assert (
            case.text in request["input"][1]["content"]
            and AUDIO.decode() not in str(request)
            and "voice-file" not in str(request)
        )
    assert ("$14,97" if wire.bodies else "$15,00") in app.message("/budget", 4).text
