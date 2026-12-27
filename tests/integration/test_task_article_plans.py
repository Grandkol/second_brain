import asyncio
from datetime import datetime
from pathlib import Path
from uuid import UUID

import pytest
from aiogram.methods import SendMessage
from aiogram.types import LinkPreviewOptions
from ruamel.yaml import YAML

from tests.integration.article_site import download, process, response
from tests.integration.scenario import Scenario, visible
from tests.test_capture import OWNER

pytestmark = pytest.mark.usefixtures("database")

URL = "http://example.test/статья_(2025)?id=13&x=99#глава"
COMMENT = "Моя мысль — такой подход пригодится для проекта"
MESSAGE = f"{URL}\n{COMMENT}\nПрочитать завтра вечером"
PAGE = response("<article><h1>Встреча в 15:00</h1><p>Завтра позвонить</p></article>")


def read(path: Path) -> dict[str, object]:
    header, body = path.read_text()[4:].split("\n---\n", 1)
    return {**YAML(typ="safe").load(header), "body": body}


def linked_plan(app: Scenario, message: str = MESSAGE) -> SendMessage:
    choice = app.message(message)
    assert "Что сохранить?" in choice.text
    app.click(choice, "Статья с комментарием")
    return app.messages[-1]


def test_confirmed_plan_saves_linked_task_and_reminds_once(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.now = app.sent = datetime.fromisoformat("2026-12-24T18:00+03:00")
    app.message("/settings вечером 20:00", 1)
    plan = linked_plan(app)
    for part in (
        "Проверьте план",
        URL,
        COMMENT,
        "Обычный",
        "Прочитать статью",
        "25.12.2026 20:00",
        "Напоминание в срок",
    ):
        assert part in plan.text
    assert (
        isinstance(plan.link_preview_options, LinkPreviewOptions)
        and plan.link_preview_options.is_disabled
    )
    app.restart()
    app.click(plan, "Сохранить статью и задачу", sender=OWNER + 1)
    app.click(plan, "Сохранить статью и задачу", group=True)
    assert app.messages[-1] == plan
    assert not asyncio.run(process(app)) and not list(tmp_path.rglob("*.md"))
    assert "Нет задач" in app.message("/tasks", 3).text
    app.click(plan, "Сохранить статью и задачу")
    assert app.messages[-1].text == "Ссылка принята"
    assert len(download(app, lambda _: PAGE)) == 1
    receipt = app.messages[-1].text
    for part in (
        "Статья сохранена",
        "Комментарий сохранён",
        "Задача сохранена",
        "25.12.2026 20:00",
        "Напоминание в срок",
    ):
        assert part in receipt
    (article,) = (tmp_path / "02 Материалы/Статьи").glob("*.md")
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    source, item = read(article), read(task)
    assert source["url"] == URL and f"## Мой комментарий\n\n{COMMENT}" in str(
        source["body"]
    )
    assert UUID(str(source["id"])) != UUID(str(item["id"]))
    assert item["source_id"] == source["id"]
    assert item["source_link"] == f"[[02 Материалы/Статьи/{article.stem}]]"
    assert item["due"] == "2026-12-25T20:00" and item["status"] == "active"
    app.click(plan, "Сохранить статью и задачу")
    assert not asyncio.run(process(app))
    assert not app.tick("2026-12-25T16:59Z")
    (signal,) = app.tick("2026-12-25T17:00Z")
    assert "Прочитать статью" in signal.text and not app.tick("2026-12-25T17:01Z")


def answer(app: Scenario, text: str, number: int) -> None:
    from tests.test_capture import incoming

    app.feed(
        incoming(
            text=text,
            message_id=number,
            date=app.sent,
            reply_to_message=incoming(message_id=100 + len(app.messages)).message,
        )
    )


def test_review_edits_rejects_stale_confirmations_and_cancel(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    original = linked_plan(app)
    app.click(original, "Изменить план")
    app.click(app.messages[-1], "Комментарий")
    answer(app, "Новый комментарий", 3)
    reviewed = app.messages[-1]
    assert "Новый комментарий" in reviewed.text and COMMENT not in reviewed.text
    app.click(reviewed, "Изменить план")
    app.click(app.messages[-1], "Срок")
    app.restart()
    app.sent = app.now
    answer(app, "завтра в 16:00", 4)
    latest = app.messages[-1]
    assert "07.10.2026 16:00" in latest.text
    app.click(original, "Сохранить статью и задачу")
    app.click(reviewed, "Сохранить статью и задачу")
    app.click(latest, "Отмена")
    app.click(latest, "Сохранить статью и задачу")
    assert not asyncio.run(process(app)) and not list(tmp_path.rglob("*.md"))
    assert not app.tick("2026-10-07T13:00Z")


def test_task_only_carries_literal_url_without_source_or_download(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    plan = app.message(f"Может, прочитать завтра ({URL})?")
    assert "06.10.2026" in plan.text and URL in plan.text
    app.click(plan, "Сохранить задачу со ссылкой")
    assert "Задача сохранена" in app.messages[-1].text
    app.restart()
    assert not asyncio.run(process(app))
    item = app.read()
    assert item["type"] == "task" and item["due"] == "2026-10-06"
    assert (
        URL in str(item["body"])
        and "source_id" not in item
        and "source_link" not in item
    )
    assert "прочитать" in visible(app.message("/today", 3)).lower()
    assert not app.tick("2026-10-06T17:00Z")


@pytest.mark.parametrize(
    "extra",
    ["https://example.test/other", "Прислать отзыв", "и отправить отзыв"],
    ids=["urls", "lines", "actions"],
)
def test_multiple_choices_only_save_the_complete_message(
    tmp_path: Path, extra: str
) -> None:
    app = Scenario(tmp_path)
    text = (
        f"{URL}\nПрочитать завтра" + (" " if extra.startswith("и ") else "\n") + extra
    )
    question = app.message(text)
    assert "отдельно" in question.text and not asyncio.run(process(app))
    assert not list(tmp_path.rglob("*.md"))
    app.click(question, "Сохранить заметку")
    assert app.read()["body"] == text
    app.restart()
    assert "Нет задач" in app.message("/tasks", 3).text and not asyncio.run(
        process(app)
    )


def test_private_plan_separate_note_linked_once_without_network(tmp_path: Path) -> None:
    from unittest.mock import patch

    app = Scenario(tmp_path)
    app.message("/save_private", 1)
    first = linked_plan(app)
    plan = app.message(MESSAGE)
    assert plan.text == first.text
    app.click(plan, "Назад")
    assert "🔒" in plan.text and "без загрузки" in plan.text
    app.click(app.messages[-1], "Статья и отдельная заметка")
    latest = app.messages[-1]
    assert "Отдельная заметка" in latest.text
    app.click(first, "Сохранить закладку и задачу")
    assert not asyncio.run(process(app))
    app.click(latest, "Сохранить закладку, заметку и задачу")
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        assert asyncio.run(process(app))
    assert "Заметка сохранена" in app.messages[-1].text
    files = list(tmp_path.rglob("*.md"))
    assert len(files) == 3 and len({read(p)["id"] for p in files}) == 3
    assert all(
        read(p)["private"] is True
        and not any(
            word in p.name
            for word in ("Тема", "пример", "проект", "Прочитать", "example")
        )
        for p in files
    )
    (note,) = (tmp_path / "01 Заметки").glob("*.md")
    (bookmark,) = (tmp_path / "02 Материалы/Статьи").glob("*.md")
    assert read(bookmark)["url"] == URL and read(bookmark)["type"] == "bookmark"
    assert read(note)["source_id"] == read(bookmark)["id"]
    assert COMMENT in note.read_text() and COMMENT not in bookmark.read_text()
    assert "🔒" not in app.message("/note Новая", 3).text


def test_uncertain_intent_allows_material_only_without_losing_words(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    maybe = "Может, прочитать завтра в 12:00?"
    plan = app.message(f"{URL}\n{maybe}")
    assert "поручение" in plan.text and maybe in plan.text
    app.click(plan, "Сохранить только статью")
    assert len(download(app, lambda _: PAGE)) == 1
    assert maybe in str(app.read()["body"])
    assert "Нет задач" in app.message("/tasks", 3).text
    assert not app.tick("2026-10-06T09:00Z")


def test_uncertain_date_requires_new_review_before_no_deadline(tmp_path: Path) -> None:
    from aiogram.types import InlineKeyboardMarkup

    app = Scenario(tmp_path)
    plan = app.message(f"{URL}\nПрочитать завтра в 12:00 или 16:00")
    assert "Уточните дату" in plan.text and isinstance(
        plan.reply_markup, InlineKeyboardMarkup
    )
    assert not any(
        b.text in ("Сохранить статью и задачу", "Сохранить задачу со ссылкой")
        for row in plan.reply_markup.inline_keyboard
        for b in row
    )
    app.click(plan, "Без срока")
    review = app.messages[-1]
    assert "без срока и напоминаний" in review.text and not list(tmp_path.rglob("*.md"))
    app.click(review, "Сохранить задачу со ссылкой")
    assert "due" not in app.read()


def test_changed_source_before_task_confirmation_blocks_reminder(
    tmp_path: Path,
) -> None:
    import os
    from unittest.mock import patch

    app = Scenario(tmp_path)
    app.click(linked_plan(app), "Сохранить статью и задачу")
    link = os.link

    def change(src: str, dst: str, *, dst_dir_fd: int) -> None:
        link(src, dst, dst_dir_fd=dst_dir_fd)
        if (tmp_path / "04 Задачи").is_dir():
            (source,) = (tmp_path / "02 Материалы/Статьи").glob("*.md")
            source.write_text(source.read_text() + "\nПравка")

    with patch("os.link", change):
        download(app, lambda _: PAGE)
    assert "не подтвержден" in app.messages[-1].text
    app.restart()
    assert not app.tick("2026-10-06T16:59Z")
    assert not app.tick("2026-10-06T17:00Z")


@pytest.mark.parametrize(
    ("button", "state"),
    [("Выполнено", "completed"), ("Отменить задачу", "cancelled")],
    ids=["done", "cancel"],
)
def test_offline_edits_reschedule_without_losing_comment(
    tmp_path: Path, button: str, state: str
) -> None:
    from shutil import copytree

    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault)
    app.click(linked_plan(app), "Сохранить статью и задачу")
    download(app, lambda _: PAGE)
    desktop = copytree(vault, tmp_path / "desktop")
    (task,) = (desktop / "04 Задачи").glob("*.md")
    (source,) = (desktop / "02 Материалы/Статьи").glob("*.md")
    source.write_text(source.read_text().replace(COMMENT, "Исправленный комментарий"))
    task.write_text(
        task.read_text()
        .replace("T20:00", "T21:00")
        .replace("status: active", "status: active\nproject: Пример")
    )
    copytree(desktop, vault, dirs_exist_ok=True)
    assert not app.tick("2026-10-06T06:58Z")
    assert not app.tick("2026-10-06T06:59Z")
    (digest,) = app.tick("2026-10-06T07:00Z")
    assert "21:00" in digest.text and "20:00" not in digest.text
    today = app.message("/today", 3)
    assert "21:00" in visible(today) and "21:00" in app.open_task(today).text
    assert not app.tick("2026-10-06T17:00Z")
    (signal,) = app.tick("2026-10-06T18:00Z", workers=2)
    app.close_from_alarm(signal, button)
    result = read(vault / task.relative_to(desktop))
    assert result["status"] == state and result["project"] == "Пример"
    assert result["source_id"] == read(source)["id"]
    assert (vault / source.relative_to(desktop)).read_bytes() == source.read_bytes()
    assert "Исправленный комментарий" in source.read_text()
    assert not app.tick("2026-10-06T18:01Z")


@pytest.mark.parametrize("delay", [0, 59, 60])
def test_unavailable_page_still_delivers_one_reminder(
    tmp_path: Path, delay: int
) -> None:
    from datetime import timedelta

    app = Scenario(tmp_path)
    app.now = app.sent = datetime.fromisoformat("2026-12-24T18:00+03:00")
    app.click(linked_plan(app), "Сохранить статью и задачу")
    due = datetime.fromisoformat("2026-12-25T17:00Z")

    def delayed_failure(request: str) -> bytes:
        app.now = due + timedelta(seconds=delay)
        return response(status=403)

    assert len(download(app, delayed_failure)) == 1
    assert "Сохранена только ссылка" in app.messages[-1].text
    assert "Задача сохранена" in app.messages[-1].text
    (bookmark,) = (tmp_path / "02 Материалы/Статьи").glob("*.md")
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    assert COMMENT in bookmark.read_text() and read(bookmark)["reason"]
    assert read(task)["source_id"] == read(bookmark)["id"]
    (notification,) = app.tick(app.now.isoformat())
    assert "Прочитать статью" in notification.text
    assert ("Пропущенные напоминания" in notification.text) == (delay == 60)
    app.restart()
    assert not asyncio.run(process(app)) and not app.tick("2026-12-25T17:02Z")


def test_corrected_task_is_linked_and_duplicate_returns_result(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.click(linked_plan(app), "Изменить план")
    app.click(app.messages[-1], "Поручение")
    answer(app, "Проверить предложение завтра в 09:00", 3)
    reviewed = app.messages[-1]
    assert (
        "Проверить предложение" in reviewed.text and "06.10.2026 09:00" in reviewed.text
    )
    app.click(reviewed, "Сохранить статью и задачу")
    download(app, lambda _: PAGE)
    receipt = app.messages[-1].text
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    assert "Проверить предложение" in str(read(task)["body"])
    assert app.message(MESSAGE).text == receipt and not asyncio.run(process(app))


@pytest.mark.parametrize(
    ("private", "selection", "requests"),
    [
        (False, "Только ссылка", 0),
        (True, "Только текст", 1),
        (True, "Текст и изображения", 2),
    ],
    ids=["bookmark", "text", "images"],
)
@pytest.mark.usefixtures("legacy_web_images")
def test_selected_download_mode_visible_before_confirmation(
    tmp_path: Path, private: bool, selection: str, requests: int
) -> None:
    app = Scenario(tmp_path)
    if private:
        app.message("/private_on", 1)
    first = app.message(f"{URL}\n{COMMENT}")
    app.click(first, selection)
    review = app.messages[-1]
    assert selection in review.text and not asyncio.run(process(app))
    assert not list(tmp_path.rglob("*.md"))
    app.click(review, "Сохранить статью" if requests else "Сохранить закладку")
    html = response('<article><h1>Проба</h1><p>Текст<img src="/image"></p></article>')
    assert len(download(app, lambda _: html)) == requests
    source = app.read()
    assert source["private"] is private and COMMENT in str(source["body"])
    assert source["type"] == ("article" if requests else "bookmark")
    assert "Нет задач" in app.message("/tasks", 3).text


def test_private_standalone_reminder_disables_telegram_preview(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/save_private", 1)
    app.click(app.message(MESSAGE), "Только задача со ссылкой")
    app.click(app.messages[-1], "Сохранить задачу со ссылкой")
    (signal,) = app.tick("2026-10-06T17:00Z")
    assert URL in signal.text and app.read()["private"]
    assert (
        isinstance(signal.link_preview_options, LinkPreviewOptions)
        and signal.link_preview_options.is_disabled
    )


def test_long_comment_keeps_all_words_before_confirmation(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    comment = "Мысль · " + "ф" * 3980
    app.message(f"{URL}\n{comment}")
    assert len(app.messages) > 1 and all(
        len(part.text) <= 4096 for part in app.messages
    )
    assert comment in "".join(part.text for part in app.messages)
    app.click(app.messages[-1], "Сохранить статью")
    download(app, lambda _: PAGE)
    assert comment in str(app.read()["body"])


def test_explicit_commands_keep_urls_as_text(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message(f"/note {MESSAGE}")
    app.message("/task Прочитать http://example.test/guide", 3)
    app.restart()
    assert not asyncio.run(process(app))
    items = [read(p) for p in (tmp_path / "Inbox").glob("*.md")]
    assert len(items) == 2 and any(item["body"] == MESSAGE for item in items)
    assert any(
        item.get("type") == "task" and "http://example.test/guide" in str(item["body"])
        for item in items
    )


def test_closed_task_folder_makes_entire_plan_private(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    folder = tmp_path / "04 Задачи"
    folder.mkdir()
    (folder / ".private").touch()
    plan = linked_plan(app)
    assert "🔒" in plan.text and "без загрузки" in plan.text
    app.click(plan, "Сохранить закладку и задачу")
    assert not download(app, lambda _: PAGE)
    assert len(list(tmp_path.rglob("*.md"))) == 2 and all(
        read(p)["private"] for p in tmp_path.rglob("*.md")
    )
