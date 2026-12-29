from pathlib import Path
from shutil import copytree

import pytest

from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_article_plans import read
from tests.test_capture import OWNER

pytestmark = pytest.mark.usefixtures("database")


def test_private_note_to_one_reminder_and_back(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault)
    app.message("/save_private", 1)
    body = "Штатив для камеры"
    receipt = app.message("/note " + body)
    (note,) = vault.rglob("*.md")
    original = note.read_bytes()
    app.click(receipt, "🔔 Напомнить")
    choices = app.messages[-1]
    assert body in choices.text and "отдельную задачу" in choices.text
    assert "07.10.2026" in choices.text and "🔒" in choices.text
    button = "Завтра в 10:00"
    app.click(choices, button, sender=OWNER + 1)
    app.click(choices, button, group=True)
    assert list(vault.rglob("*.md")) == [note]
    app.click(choices, button)
    assert body in app.messages[-1].text and "07.10.2026 10:00" in app.messages[-1].text
    app.restart()
    app.click(choices, button)
    desktop = copytree(vault, tmp_path / "desktop")
    (task,) = (desktop / "04 Задачи").glob("*.md")
    item = read(task)
    assert item["private"] is True and item["source_id"] == read(note)["id"]
    assert item["source_link"] == f"[[Inbox/{note.stem}]]"
    assert item["due"] == "2026-10-07T10:00" and body in str(item["body"])
    app.tick("2026-10-07T06:59Z")
    alarms = app.tick("2026-10-07T07:00Z", workers=2)
    (alarm,) = [a for a in alarms if "Сейчас" in a.text]
    app.click(alarm, "Открыть задачу")
    app.click(app.messages[-1], "Читать заметку")
    assert body in app.messages[-1].text and "🔒" in app.messages[-1].text
    app.click(app.messages[-1], "К задаче")
    app.click(app.messages[-1], "Выполнено")
    copytree(vault, desktop, dirs_exist_ok=True)
    assert read(task)["status"] == "completed"
    assert (
        note.read_bytes()
        == (desktop / note.relative_to(vault)).read_bytes()
        == original
    )
    assert not app.tick("2026-10-07T07:01Z")


def test_custom_time_rechecks_version_and_cancellation(tmp_path: Path) -> None:
    from tests.test_capture import incoming

    app = Scenario(tmp_path)
    receipt = app.message("/note Учебная заметка")
    (path,) = tmp_path.rglob("*.md")
    app.click(receipt, "Открыть заметку")
    page = app.messages[-1]
    for i, decision in enumerate(("cancel", "changed", "confirm")):
        app.click(page, "🔔 Напомнить")
        menu = app.messages[-1]
        app.click(menu, "Своё время")
        question = incoming(
            message_id=100 + len(app.messages),
            text=app.messages[-1].text,
            **{"from": {"id": app.bot.id, "is_bot": True, "first_name": "Demo"}},
        ).message
        app.restart()
        for j, text in enumerate(("завтра в 12:00 или 16:00", "завтра в 14:30")):
            app.feed(
                incoming(
                    text=text,
                    message_id=20 + i * 2 + j,
                    reply_to_message=question,
                    date=app.now,
                )
            )
            if not j:
                assert "Уточните" in app.messages[-1].text
        preview = app.messages[-1]
        assert "Учебная" in preview.text and "07.10.2026 14:30" in preview.text
        assert list(tmp_path.rglob("*.md")) == [path]
        app.click(menu, "Завтра в 10:00")
        if decision == "cancel":
            app.click(preview, "Отмена")
        if decision == "changed":
            path.write_text(
                path.read_text().replace("Учебная заметка", "Учебная мысль")
            )
        app.restart()
        app.click(preview, "Создать задачу")
        if decision == "changed":
            assert "изменилась" in app.messages[-1].text
        if decision != "confirm":
            assert list(tmp_path.rglob("*.md")) == [path]
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    assert read(task)["due"] == "2026-10-07T14:30"
    assert "Учебная мысль" in task.read_text()
    path.unlink()
    app.click(app.messages[-1], "Открыть задачу")
    app.click(app.messages[-1], "Читать заметку")
    assert "недоступен" in app.messages[-1].text
    app.click(app.messages[-1], "К задаче")
    app.click(app.messages[-1], "Отменить задачу")
    app.click(app.messages[-1], "Подтвердить отмену")
    assert read(task)["status"] == "cancelled"
    assert not app.tick("2026-10-07T11:30Z")


