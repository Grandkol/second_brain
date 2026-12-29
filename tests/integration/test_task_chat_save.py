"""Owner-selected conversation exports and follow-up actions in two synthetic Vaults."""

from pathlib import Path
from shutil import copytree

import pytest

from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_chat import ChatWire

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def test_verbatim_answer_and_conversation_use_the_selected_turn(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    wire = ChatWire()
    app = Scenario(vault, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    first = app.message("/ask Объясни базилик", 2)
    second = app.message("/ask Объясни укроп", 3)
    app.click(first, "Сохранить ответ")
    app.click(first, "Сохранить ответ")
    saved = app.read()
    assert (
        saved["source"] == "chat"
        and isinstance(saved["chat_turn_ids"], list)
        and len(saved["chat_turn_ids"]) == 1
    )
    assert first.text in str(saved["body"]) and "укроп" not in str(saved["body"])
    menu = app.message("/save_chat", 4)
    assert "базилик" in menu.text and "2" in menu.text
    app.click(menu, "Вся переписка")
    copy = copytree(vault, tmp_path / "desktop")
    files = [p.read_text() for p in copy.rglob("*.md")]
    assert len(files) == len(wire.bodies) == 2
    (transcript,) = [f for f in files if "укроп" in f]
    assert "Владелец" in transcript and "Ассистент" in transcript
    assert "Объясни базилик" in transcript and second.text in transcript
    assert "06.10.2026" in transcript


def test_only_confirmed_decisions_and_reviewed_edits_reach_both_vaults(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_search import answer

    vault = tmp_path / "server"
    vault.mkdir()
    wire = ChatWire()
    app = Scenario(vault, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    app.message("/ask Объясни Redis", 2)
    app.message("Подтверждаю SQLite для мастерской.", 3)
    draft = app.message("Сохрани решения", 4)
    assert "SQLite" in draft.text and "рассеянный" not in draft.text
    app.click(draft, "Отмена")
    app.click(draft, "Подтвердить")
    assert not list(vault.rglob("*.md"))
    app.click(app.message("/save_chat", 5), "Только решения")
    app.click(app.messages[-1], "Подтвердить")
    app.click(app.message("/save_chat", 6), "Итоги обсуждения")
    summary = app.messages[-1]
    assert all(
        field in summary.text
        for field in (
            "Контекст",
            "Идеи",
            "Решения",
            "Открытые вопросы",
            "Следующие шаги",
            "Основания",
        )
    )
    app.click(summary, "Исправить")
    app.feed(
        answer(
            app, app.messages[-1], "Принята SQLite. Завтра проверить резервирование.", 7
        )
    )
    edited = app.messages[-1]
    assert "резервирование" in edited.text
    assert len(list(vault.rglob("*.md"))) == 1
    app.click(edited, "Подтвердить")
    desktop = copytree(vault, tmp_path / "desktop")
    files = [p.read_text() for p in desktop.rglob("*.md")]
    assert len(files) == 2 and len(wire.bodies) == 1
    (decisions,) = [f for f in files if "резервирование" not in f]
    assert "SQLite" in decisions and "рассеянный" not in decisions
    assert any("резервирование" in f and "Владелец" in f for f in files)
    assert not any("type: task" in f for f in files)


def test_explicit_alarm_links_only_the_original_turn_and_survives_erasure(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    app.message("Составь план ухода за базиликом", 1)
    assert not list(tmp_path.rglob("*.md"))
    receipt = app.message("Напомни завтра в 11 проверить полив", 2)
    assert "11:00" in receipt.text
    assert "базилик" not in str(app.read()) and app.read()["chat_turn_ids"]
    app.click(receipt, "К обсуждению")
    assert "базилик" in app.messages[-1].text
    app.click(app.message("/chats", 3), "Удалить")
    app.click(app.messages[-1], "Подтвердить удаление")
    app.restart()
    alarms = app.tick("2026-10-06T11:00+03:00", workers=2)
    (alarm,) = [a for a in alarms if "полив" in a.text and "Сейчас" in a.text]
    app.click(alarm, "К обсуждению")
    assert "недоступ" in app.messages[-1].text
    assert "полив" in app.message("/tasks", 4).text
    assert not app.tick("2026-10-06T11:01+03:00")


def test_model_list_requires_one_current_confirmation_and_allows_exclusions(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_search import answer

    wire = ChatWire()
    wire.reply = {
        "answer": "- Купить грунт\n- Проверить полив\n- Завтра посадить базилик"
    }
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    reply = app.message("Составь план посадки", 2)
    assert "Купить грунт" in reply.text
    assert not list(tmp_path.rglob("*.md"))
    app.click(reply, "Создать задачи")
    draft = app.messages[-1]
    app.click(draft, "Исключить 2")
    selected = app.messages[-1]
    assert "полив" not in selected.text and "Купить грунт" in selected.text
    app.click(selected, "Исправить")
    app.feed(
        answer(app, app.messages[-1], "Купить грунт\nЗавтра в 15 посадить укроп", 3)
    )
    edited = app.messages[-1]
    assert "15:00" in edited.text
    app.click(draft, "Подтвердить")
    assert not list(tmp_path.rglob("*.md"))
    app.click(edited, "Подтвердить")
    receipt = app.messages[-1]
    app.click(edited, "Подтвердить")
    tasks = list(tmp_path.rglob("*.md"))
    assert len(tasks) == 2 and len(wire.bodies) == 1
    assert all(
        "полив" not in path.read_text() and "chat_turn_ids" in path.read_text()
        for path in tasks
    )
    app.click(receipt, "Отменить действие")
    assert all('status: "cancelled"' in path.read_text() for path in tasks)
    assert not any("укроп" in a.text for a in app.tick("2026-10-07T15:00+03:00"))


def test_partial_move_retries_only_the_missing_version_after_disk_failure(
    tmp_path: Path,
) -> None:
    import os
    from typing import Any
    from unittest.mock import patch

    from tests.integration.test_task_series import monday

    vault = tmp_path / "server"
    vault.mkdir()
    app = monday(vault)
    app.message("/task Читать в 12, напомни в срок", 1)
    app.message("/task Купить хлеб в 13, напомни в срок", 2)
    request = "Перенеси всё невыполненное на завтра"
    original = app.message(request, 3)
    desktop = copytree(vault, tmp_path / "desktop")
    (file,) = [f for f in desktop.rglob("*.md") if "Читать" in f.read_text()]
    file.write_text(file.read_text().replace("T12:00", "T14:00"))
    copytree(desktop, vault, dirs_exist_ok=True)
    app.click(original, "Подтвердить")
    revised = app.messages[-1]
    assert "14:00" in revised.text
    link = os.link
    with patch("os.link") as broken:

        def fail_second(*args: Any, **kwargs: Any) -> None:
            if broken.call_count == 2:
                raise OSError("disk")
            link(*args, **kwargs)

        broken.side_effect = fail_second
        app.click(revised, "Подтвердить")
    failure = app.messages[-1]
    assert (
        "частично" in failure.text
        and "Читать" in failure.text
        and "Купить" in failure.text
    )
    (changed,) = [p for p in vault.rglob("*.md") if "2026-10-06T" in p.read_text()]
    current = changed.read_bytes() + b"\nmanual"
    changed.write_bytes(current)
    app.click(failure, "Повторить оставшиеся")
    preview = app.messages[-1]
    assert "Купить" in preview.text and "Читать" not in preview.text
    app.click(preview, "Подтвердить")
    app.click(preview, "Подтвердить")
    assert changed.read_bytes() == current
    assert all("2026-10-06T" in p.read_text() for p in vault.rglob("*.md"))


def test_project_deletion_only_uses_confirmed_current_members_and_supports_restore(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_search import record

    a = record(tmp_path / "A.md", "Базилик на подоконнике.")
    b = record(tmp_path / "B.md", "Базилик под лампой.")
    c = record(tmp_path / "C.md", "Базилик на кухне.")
    original = a.read_bytes()
    app = Scenario(tmp_path)
    request = "Удали всё по проекту Базилик"
    preview = app.message(request, 1)
    assert all(name in preview.text for name in ("A.md", "B.md", "C.md"))
    app.click(preview, "Отмена")
    app.click(preview, "Подтвердить удаление")
    assert a.exists() and b.exists() and c.exists()
    app.click(app.message(request, 2), "Исключить 3")
    reviewed = app.messages[-1]
    assert "C.md" not in reviewed.text
    b.write_text(b.read_text() + "\nРучная правка")
    app.click(reviewed, "Подтвердить удаление")
    receipt = app.messages[-1]
    assert "корзин" in receipt.text and "измен" in receipt.text
    assert not a.exists() and "Ручная правка" in b.read_text() and c.exists()
    app.click(reviewed, "Подтвердить удаление")
    app.restart()
    app.click(receipt, "Восстановить 1")
    assert a.read_bytes() == original


def test_saved_discussion_is_searchable_without_becoming_new_evidence(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_search import record

    wire = ChatWire()
    original = record(tmp_path / "Опыт" / "Полив.md", "Базилик · ЯнтарныйМаркер.")
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    reply = app.message("Посоветуй базилик", 2)
    assert "ЯнтарныйМаркер" in reply.text
    app.click(reply, "Сохранить ответ")
    (note,) = (tmp_path / "Inbox").rglob("*.md")
    assert "[[Опыт/Полив]]" in note.read_text()
    app.restart()
    assert "рассеянный" in app.message("/search рассеянный", 3).text
    app.message("Посоветуй базилик", 4)
    assert "рассеянный" not in str(wire.payload())
    assert str(wire.payload()).count("ЯнтарныйМаркер") == 1
    draft = app.message("Сохрани итоги", 5)
    (original.parent / ".private").touch()
    app.click(draft, "Подтвердить")
    assert len(list(tmp_path.rglob("*.md"))) == 2
    app.message("Посоветуй рассеянный", 6)
    assert len(wire.bodies) == 3 and not wire.payload()["sources"]


def test_private_exports_keep_authorship_and_undo_respects_manual_edits(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    wire = ChatWire()
    app = Scenario(vault, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    app.message("/private_on", 2)
    first = app.message("Объясни базилик", 3)
    app.message("Подтверждаю базилик для теплицы.", 4)
    app.click(first, "Сохранить ответ")
    receipt = app.messages[-1]
    (answer,) = vault.rglob("*.md")
    answer.write_text(answer.read_text() + "\nМоя пометка")
    app.click(receipt, "Отменить действие")
    assert "Моя пометка" in answer.read_text()
    for i, kind in enumerate(
        ("Вся переписка", "Итоги обсуждения", "Только решения"), 5
    ):
        app.click(app.message("/save_chat", i), kind)
        if kind != "Вся переписка":
            app.click(app.messages[-1], "Подтвердить")
    peer = copytree(vault, tmp_path / "desktop")
    copies = [p.read_text() for p in peer.rglob("*.md")]
    assert len(copies) == 4
    for copy in copies:
        assert all(
            field in copy
            for field in (
                "private: true",
                "chat_turn_ids",
                "source: chat",
                "06.10.2026",
            )
        )
        assert "Ассистент" in copy or "Владелец" in copy
    assert not wire.bodies


def test_saving_local_outcomes_never_summarizes_an_incoming_article_or_forward(
    tmp_path: Path,
) -> None:
    from tests.integration.article_site import download, response
    from tests.integration.test_task_articles import work
    from tests.integration.test_task_forwards import HIDDEN
    from tests.test_capture import incoming

    wire = ChatWire()
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    app.message("/ask Объясни базилик", 2)
    assert not list(tmp_path.rglob("*.md"))
    app.message("http://example.test/garden", 3)
    download(
        app,
        lambda _: response(
            "<article><h1>Почва</h1><p>Локальный материал про почву.</p></article>"
        ),
    )
    app.feed(incoming(text="Сохрани решения", message_id=4, forward_origin=HIDDEN))
    assert work(app)
    assert len(list(tmp_path.rglob("*.md"))) == 2
    app.click(app.message("Сохрани итоги", 5), "Подтвердить")
    files = [f.read_text() for f in tmp_path.rglob("*.md")]
    assert len(files) == 3 and len(wire.bodies) == 1
    assert all("type: summary" not in file for file in files)
    budget = app.message("/budget", 6).text
    assert "Сохранение итогов · $0,00" in budget


def test_task_publication_retry_preserves_the_saved_prefix_and_later_edits(
    tmp_path: Path,
) -> None:
    import os
    from typing import Any
    from unittest.mock import patch

    wire = ChatWire()
    wire.reply = {"answer": "Купить семена\nПосадить укроп"}
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    app.click(app.message("Составь план посадки", 2), "Создать задачи")
    draft = app.messages[-1]
    link = os.link

    def fail_second(*args: Any, **kwargs: Any) -> None:
        if list(tmp_path.rglob("*.md")):
            raise OSError("disk")
        link(*args, **kwargs)

    with patch("os.link", side_effect=fail_second):
        app.click(draft, "Подтвердить")
    failure = app.messages[-1]
    assert "частично" in failure.text and "Посадить укроп" in failure.text
    (first,) = tmp_path.rglob("*.md")
    revised = first.read_bytes() + b"\nmanual"
    first.write_bytes(revised)
    app.click(failure, "Повторить оставшиеся")
    app.click(failure, "Повторить оставшиеся")
    assert len(list(tmp_path.rglob("*.md"))) == 2 and first.read_bytes() == revised
    assert "укроп" in visible(app.message("/tasks", 3))


def test_manual_metadata_change_cannot_authorize_an_existing_saved_copy(
    tmp_path: Path,
) -> None:
    wire = ChatWire()
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    reply = app.message("Объясни базилик", 2)
    app.click(reply, "Сохранить ответ")
    (copy,) = tmp_path.rglob("*.md")
    _, body = copy.read_text()[4:].split("\n---\n", 1)
    props = app.read()
    copy.write_text(f"---\nid: {props['id']}\n---\n{body}")
    app.restart()
    assert "рассеянный" in app.message("/search рассеянный", 3).text
    app.message("Посоветуй рассеянный", 4)
    assert len(wire.bodies) == 2 and not wire.payload()["sources"]


def test_stale_origin_in_earlier_turn_invalidates_a_whole_preview(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_search import record

    note = record(tmp_path / "Опыт.md", "Базилик на подоконнике.")
    app = Scenario(tmp_path)
    app.message("/ask Базилик", 1)
    app.message("Объясни укроп", 2)
    draft = app.message("Сохрани итоги", 3)
    assert "Базилик" in draft.text
    note.write_text(note.read_text() + "\nДополнение.")
    app.restart()
    app.click(draft, "Подтвердить")
    assert list(tmp_path.rglob("*.md")) == [note]


def test_bulk_project_review_separates_files_related_by_id_from_dialogues(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_search import record

    project = record(
        tmp_path / "Project.md", "Полив", "type: project\ntitle: Орхидея\n"
    )
    identifier = project.read_text().split("id: ")[1].splitlines()[0]
    note = record(
        tmp_path / "Linked.md", "Заменить лампу", f"project_ids:\n  - {identifier}\n"
    )
    app = Scenario(tmp_path)
    app.message("Объясни Орхидея", 1)
    preview = app.message("Удали всё по проекту Орхидея", 2)
    assert all(x in preview.text for x in ("Linked.md", "Project.md", "Диалог"))
    app.click(preview, "Исключить 1")
    app.click(app.messages[-1], "Подтвердить удаление")
    assert note.exists() and not project.exists()
    assert "Орхидея" not in app.message("/chats", 3).text


def test_saving_a_discussion_does_not_export_unrelated_memory_or_use_its_title(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    app.message("Я предпочитаю Python", 1)
    app.message("Объясни базилик", 2)
    app.click(app.message("/save_chat", 3), "Вся переписка")
    body = str(app.read()["body"])
    assert "Объясни базилик" in body and "Python" not in body


def test_one_shot_correction_protects_the_whole_draft_once(tmp_path: Path) -> None:
    from tests.integration.test_task_search import answer

    wire = ChatWire()
    wire.reply = {"answer": "Купить семена"}
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    app.click(app.message("Составь план посадки", 2), "Создать задачи")
    app.click(app.messages[-1], "Исправить")
    correction = answer(
        app, app.messages[-1], "Купить грунт\nКупить лопату\nПосадить укроп", 4
    )
    app.message("/save_private", 3)
    app.feed(correction)
    draft = app.messages[-1]
    app.feed(correction)
    app.click(draft, "Исключить 2")
    app.click(app.messages[-1], "Подтвердить")
    files = list(tmp_path.rglob("*.md"))
    assert len(files) == 2 and all("private: true" in p.read_text() for p in files)
    assert "Объяснение AI" in app.message("Объясни мирт", 5).text


@pytest.mark.parametrize("tasks", [False, True])
def test_interrupted_export_recovers_identity_and_undo(
    tmp_path: Path, tasks: bool
) -> None:
    import os
    from typing import Any
    from unittest.mock import patch

    wire = ChatWire()
    wire.reply = {"answer": "Купить семена\nПосадить укроп"}
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    target = app.message("Составь план посадки", 2)
    if tasks:
        app.click(target, "Создать задачи")
        target = app.messages[-1]

    link = os.link

    class PowerLoss(BaseException):
        pass

    def interrupt(*args: Any, **kwargs: Any) -> None:
        link(*args, **kwargs)
        raise PowerLoss

    with patch("os.link", side_effect=interrupt), pytest.raises(PowerLoss):
        app.click(target, "Подтвердить" if tasks else "Сохранить ответ")
    (first,) = tmp_path.rglob("*.md")
    raw = first.read_bytes()
    app.restart()
    app.restart()
    assert first.read_bytes() == raw
    assert len(list(tmp_path.rglob("*.md"))) == (2 if tasks else 1)
    receipt = app.message("/save_chat", 3)
    app.click(receipt, "Отменить действие")
    if tasks:
        assert all(
            'status: "cancelled"' in p.read_text() for p in tmp_path.rglob("*.md")
        )
    else:
        assert not first.exists()


def test_bulk_deletion_never_revives_skipped_items(tmp_path: Path) -> None:
    from tests.integration.test_task_search import record

    a, b, c = [record(tmp_path / f"{name}.md", "Полив") for name in "ABC"]
    app = Scenario(tmp_path)
    listing = app.message("Удали всё по проекту Полив", 1)
    original = a.read_bytes()
    a.unlink()
    app.click(listing, "Исключить 2")
    revised = app.messages[-1]
    assert "пропуск" in revised.text
    a.write_bytes(original)
    app.click(revised, "Подтвердить удаление")
    assert a.is_file() and b.is_file() and not c.exists()


def test_restoration_detects_conflict_copies_hidden_from_search(tmp_path: Path) -> None:
    from tests.integration.test_task_search import record

    a = record(tmp_path / "A.md", "Базилик")
    original = a.read_bytes()
    app = Scenario(tmp_path)
    app.click(app.message("Удали всё по проекту Базилик", 1), "Подтвердить удаление")
    receipt = app.messages[-1]
    conflict = tmp_path / "B.sync-conflict-20260101.md"
    conflict.write_bytes(original + b"\nmanual")
    app.click(receipt, "Восстановить 1")
    assert not a.exists() and "верс" in app.messages[-1].text
    conflict.unlink()
    app.click(receipt, "Восстановить 1")
    assert a.read_bytes() == original


def test_lost_deletion_report_can_be_reissued_after_restart(tmp_path: Path) -> None:
    from unittest.mock import patch

    from aiogram import Bot
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendMessage

    from tests.integration.test_task_search import record

    a = record(tmp_path / "План.md", "Базилик")
    original = a.read_bytes()
    app = Scenario(tmp_path)
    preview = app.message("Удали всё по проекту Базилик", 1)
    failure = TelegramBadRequest(method=SendMessage(chat_id=1, text=""), message="test")
    with patch.object(Bot, "send_message", side_effect=failure):
        app.click(preview, "Подтвердить удаление")
    assert not a.exists()
    app.restart()
    listing = app.message("/trash", 2)
    assert "План.md" in listing.text
    app.click(listing, "Восстановить 1")
    assert a.read_bytes() == original and "План.md" not in app.message("/trash", 3).text


def test_week_counts_completed_chat_reminders_locally(tmp_path: Path) -> None:
    wire = ChatWire()
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    app.message("Объясни базилик", 2)
    receipt = app.message("Напомни завтра в 11 проверить базилик", 3)
    assert app.read()["chat_turn_ids"]
    app.click(receipt, "Выполнено")
    assert app.read()["status"] == "completed"
    app.restart()
    assert "Выполнено · 1" in app.message("Что сделано за неделю?", 4).text
    app.message("Посоветуй базилик", 5)
    assert "проверить" not in str(wire.bodies)


def test_reminders_bind_only_recent_context_or_explicit_reply(tmp_path: Path) -> None:
    from datetime import timedelta

    from tests.integration.test_task_search import answer

    app = Scenario(tmp_path)
    question = app.message("Объясни Redis", 1)
    app.now += timedelta(days=30)
    app.sent = app.now
    receipt = app.message("Напомни завтра в 11 купить хлеб", 2)
    assert "К обсуждению" not in visible(receipt)
    assert "chat_turn_ids" not in app.read()
    app.feed(answer(app, question, "Напомни завтра в 12 проверить Redis", 3))
    assert "К обсуждению" in visible(app.messages[-1])
    app.message("Объясни Redis", 4)
    assert "К обсуждению" not in visible(app.message("Напомни завтра купить цветы", 5))


def test_long_answer_expands_and_exports_verbatim(tmp_path: Path) -> None:
    wire = ChatWire()
    complete = "Ароматная трава. " * 65 + "Заключительная фраза."
    wire.reply = {"answer": complete}
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    reply = app.message("Объясни базилик", 2)
    assert "Заключительная" not in reply.text
    app.click(reply, "Подробнее")
    assert "Заключительная фраза." in app.messages[-1].text
    app.click(app.messages[-1], "Сохранить ответ")
    assert complete in str(app.read()["body"])
    assert len(wire.bodies) == 1
