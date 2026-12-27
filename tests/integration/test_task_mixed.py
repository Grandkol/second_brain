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
from tests.integration.test_task_natural_dates import december
from tests.integration.test_task_personal_time import answer
from tests.integration.test_task_voice import AUDIO, speak
from tests.integration.test_task_voice_replies import respond

pytestmark = pytest.mark.usefixtures("database")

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
    draft = app.message(MIXED)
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
    draft = app.message(MIXED)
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
    assert len(wire.bodies) == 1 and "3 примера" in wire.bodies[0]["input"]
    assert ("Предложение AI" if valid else "Неверный формат") in draft.text
    assert "Убрать" not in draft.text and "16:00" not in draft.text
    assert "06.10.2026" in draft.text and not documents(tmp_path)
    app.restart()
    app.message(phrase)
    app.click(draft, "Отмена")
    app.click(draft, "Создать всё")
    assert not documents(tmp_path)
    assert "$14,97" in app.message("/budget", 4).text and len(wire.bodies) == 1
    app.message("/save_private", 5)
    closed = app.message(phrase, 6)
    assert "🔒" in closed.text and len(wire.bodies) == 1
    app.click(closed, "Сохранить оригинал")
    assert app.read()["body"] == phrase and app.read()["private"]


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
            app.click(draft, "Оставить оригинал")
        else:
            app.click(draft, "Исправить текст")
            prompt = 100 + len(app.messages)
            app.message("/save_private", 4)
            app.restart()
            respond(app, prompt, 5)
            updated = app.messages[-1]
            assert "🔒" in updated.text and changed not in updated.text
            app.click(draft, "Оставить оригинал")
            assert not documents(vault)
            app.click(updated, "Создать всё")
    record = app.read()
    assert record["original_message"] == original and record["body"] == (
        original if keep else correction
    )
    assert record["due"] == ("2026-10-06T15:00" if keep else "2026-10-06T18:00")
    assert record.get("private", False) is not keep
    (audio,) = vault.rglob("*.ogg")
    assert audio.read_bytes() == AUDIO
    (request,) = wire.bodies
    assert original in request["input"] and correction not in str(request)
    assert AUDIO.decode() not in str(request) and "voice-file" not in str(request)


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
    assert "Вопросы" not in wire.bodies[1]["input"]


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