def test_resume_interrupted_task_without_replaying_old_choices(tmp_path: Path) -> None:
    from tests.integration.test_task_article_recovery import stop_after

    app = Scenario(tmp_path)
    receipt = app.message("/note Материал")
    app.click(receipt, "🔔 Напомнить")
    app.now = app.now.replace(day=7)
    app.click(app.messages[-1], "Завтра в 10:00")
    assert len(list(tmp_path.rglob("*.md"))) == 1
    app.click(receipt, "🔔 Напомнить")
    menu = app.messages[-1]
    with stop_after("Задача "):
        app.click(menu, "Завтра в 18:00")
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    data = task.read_bytes()
    count = len(app.messages)
    app.restart()
    task_receipt, refresh = app.messages[count:]
    assert app.ids[id(refresh)] == app.ids[id(receipt)] != app.ids[id(task_receipt)]
    assert "🔗 Связанные материалы · 1" in visible(refresh)
    assert "Задача сохранена" in task_receipt.text
    app.click(menu, "Завтра в 10:00")
    assert task.read_bytes() == data
    (alarm,) = app.tick("2026-10-08T15:00Z")
    assert "Материал" in alarm.text


def test_review_article_separately_and_read_from_alarm(tmp_path: Path) -> None:
    import asyncio

    from tests.integration.article_site import download, process
    from tests.integration.test_task_article_plans import (
        COMMENT,
        MESSAGE,
        PAGE,
        URL,
        answer,
    )

    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault)
    choose = app.message(MESSAGE)
    assert "Что сохранить?" in choose.text
    assert "в статье" in choose.text and "отдельной заметке" in choose.text
    app.click(choose, "Статья с комментарием")
    first = app.messages[-1]
    app.click(first, "Изменить срок")
    answer(app, "завтра в 15:30", 3)
    updated = app.messages[-1]
    app.click(updated, "Назад")
    app.click(app.messages[-1], "Статья и отдельная заметка")
    review = app.messages[-1]
    for part in (
        URL,
        COMMENT,
        "Отдельная заметка",
        "Прочитать статью",
        "06.10.2026 15:30",
        "Напоминание в срок",
        "Только текст",
        "Обычный",
    ):
        assert part in review.text
    from aiogram.types import InlineKeyboardMarkup

    assert review.entities and review.entities[0].type == "bold"
    assert "\n\nСрок" in review.text
    assert isinstance(review.reply_markup, InlineKeyboardMarkup)
    assert [b.text for b in review.reply_markup.inline_keyboard[-1]] == [
        "Назад",
        "Отмена",
    ]
    app.click(updated, "Сохранить статью и задачу")
    assert not asyncio.run(process(app)) and not list(vault.rglob("*.md"))
    app.click(review, "Сохранить статью, заметку и задачу")
    assert len(download(app, lambda _: PAGE)) == 1
    desktop = copytree(vault, tmp_path / "desktop")
    (article,) = (desktop / "02 Материалы/Статьи").glob("*.md")
    (note,) = (desktop / "01 Заметки").glob("*.md")
    (task,) = (desktop / "04 Задачи").glob("*.md")
    assert read(article)["id"] == read(note)["source_id"] == read(task)["source_id"]
    assert COMMENT in note.read_text() and COMMENT not in article.read_text()
    app.restart()
    (alarm,) = app.tick("2026-10-06T12:30Z")
    app.click(alarm, "Открыть задачу")
    assert (
        URL in app.messages[-1].text and "Завтра позвонить" not in app.messages[-1].text
    )
    assert "Читать статью" not in visible(app.messages[-1])
    app.click(app.messages[-1], "Выполнено")
    assert read(vault / task.relative_to(desktop))["status"] == "completed"
    assert (vault / article.relative_to(desktop)).read_bytes() == article.read_bytes()


