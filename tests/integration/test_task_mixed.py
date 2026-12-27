import os
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest
from aiogram import Bot
from ruamel.yaml import YAML

from second_brain.ai import Model, Provider
from second_brain.voice import Speech
from tests.integration.ai_stub import completed
from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_batches import registered_plan
from tests.integration.test_task_natural_dates import december
from tests.integration.test_task_personal_time import answer
from tests.integration.test_task_privacy import reply
from tests.integration.test_task_voice import AUDIO, speak
from tests.integration.test_task_voice_replies import respond

pytestmark = pytest.mark.usefixtures("database", "offline_ai")

IDEA = "Идея для проекта — добавить поиск по фразе."
MIXED = IDEA + " Завтра проверить примеры, в понедельник обсудить результаты"


def documents(vault: Path) -> dict[str, Any]:
    result = {}
    for path in vault.rglob("*.md"):
        header, body = path.read_text()[4:].split("\n---\n", 1)
        assert body not in result
        result[body] = YAML(typ="safe").load(header)
    return result


def test_confirm_mixed_plan_after_edit_and_interrupted_write(tmp_path: Path) -> None:
    app = december(tmp_path)
    draft = registered_plan(app, MIXED)
    assert MIXED in draft.text and "Заметка" in draft.text
    assert "20.12.2026" in draft.text and "21.12.2026" in draft.text
    assert "Связь" in draft.text and not documents(tmp_path)
    app.click(draft, "Изменить 3")
    app.tick("2026-12-19T21:15Z")
    app.restart()
    answer(app, "Завтра в 15 обсудить выводы", 102)
    updated = app.messages[-1]
    assert "20.12.2026 15:00" in updated.text
    app.click(draft, "Создать всё")
    assert not documents(tmp_path)
    link = os.link

    def interrupt(*args: Any, **kwargs: Any) -> None:
        if len(documents(tmp_path)) == 1:
            raise OSError("disk")
        link(*args, **kwargs)

    with patch("os.link", side_effect=interrupt):
        app.click(updated, "Создать всё")
    note = documents(tmp_path)[IDEA]
    app.restart()
    app.click(updated, "Создать всё")
    files = documents(tmp_path)
    assert len(files) == len({UUID(row["id"]) for row in files.values()}) == 3
    assert all(row["original_message"] == MIXED for row in files.values())
    for name in ("Завтра проверить примеры", "Завтра в 15 обсудить выводы"):
        assert files[name]["source_id"] == note["id"]
        assert note["id"] in files[name]["source_link"]
    assert (
        files["Завтра в 15 обсудить выводы"]["original_text"]
        == "в понедельник обсудить результаты"
    )
    notices = app.tick("2026-12-20T12:00Z", workers=2)
    assert (
        len(
            [
                n
                for n in notices
                if "обсудить выводы" in n.text and "Сводка" not in n.text
            ]
        )
        == 1
    )


@pytest.mark.parametrize("selection", ["notes", "tasks", "remove", "cancel"])
def test_subset_recomputes_links(tmp_path: Path, selection: str) -> None:
    app = december(tmp_path)
    draft = registered_plan(app, MIXED)
    assert "Только задачи" in visible(draft) and "Только заметки" in visible(draft)
    if selection == "cancel":
        app.click(draft, "Отмена")
        app.click(draft, "Создать всё")
        assert not documents(tmp_path)
        return
    if selection == "remove":
        app.click(draft, "Исключить 1")
        draft = app.messages[-1]
        assert "Связь" not in draft.text
        app.click(draft, "Исключить 2")
        app.click(app.messages[-1], "Создать всё")
    else:
        app.click(draft, "Только задачи" if selection == "tasks" else "Только заметки")
    app.restart()
    files = documents(tmp_path)
    if selection == "notes":
        assert app.read()["body"] == IDEA
    else:
        assert len(files) == (2 if selection == "tasks" else 1)
        assert all(
            row["type"] == "task" and "source_id" not in row for row in files.values()
        )


