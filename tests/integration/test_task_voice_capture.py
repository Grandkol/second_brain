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
        observed.append((monotonic() - before, app.messages[start:], documents(server)))
        return BytesIO(AUDIO)

    with patch.object(Bot, "download", side_effect=download) as fetch:
        before = monotonic()
        speak(app)
        speak(app)
        fetch.assert_awaited_once()
    ((elapsed, (status,), files_before),) = observed
    assert elapsed <= 1 and not files_before
    assert (
        status.text == ("🔒 " if private else "") + "Принял голосовое. Расшифровываю…"
    )
    assert "Отменить" in visible(status)
    status, card = app.messages[start:]
    assert app.edits == [app.ids[id(status)]]
    assert (
        "✅" in card.text
        and ("🔒" in card.text) is private
        and ("Отменить всё" if number == "29" else "Отменить")
        in visible(card).splitlines()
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
    app.verified(number, before, status, card, cents=3 * len(wire.bodies))


CHANGES = {
    "name": ("Анне", "Алле"),
    "count": ("12", "20"),
    "unit": ("кг", "г"),
    "negation": ("не ", ""),
    "action": ("отправить", "купить"),
    "recipient": ("Анне", "для Анны"),
    "day": ("Завтра", "Послезавтра"),
    "hour": ("15", "16"),
    "repeat": ("Завтра", "Каждый день"),
    "signal": ("бумаги", "бумаги, напомни за час"),
    "revoked": ("12", "20"),
}


@pytest.mark.parametrize("change", CHANGES)
def test_speech_change_requires_choice(tmp_path: Path, change: str) -> None:
    original = "Завтра в 15 не отправить Анне 12 кг бумаги"
    change_from, change_to = CHANGES[change]
    changed = original.replace(change_from, change_to, 1)
    wire = ProviderCapture({"correction": changed})
    server = tmp_path / "server"
    server.mkdir()
    app = Scenario(
        server,
        provider=wire.provider("Fast"),
        speech=Speech(tmp_path / "spool", lambda _: original),
    )
    with patch.object(Bot, "download", return_value=BytesIO(AUDIO)):
        speak(app)
    question = app.messages[-1]
    assert (
        original in question.text and changed in question.text and not documents(server)
    )
    assert all(
        label in visible(question)
        for label in ("Оставить исходное", "Принять исправление", "Исправить")
    )
    if change in {"hour", "revoked"}:
        app.restart()
        if change == "revoked":
            app.message("/private_on", 5)
            app.message("/private_off", 6)
        app.click(question, "Принять исправление")
        app.click(question, "Принять исправление")
        if change == "hour":
            assert (
                app.read()["body"] == changed
                and app.read()["original_text"] == original
                and app.read()["due"] == "2026-10-06T16:00"
            )
        else:
            assert not documents(server) and changed not in app.messages[-1].text
    assert len(wire.bodies) == 1


@pytest.mark.parametrize("when", ["download", "transcript", "analysis"])
def test_stop_speech(tmp_path: Path, when: str) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from typing import Any

    paused, release = Event(), Event()

    def hold(stage: str) -> None:
        if stage == when:
            paused.set()
            assert release.wait(5)

    def transcribe(data: bytes) -> str:
        hold("transcript")
        return "Завтра в 15 проверить 12 от чётов"

    def download(file_id: str) -> BytesIO:
        hold("download")
        return BytesIO(AUDIO)

    class Wire(ProviderCapture):
        def exchange(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]:
            hold("analysis")
            return super().exchange(*args, **kwargs)

    wire = Wire({"correction": "Завтра в 15 проверить 12 отчётов"})
    server = tmp_path / "server"
    server.mkdir()
    spool = tmp_path / "spool"
    app = Scenario(
        server, provider=wire.provider("Fast"), speech=Speech(spool, transcribe)
    )
    owner = Scenario(server)
    with (
        ThreadPoolExecutor() as pool,
        patch.object(Bot, "download", side_effect=download),
    ):
        work = pool.submit(speak, app)
        try:
            assert paused.wait(5)
            (status,) = app.messages
            owner.ids.update(app.ids)
            owner.click(status, "Отменить")
            assert "отменена" in owner.messages[-1].text
        finally:
            release.set()
        work.result()
        owner.click(status, "Отменить")
        app.restart()
        speak(app)
    assert (
        app.messages == [status] and not documents(server) and not list(spool.iterdir())
    )
    assert len(wire.bodies) == int(when == "analysis")
    assert all(
        "проверить" not in msg.text for msg in app.tick("2026-10-06T15:00+03:00")
    )


@pytest.mark.parametrize("case", ["note", "shared", "changed", "list", "edited"])
def test_voice_undo_retains_shared_recordings(tmp_path: Path, case: str) -> None:
    from shutil import copyfile

    vault = tmp_path / "server"
    vault.mkdir()
    tasks = case in ("list", "edited")
    original = CASES["29" if tasks else "27"].text
    app = Scenario(vault, speech=Speech(tmp_path / "spool", lambda _: original))
    app.message("/settings голос всегда", 1)
    with patch.object(Bot, "download", return_value=BytesIO(AUDIO)):
        speak(app)
    card = app.messages[-1]
    desktop = copytree(vault, tmp_path / "desktop")
    (audio,) = vault.rglob("*.ogg")
    snapshot = documents(vault)
    if case == "shared":
        (vault / "Другая запись.md").write_text(f"![[{audio.name}]]")
    elif case == "changed":
        audio.write_bytes(b"edited")
    elif case == "edited":
        task = next(desktop.rglob("*.md"))
        task.write_text(task.read_text() + " ручная правка")
        copyfile(task, vault / task.relative_to(desktop))
    label = "Отменить всё" if tasks else "Отменить"
    app.click(card, label)
    app.restart()
    app.click(card, label)
    if tasks:
        files = documents(vault)
        assert audio.read_bytes() == AUDIO and len(files) == 2
        if case == "edited":
            assert "ручная правка" in str(files) and all(
                t["status"] == "active" for t in files.values()
            )
        else:
            assert all(t["status"] == "cancelled" for t in files.values())
            assert all(
                "ленту" not in msg.text and "макет" not in msg.text
                for msg in app.tick("2026-10-06T14:00+03:00")
            )
    elif case == "changed":
        assert audio.read_bytes() == b"edited" and documents(vault) == snapshot
    else:
        assert not list((vault / "Inbox").rglob("*.md")) and audio.exists() == (
            case == "shared"
        )
        app.click(app.messages[-1], "Восстановить")
        assert audio.read_bytes() == AUDIO and documents(vault / "Inbox") == snapshot


@pytest.mark.parametrize(
    "reason",
    [
        "private",
        "disabled",
        "refused",
        "budget",
        "past",
        "unclear",
        "midnight",
        "near",
        "late",
    ],
)
def test_speech_fallback_after_midnight(tmp_path: Path, reason: str) -> None:
    from datetime import timedelta
    from typing import Any

    from tests.integration.ai_stub import completed

    class Wire(ProviderCapture):
        def exchange(
            self,
            url: str,
            headers: dict[str, str],
            body: dict[str, Any],
            timeout: float,
        ) -> tuple[int, dict[str, Any]]:
            self.bodies.append(body)
            if reason == "late":
                app.now += timedelta(seconds=31)
                return completed({"correction": "Завтра проверить 20 отчётов"})
            if reason == "refused" or "JSON" not in body["input"][0]["content"]:
                return 400, {"error": {"code": "invalid_request_error"}}
            return completed(self.value)

    phrase = {
        "near": "Через 61 минуту проверить 12 от чётов",
        "past": "Через 20 минут проверить 12 от чётов",
        "unclear": "Завтра в неразборчиво проверить макет",
    }.get(reason, CASES["30"].text)
    wire = Wire({"correction": "Завтра проверить 12 отчётов"})
    server = tmp_path / "server"
    server.mkdir()

    def transcribe(data: bytes) -> str:
        if reason == "disabled":
            app.click(app.message("/ai", 5), "Отключить AI")
            app.click(app.messages[-1], "Включить AI")
        app.now += timedelta(hours=1, seconds=40 if reason == "near" else 0)
        return phrase

    app = Scenario(
        server,
        provider=wire.provider("Fast"),
        speech=Speech(tmp_path / "spool", transcribe),
    )
    app.now = app.sent
    if reason == "private":
        app.message("/save_private", 1)
    if reason == "budget":
        app.message("/budget 0,01", 1)
    with patch.object(Bot, "download", return_value=BytesIO(AUDIO)):
        speak(app)
        app.restart()
        speak(app)
    if reason in {"past", "unclear"}:
        assert not documents(server) and "Уточните" in app.messages[-1].text
        assert "Оставить исходное" not in visible(app.messages[-1])
    elif reason == "near":
        assert not wire.bodies and app.read()["due"] == "2026-10-06T00:31"
        (signal,) = app.tick("2026-10-06T00:31+03:00")
        assert "12 отчётов" in signal.text
    else:
        task = app.read()
        assert (
            task["due"] == "2026-10-06"
            and task["original_message"] == phrase
            and task["body"] == "Завтра проверить 12 отчётов"
        )
        assert task.get("private", False) is (reason in {"private", "disabled"})
    if reason in {"private", "budget", "disabled"}:
        assert not wire.bodies and "Резерв $0,00" in app.message("/budget", 4).text
    elif reason in {"refused", "midnight", "late"}:
        assert len(wire.bodies) == 1


@pytest.mark.parametrize("safe", [True, False])
def test_review_spoken_list(tmp_path: Path, safe: bool) -> None:
    original = "Завтра проверить 12 от чётов, купить чай"
    corrected = "Завтра проверить 12 отчётов" if safe else "Завтра проверить 20 отчётов"
    proposal = corrected + ", купить чай"
    wire = ProviderCapture({"correction": proposal})
    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(
        vault,
        provider=wire.provider("Fast"),
        speech=Speech(tmp_path / "spool", lambda _: original),
    )
    with patch.object(Bot, "download", return_value=BytesIO(AUDIO)):
        speak(app)
    assert len(wire.bodies) == 1
    if not safe:
        question = app.messages[-1]
        assert (
            original in question.text
            and proposal in question.text
            and not documents(vault)
        )
        app.click(question, "Принять исправление")
    files = documents(vault)
    assert set(files) == {corrected, "купить чай"}
    assert all(t["original_message"] == original for t in files.values())
    assert files[corrected]["due"] == "2026-10-06"