def test_changed_access_requires_fresh_note_review(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    receipt = app.message("/note Материал")
    (path,) = tmp_path.rglob("*.md")
    app.click(receipt, "🔔 Напомнить")
    app.message("/private_on", 3)
    app.click(app.messages[-2], "Завтра в 10:00")
    assert list(tmp_path.rglob("*.md")) == [path]
    app.message("/private_off", 4)
    app.click(receipt, "🔔 Напомнить")
    path.write_text(
        path.read_text().replace(
            "---\n", "---\nsource_id: 175fbd9d-16a3-4f82-804a-8dffcd792a7d\n", 1
        )
    )
    app.click(app.messages[-1], "Завтра в 10:00")
    assert list(tmp_path.rglob("*.md")) == [path]
    app.click(receipt, "🔔 Напомнить")
    assert "🔒" in app.messages[-1].text
    app.click(app.messages[-1], "Завтра в 10:00")
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    assert read(task)["private"] is True


def test_private_task_only_and_separate_note_receipts(tmp_path: Path) -> None:
    import asyncio

    from aiogram.types import InlineKeyboardMarkup, LinkPreviewOptions

    from tests.integration.article_site import download, process, response
    from tests.integration.test_task_article_plans import COMMENT, MESSAGE

    app = Scenario(tmp_path)
    app.message("/private_on", 1)
    app.click(app.message(MESSAGE), "Только задача со ссылкой")
    review = app.messages[-1]
    assert "Без загрузки" in review.text and COMMENT not in review.text
    app.click(review, "Сохранить задачу со ссылкой")
    assert app.read()["private"] is True
    assert not asyncio.run(process(app))
    app.click(app.messages[-1], "Открыть задачу")
    card = app.messages[-1]
    assert (
        isinstance(card.link_preview_options, LinkPreviewOptions)
        and card.link_preview_options.is_disabled
    )
    assert isinstance(card.reply_markup, InlineKeyboardMarkup)
    assert not any(
        b.text.startswith("Читать")
        for row in card.reply_markup.inline_keyboard
        for b in row
    )
    app.click(app.message(MESSAGE, 3), "Статья и отдельная заметка")
    app.click(app.messages[-1], "Сохранить закладку, заметку и задачу")
    assert not download(app, lambda _: response(status=500))
    receipt = app.messages[-1]
    app.click(receipt, "Открыть заметку")
    assert COMMENT in app.messages[-1].text
    app.click(receipt, "🔔 Напомнить")
    assert COMMENT in app.messages[-1].text and "🔒" in app.messages[-1].text


def test_custom_time_refuses_extra_rules_and_preserves_input(tmp_path: Path) -> None:
    from tests.test_capture import incoming

    app = Scenario(tmp_path)
    app.now = app.now.replace(hour=12, second=45)
    app.click(app.message("/note Материал"), "🔔 Напомнить")
    app.click(app.messages[-1], "Своё время")
    question = incoming(
        message_id=100 + len(app.messages),
        text=app.messages[-1].text,
        **{"from": {"id": app.bot.id, "is_bot": True, "first_name": "Demo"}},
    ).message
    app.message("/save_private", 3)
    for i, text in enumerate(
        (
            "завтра в 15:00, напомни в 14:00",
            "до пятницы в 15:00",
            "каждый день в 15:00",
            "завтра в 15:00 и за час",
        )
    ):
        app.feed(
            incoming(
                text=text, message_id=4 + i, date=app.now, reply_to_message=question
            )
        )
        assert "Уточните" in app.messages[-1].text
    assert "🔒" in app.message("/note Следующий", 9).text


def test_relative_custom_time_preserves_seconds_and_input(tmp_path: Path) -> None:
    from tests.test_capture import incoming

    app = Scenario(tmp_path)
    app.now = app.now.replace(hour=12, second=45)
    app.click(app.message("/note Материал"), "🔔 Напомнить")
    app.click(app.messages[-1], "Своё время")
    question = incoming(
        message_id=100 + len(app.messages),
        text=app.messages[-1].text,
        **{"from": {"id": app.bot.id, "is_bot": True, "first_name": "Demo"}},
    ).message
    app.message("/save_private", 3)
    app.feed(
        incoming(
            text="Через минуту", message_id=4, date=app.now, reply_to_message=question
        )
    )
    preview = app.messages[-1]
    assert "12:31:45" in preview.text and "🔒" in preview.text
    app.now = app.now.replace(minute=31, second=5)
    app.restart()
    app.click(preview, "Создать задачу")
    assert "12:31:45" in app.messages[-1].text
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    assert "Через минуту" in task.read_text() and read(task)["private"] is True
    assert "🔒" not in app.message("/note Следующий", 9).text
    assert not any("🔔" in m.text for m in app.tick("2026-10-06T09:31:44Z"))
    assert len(app.tick("2026-10-06T09:31:45Z")) == 1


def test_resume_published_task_when_note_moved_or_edited(tmp_path: Path) -> None:
    from tests.integration.test_task_article_recovery import stop_after

    app = Scenario(tmp_path)
    receipt = app.message("/note Материал")
    (note,) = tmp_path.rglob("*.md")
    app.click(receipt, "🔔 Напомнить")
    menu = app.messages[-1]
    with stop_after("Задача "):
        app.click(menu, "Завтра в 18:00")
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    original = task.read_bytes()
    note = note.rename(tmp_path / "Другое имя.md")
    note.write_text(note.read_text().replace("Материал", "Новый текст"))
    count = len(app.messages)
    app.restart()
    task_receipt, refresh = app.messages[count:]
    assert app.ids[id(refresh)] == app.ids[id(receipt)] != app.ids[id(task_receipt)]
    assert "🔗 Связанные материалы · 1" in visible(refresh)
    assert "Задача сохранена" in task_receipt.text
    app.click(task_receipt, "Открыть задачу")
    app.click(app.messages[-1], "Читать заметку")
    assert "Новый текст" in app.messages[-1].text
    app.click(menu, "Завтра в 18:00")
    app.restart()
    assert (
        list((tmp_path / "04 Задачи").glob("*.md")) == [task]
        and task.read_bytes() == original
    )
    (alarm,) = app.tick("2026-10-07T15:00Z")
    assert "Материал" in alarm.text


def test_interrupted_publication_allows_fresh_choice_without_overwrite(
    tmp_path: Path,
) -> None:
    from unittest.mock import patch

    from tests.integration.test_task_article_recovery import stop_after

    app = Scenario(tmp_path)
    receipt = app.message("/note Материал")
    (note,) = tmp_path.rglob("*.md")
    app.click(receipt, "🔔 Напомнить")
    with patch("os.link", side_effect=OSError):
        app.click(app.messages[-1], "Завтра в 10:00")
    note.write_text(note.read_text().replace("Материал", "Новый текст"))
    app.restart()
    assert list(tmp_path.rglob("*.md")) == [note]
    app.click(app.messages[-1], "🔔 Напомнить")
    with stop_after("Задача "):
        app.click(app.messages[-1], "Завтра в 18:00")
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    task.write_text(task.read_text().replace("Новый текст", "Моя правка"))
    before = task.read_bytes()
    app.restart()
    app.restart()
    app.tick("2026-10-05T21:30:03Z")
    app.open_task(app.message("/tasks", 3))
    assert "Моя правка" in app.messages[-1].text
    assert task.read_bytes() == before


def test_week_survives_note_and_manual_reschedule(tmp_path: Path) -> None:
    from tests.integration.scenario import visible
    from tests.test_capture import incoming

    app = Scenario(tmp_path)
    receipt = app.message("/note Материал")
    app.click(receipt, "🔔 Напомнить")
    app.click(app.messages[-1], "Завтра в 10:00")
    week = app.message("/week", 3)
    app.open_task(week)
    app.click(app.messages[-1], "Читать заметку")
    note = app.messages[-1]
    count = len(app.messages)
    app.restart()
    (refresh,) = app.messages[count:]
    assert app.ids[id(refresh)] == app.ids[id(receipt)] != app.ids[id(note)]
    assert "🔗 Связанные материалы · 1" in visible(refresh)
    app.click(note, "К задаче")
    assert "К списку" in visible(app.messages[-1])
    app.reschedule(app.messages[-1], "Выбрать дату")
    prompt = incoming(message_id=100 + len(app.messages)).message
    app.restart()
    app.feed(
        incoming(
            text="2026-10-08 в 14:00",
            message_id=9,
            date=app.now,
            reply_to_message=prompt,
        )
    )
    app.click(app.messages[-1], "Применить")
    app.click(app.messages[-1], "К списку")
    assert visible(app.messages[-1]) == visible(app.message("/week", 10))