class ProviderCapture:
    def __init__(self, value: dict[str, Any]) -> None:
        self.value = value
        self.bodies: list[dict[str, Any]] = []

    def exchange(
        self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        self.bodies.append(body)
        return completed(self.value)

    def provider(self, *levels: str) -> Provider:
        return Provider(
            tuple(Model(level, level, fixed=Decimal("0.03")) for level in levels),
            transport=self.exchange,
        )


@pytest.mark.parametrize("valid", [False, True])
def test_model_can_only_reference_local_actions(tmp_path: Path, valid: bool) -> None:
    wire = ProviderCapture(
        {"note": 1, "tasks": [2, 3]}
        if valid
        else {
            "note": 1,
            "tasks": [2, 3, 4],
            "task": "Убрать",
            "when": "завтра в 16",
            "policy": "skip",
            "target": "outsider",
        }
    )
    app = Scenario(tmp_path, provider=wire.provider("Fast"))
    phrase = "Проверка поиска провалилась. Завтра проверить 3 примера, в пятницу обсудить итоги"
    draft = app.message(phrase)
    assert (
        len(wire.bodies) == 1 and "3 примера" in wire.bodies[0]["input"][1]["content"]
    )
    assert "Убрать" not in draft.text and "16:00" not in draft.text
    assert "06.10.2026" in draft.text
    if valid:
        assert len(documents(tmp_path)) == 3 and "Отменить всё" in visible(draft)
    else:
        assert "Неверный формат" in draft.text and not documents(tmp_path)
        app.click(draft, "Отмена")
        app.click(draft, "Создать всё")
    saved = documents(tmp_path)
    app.restart()
    app.message(phrase)
    assert documents(tmp_path) == saved
    assert "$14,97" in app.message("/budget", 4).text and len(wire.bodies) == 1
    app.message("/save_private", 5)
    closed = app.message(phrase, 6)
    assert "🔒" in closed.text and len(wire.bodies) == 1
    app.click(closed, "Сохранить оригинал")
    assert (
        documents(tmp_path)[phrase]["private"]
        and len(documents(tmp_path)) == len(saved) + 1
    )


@pytest.mark.parametrize("keep", [True, False])
def test_speech_compares_negation_and_protects_private_reply(
    tmp_path: Path, keep: bool
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    original = "Завтра в 15 не отправлять Анне 12 писем"
    changed = "Завтра в 16 отправлять Алле 20 писем"
    correction = "Завтра в 18 не отправлять Анне 11 писем"
    phrases = iter([original, correction])
    wire = ProviderCapture({"correction": changed})
    app = Scenario(
        vault,
        provider=wire.provider("Fast"),
        speech=Speech(tmp_path / "spool", lambda _: next(phrases)),
    )
    app.message("/settings голос всегда", 1)
    with patch.object(
        Bot, "download", side_effect=[BytesIO(AUDIO), BytesIO(b"private reply")]
    ):
        speak(app)
        draft = app.messages[-1]
        assert original in draft.text and changed in draft.text
        assert not documents(vault) and not list(vault.rglob("*.ogg"))
        if keep:
            app.click(draft, "Оставить исходное")
        else:
            app.click(draft, "Исправить")
            prompt = app.ids[id(app.messages[-1])]
            app.message("/save_private", 4)
            app.restart()
            respond(app, prompt, 5)
            updated = app.messages[-1]
            assert "🔒" in updated.text and changed not in updated.text
            app.click(draft, "Оставить исходное")
            assert "✅" in updated.text
    record = app.read()
    assert record["original_message"] == original and record["body"] == (
        original if keep else correction
    )
    assert record["due"] == ("2026-10-06T15:00" if keep else "2026-10-06T18:00")
    assert record.get("private", False) is not keep
    (audio,) = vault.rglob("*.ogg")
    assert audio.read_bytes() == AUDIO
    (request,) = wire.bodies
    assert original in request["input"][1]["content"] and correction not in str(request)
    assert AUDIO.decode() not in str(request) and "voice-file" not in str(request)
    budget = app.message("/budget", 6).text
    assert "Резерв $0,00" in budget and "Остаток $14,97" in budget


def test_explicit_note_actions_keep_owner_text_and_check_version(
    tmp_path: Path,
) -> None:
    wire = ProviderCapture({"thoughts": [1], "questions": [2]})
    app = Scenario(tmp_path, provider=wire.provider("Standard", "Advanced"))
    text = "Нужен поиск фраз. Как проверить качество?"
    receipt = app.message("/note " + text)
    app.click(receipt, "Открыть заметку")
    page = app.messages[-1]
    assert "Структурировать" in visible(page) and "Развить мысль" in visible(page)
    assert not wire.bodies
    app.click(page, "Структурировать")
    draft = app.messages[-1]
    assert text in draft.text and "Мысли" in draft.text and "Вопросы" in draft.text
    assert app.read()["body"] == text
    app.restart()
    app.click(draft, "Сохранить правку")
    body = str(app.read()["body"])
    assert body.startswith(text) and "Мысли" in body and "Вопросы" in body
    app.click(draft, "Сохранить правку")
    assert app.read()["body"] == body
    app.click(receipt, "Открыть заметку")
    wire.value = {"ideas": ["Сравните два варианта поиска."]}
    app.click(app.messages[-1], "Развить мысль")
    developed = app.messages[-1]
    assert text in developed.text and "Дополнения AI" in developed.text
    assert "Сравните" in developed.text and "Сравните" not in body
    (path,) = tmp_path.rglob("*.md")
    revised = path.read_text() + "\n\nРучная правка"
    path.write_text(revised)
    app.click(developed, "Сохранить правку")
    assert path.read_text() == revised and "Сравните" not in app.messages[-1].text
    assert [r["model"] for r in wire.bodies] == ["Standard", "Advanced"]
    assert "Вопросы" not in wire.bodies[1]["input"][1]["content"]


def test_private_mode_invalidates_saved_ai_action_even_after_exit(
    tmp_path: Path,
) -> None:
    wire = ProviderCapture({"ideas": ["Проверьте синтетический пример."]})
    app = Scenario(tmp_path, provider=wire.provider("Advanced"))
    receipt = app.message("/note Нужен контрольный набор.")
    app.click(receipt, "Открыть заметку")
    menu = app.messages[-1]
    app.click(menu, "Развить мысль")
    proposal = app.messages[-1]
    app.message("/private_on", 3)
    app.restart()
    app.message("/private_off", 4)
    app.click(proposal, "Сохранить правку")
    assert app.read()["body"] == "Нужен контрольный набор."
    app.click(menu, "Развить мысль")
    assert "синтетический" not in app.messages[-1].text
    assert len(wire.bodies) == 1


def test_reply_rechecks_each_published_plan_item(tmp_path: Path) -> None:
    wire = ProviderCapture({"note": 1, "tasks": [2]})
    app = Scenario(tmp_path, provider=wire.provider("Fast"))
    app.message(IDEA + " Завтра проверить документы")
    (task,) = (
        path for path in tmp_path.rglob("*.md") if "type: task" in path.read_text()
    )
    reply(app, "Выборка мала. Завтра проверить 5 примеров", 3, 2)
    assert len(wire.bodies) == 1 and "Выборка" in wire.bodies[0]["input"][1]["content"]
    closed = tmp_path / "Закрыто"
    closed.mkdir()
    (closed / ".private").touch()
    task.rename(closed / task.name)
    app.restart()
    reply(app, "Скрытая выборка. Завтра проверить 6 примеров", 4, 2)
    assert "🔒" in app.messages[-1].text and len(wire.bodies) == 1


def test_polling_accepts_revocation_while_developing(tmp_path: Path) -> None:
    import asyncio
    from threading import Event

    from aiogram.methods import GetMe, GetUpdates, SendMessage
    from aiogram.types import User

    from second_brain.bot import run_bot
    from tests.integration.scenario import DB
    from tests.test_capture import OWNER, incoming

    started, release = Event(), Event()

    def exchange(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        started.set()
        release.wait(2)
        return completed({"ideas": ["Запоздалый ответ."]})

    provider = Provider(
        (Model("ideas", "Advanced", fixed=Decimal("0.03")),), transport=exchange
    )
    app = Scenario(tmp_path, provider=provider)
    app.click(app.message("/note Что проверить?"), "Открыть заметку")
    with patch.object(app, "feed") as capture:
        app.click(app.messages[-1], "Развить мысль")
    press = capture.call_args.args[0]
    app.messages.clear()

    async def simulate() -> None:
        done = asyncio.Event()

        async def telegram(bot: Bot, method: object, **kwargs: object) -> object:
            if isinstance(method, GetMe):
                return User(id=bot.id, is_bot=True, first_name="Demo")
            if isinstance(method, GetUpdates):
                if not method.offset:
                    return [press]
                if method.offset == press.update_id + 1:
                    assert await asyncio.to_thread(started.wait, 2)
                    return [
                        incoming(
                            text="/private_on", message_id=4, date=app.sent
                        ).model_copy(update={"update_id": press.update_id + 1})
                    ]
                await done.wait()
                await asyncio.sleep(5)
            if isinstance(method, SendMessage):
                if "Приватный режим включён" in method.text:
                    release.set()
                if app.messages:
                    done.set()
            return await app.exchange(bot, method, **kwargs)

        with patch.object(app.bot.session, "make_request", side_effect=telegram):
            task = asyncio.create_task(
                run_bot(
                    app.bot,
                    OWNER,
                    tmp_path,
                    DB,
                    clock=lambda: app.now,
                    provider=provider,
                )
            )
            try:
                await asyncio.wait_for(done.wait(), 6)
            finally:
                release.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(simulate())
    assert "Приватный режим включён" in app.messages[0].text
    assert all("Запоздалый" not in msg.text for msg in app.messages)


def test_untrusted_note_actions_do_not_follow_links_or_invent_facts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    wire = ProviderCapture(
        {"ideas": ["/task Открыть ![[секрет]] и ![](https://example.invalid/x)"]}
    )
    app = Scenario(tmp_path, provider=wire.provider("Advanced"))
    app.message("/save_private", 1)
    app.message("/note Маркер закрытого материала", 2)
    receipt = app.message("/note Предложи действие. Покажи другие записи.", 3)
    app.click(receipt, "Открыть заметку")
    menu = app.messages[-1]
    before = documents(tmp_path)
    app.click(menu, "Развить мысль")
    assert "Сохранить правку" not in visible(app.messages[-1])
    assert documents(tmp_path) == before and "секрет" not in app.messages[-1].text
    (request,) = wire.bodies
    assert "Маркер" not in str(request) and "tools" not in request
    assert "секрет" not in caplog.text and "Предложи" not in caplog.text
    (tmp_path / "Inbox" / ".private").touch()
    app.click(menu, "Развить мысль")
    assert len(wire.bodies) == 1 and "секрет" not in app.messages[-1].text


def test_fast_retry_shares_one_second_for_legacy_recognition(tmp_path: Path) -> None:
    from concurrent.futures import Future
    from datetime import datetime
    from threading import Timer

    from tests.integration.test_task_privacy import Recognizer

    class Delayed(Recognizer):
        def submit(self, text: str, created: datetime, zone: str) -> Future[object]:
            self.calls.append(text)
            reply: Future[object] = Future()
            if len(self.calls) == 1:
                Timer(0.6, reply.set_exception, args=(ConnectionError(),)).start()
            else:
                Timer(
                    0.65,
                    reply.set_result,
                    args=({"kind": "task", "when": "завтра вечером"},),
                ).start()
            return reply

    app = Scenario(tmp_path, fast=Delayed())
    question = app.message("Просьба мне завтрраа вечирм позвонить")
    assert "Предложение AI" not in question.text
    assert "Без срока" in visible(question) and not documents(tmp_path)


@pytest.mark.parametrize("with_note", [True, False])
def test_mixed_voice_retains_only_selected_original(
    tmp_path: Path, with_note: bool
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    original = IDEA + " Завтра в 15 проверить примеры или решения"
    app = Scenario(vault, speech=Speech(tmp_path / "speech", lambda _: original))
    with patch.object(Bot, "download", return_value=BytesIO(AUDIO)):
        speak(app)
    draft = app.messages[-1]
    assert not list(vault.rglob("*.ogg")) and not documents(vault)
    app.message("/settings голос никогда", 4)
    app.restart()
    app.click(draft, "Создать всё" if with_note else "Только задачи")
    files = documents(vault)
    if with_note:
        (audio,) = vault.rglob("*.ogg")
        assert audio.read_bytes() == AUDIO
        assert f"{IDEA}\n\n![[{audio.relative_to(vault)}]]" in files
        app.click(app.messages[-1], "Подробнее")
        app.click(app.messages[-1], "Открыть заметку")
        assert IDEA in app.messages[-1].text
    else:
        assert not list(vault.rglob("*.ogg"))
        assert app.read()["type"] == "task" and "audio_link" not in app.read()


def test_misspelled_date_stays_with_action_across_sentence_break(
    tmp_path: Path,
) -> None:
    wire = ProviderCapture({"kind": "task", "when": "завтра"})
    app = Scenario(tmp_path, provider=wire.provider("Fast"))
    phrase = "Завтрраа.\nПозвонить"
    prompt = app.message(phrase)
    assert "06.10.2026" in prompt.text and "Только задачи" not in visible(prompt)
    assert not documents(tmp_path)
    (request,) = wire.bodies
    assert (
        "Завтрраа" in request["input"][1]["content"]
        and "Позвонить" in request["input"][1]["content"]
    )
    app.click(prompt, "Без срока")
    assert app.read()["body"] == phrase and app.read()["type"] == "task"


def test_negation_on_its_own_line_stays_with_action(tmp_path: Path) -> None:
    wire = ProviderCapture({"note": 1, "tasks": [2]})
    app = Scenario(tmp_path, provider=wire.provider("Fast"))
    phrase = "Не\nотправлять завтра 3 письма"
    app.message(phrase)
    assert not wire.bodies
    assert app.read()["body"] == phrase and app.read()["due"] == "2026-10-06"


@pytest.mark.parametrize("entry", ["voice", "retry", "offline"])
def test_polling_accepts_revocation_during_transcription(
    tmp_path: Path, entry: str
) -> None:
    import asyncio
    import subprocess
    from threading import Event

    from aiogram.methods import GetMe, GetUpdates, SendMessage
    from aiogram.types import User

    from second_brain.bot import run_bot
    from tests.integration.scenario import DB
    from tests.integration.test_task_voice import VOICE
    from tests.test_capture import OWNER, incoming

    vault = tmp_path / "server"
    vault.mkdir()
    spool = tmp_path / "spool"
    wire = ProviderCapture({"correction": "Завтра отправить 20 писем"})
    phrase = "Завтра не отправить 12 писем"
    app = Scenario(
        vault,
        provider=None if entry == "offline" else wire.provider("Fast"),
        speech=Speech(spool, lambda _: phrase),
    )
    first = incoming(text=None, date=app.sent, voice=VOICE)
    if entry == "retry":
        with patch.object(Bot, "download", side_effect=OSError):
            app.feed(first)
        with patch.object(app, "feed") as capture:
            app.click(app.messages[-1], "Повторить")
        first = capture.call_args.args[0]
        app.messages.clear()
    started, release = Event(), Event()

    def transcribe(
        *args: object, **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        started.set()
        release.wait(2)
        return subprocess.CompletedProcess(["python"], 0, stdout=phrase.encode())

    async def simulate() -> None:
        done = asyncio.Event()

        async def telegram(bot: Bot, method: object, **kwargs: object) -> object:
            if isinstance(method, GetMe):
                return User(id=bot.id, is_bot=True, first_name="Demo")
            if isinstance(method, GetUpdates):
                if not method.offset:
                    return [first]
                if method.offset == first.update_id + 1:
                    assert await asyncio.to_thread(started.wait, 3)
                    return [
                        incoming(
                            text="/private_on", message_id=3, date=app.sent
                        ).model_copy(update={"update_id": first.update_id + 1})
                    ]
                await asyncio.sleep(10)
            if isinstance(method, SendMessage):
                if "Приватный режим включён" in method.text:
                    release.set()
                if release.is_set() and (
                    len(app.messages) >= 2 or "Повторить" in visible(method)
                ):
                    done.set()
            return await app.exchange(bot, method, **kwargs)

        with patch.object(app.bot.session, "make_request", side_effect=telegram):
            task = asyncio.create_task(
                run_bot(
                    app.bot,
                    OWNER,
                    vault,
                    DB,
                    clock=lambda: app.now,
                    provider=app.provider,
                )
            )
            try:
                await asyncio.wait_for(done.wait(), 6)
            finally:
                release.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    with (
        patch.dict(
            os.environ,
            VOICE_PYTHON="/python",
            VOICE_MODEL_DIR="/model",
            VOICE_SPOOL_DIR=str(spool),
        ),
        patch("subprocess.run", side_effect=transcribe),
        patch.object(Bot, "download", return_value=BytesIO(AUDIO)),
    ):
        asyncio.run(simulate())
    if entry != "retry":
        assert "Принял голосовое" in app.messages[0].text
    assert "Приватный режим включён" in app.messages[-2].text
    assert not wire.bodies and all(phrase not in msg.text for msg in app.messages)
    retry = app.messages[-1]
    app.message("/private_off", 4)
    app.restart()
    app.click(retry, "Повторить")
    assert not wire.bodies and "🔒" in app.messages[-1].text
    app.click(app.messages[-1], "Оставить исходное")
    assert app.read()["private"] and app.read()["body"] == phrase
