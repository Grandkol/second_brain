import re
from pathlib import Path

import pytest

from tests.integration.article_site import download, response
from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_article_plans import read
from tests.integration.test_task_knowledge import choose, enable

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def test_local_article_keeps_original_receipt_and_source_version(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    enable(app)
    receipt = app.message("http://example.test/guide")
    page = "<article><h1>Пособие</h1><p>FastAPI на Python</p></article>"
    assert len(download(app, lambda _: response(page))) == 1
    original = app.read()
    count = len(app.messages)
    app.restart()
    app.restart()
    assert app.read() == {
        **original,
        "categories": ["Разработка/Backend"],
        "tags": ["Python", "FastAPI"],
    }
    assert len(app.messages) == count + 1 and app.edits == [app.ids[id(receipt)]] * 2
    card = app.messages[-1]
    assert "Разработка → Backend" in card.text and "Отменить разметку" in visible(card)
    assert "Читать статью" not in visible(card)
    choose(app, "Отменить разметку")
    assert app.read() == {**original, "categories": [], "tags": []}


def test_bookmark_comment_survives_retry_and_new_article_versions(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_article_plans import URL, linked_plan
    from tests.integration.test_task_versions import CHECK, SAVE

    app = Scenario(tmp_path)
    enable(app)
    plan = linked_plan(app, f"{URL}\nМоя мысль — Python\nПрочитать завтра вечером")
    choose(app, "Сохранить статью и задачу", plan)
    assert len(download(app, lambda _: response(status=503))) == 1
    app.restart()
    (source,) = (tmp_path / "02 Материалы").rglob("*.md")
    assert read(source)["tags"] == ["Python"]
    choose(app, "Попробовать снова")
    assert len(download(app, lambda _: response("<article>FastAPI</article>"))) == 1
    app.restart()
    card = app.messages[-1]
    assert read(source)["tags"] == ["Python", "FastAPI"]
    source.write_text(
        re.sub(r"(?m)^tags:\s*\[.*?\]\n", "", source.read_text()).replace(
            "---\n", "---\ncustom: 33\n", 1
        )
    )
    assert "tags" not in read(source)
    app.restart()
    choose(app, CHECK, card)
    download(app, lambda _: response("<article>Руководство</article>"))
    choose(app, SAVE)
    app.restart()
    assert read(source)["version"] == 2 and "tags" not in read(source)
    choose(app, "История версий", card)
    choose(app, "Версия 1")
    choose(app, "Восстановить")
    choose(app, "Подтвердить восстановление")
    app.restart()
    current = read(source)
    assert "tags" not in current and current["custom"] == 33
    assert current["version"] == 3 and current["url"] == URL
    assert "FastAPI" in str(current["body"]) and "Моя мысль — Python" in str(
        current["body"]
    )


def test_private_voice_and_repository_use_local_saved_content(tmp_path: Path) -> None:
    from io import BytesIO
    from unittest.mock import Mock, patch

    from aiogram import Bot

    from second_brain.voice import Speech
    from tests.integration.test_task_mixed import ProviderCapture
    from tests.integration.test_task_sources import REPO
    from tests.integration.test_task_voice import AUDIO, speak

    vault = tmp_path / "server"
    vault.mkdir()
    transcribe = Mock(return_value="Заметка. Приватныймаркер FastAPI")
    wire = ProviderCapture({})
    app = Scenario(
        vault,
        speech=Speech(tmp_path / "spool", transcribe),
        provider=wire.provider("Fast"),
    )
    enable(app)
    app.message("/save_private", 2)
    with patch.object(Bot, "download", return_value=BytesIO(AUDIO)) as fetch:
        speak(app)
        speak(app)
        app.restart()
        assert "🔒" in app.messages[-1].text and app.read()["tags"] == ["FastAPI"]
        (audio,) = vault.rglob("*.ogg")
        assert audio.read_bytes() == AUDIO
        app.message(REPO, 4)
        page = '<meta property="og:description" content="Camera"><div id="readme"><article class="markdown-body">Guide to Python</article></div>'
        assert len(download(app, lambda _: response(page))) == 1
        with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
            app.restart()
            app.restart()
        fetch.assert_awaited_once()
        transcribe.assert_called_once()
    (repo,) = (vault / "02 Материалы").rglob("*.md")
    assert read(repo)["tags"] == ["Python"] and read(repo)["source_kind"] == "github"
    assert not wire.bodies and not (vault / "05 Конспекты").exists()


def test_study_task_keeps_actions_and_ignores_routine_tasks(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    enable(app)
    app.sent = app.now = app.sent.replace(hour=8)
    receipt = app.message("/task Изучить FastAPI завтра в 12:00")
    (study,) = tmp_path.rglob("*.md")
    original = read(study)
    app.message("/task Купить молоко", 3)
    app.message("/task Каждый день в 9 изучать Python", 4)
    app.message("/task Купить книгу FastAPI", 5)
    untouched = {p: p.read_bytes() for p in tmp_path.rglob("*.md") if p != study}
    assert len(untouched) == 3
    count = len(app.messages)
    app.restart()
    assert read(study) == {
        **original,
        "categories": ["Разработка/Backend"],
        "tags": ["FastAPI"],
    }
    assert all(p.read_bytes() == raw for p, raw in untouched.items())
    assert len(app.messages) == count + 1 and app.edits[-1] == app.ids[id(receipt)]
    card = app.messages[-1]
    assert "Отменить разметку" in visible(card)
    choose(app, "Выполнено", card)
    assert read(study)["status"] == "completed"
    app.restart()
    assert not any("FastAPI" in m.text for m in app.tick("2026-10-06T09:00Z"))


def test_reading_inherits_only_categories_and_preserves_signal_and_link(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_article_plans import URL, linked_plan

    app = Scenario(tmp_path)
    enable(app)
    choose(app, "Сохранить статью и задачу", linked_plan(app))
    download(app, lambda _: response("<article>FastAPI на Python</article>"))
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    (source,) = (tmp_path / "02 Материалы").rglob("*.md")
    original = read(task)
    app.restart()
    assert read(task) == {**original, "categories": ["Разработка/Backend"]}
    card = app.messages[-1]
    opened = choose(app, "Открыть задачу", card)
    assert URL in opened.text and "Разработка → Backend" in opened.text
    source.write_text(
        source.read_text().replace(
            '["Разработка/Backend"]',
            '["Разработка/Backend", "Обучение", "Вне словаря"]',
        )
    )
    app.restart()
    assert read(task) == {**original, "categories": ["Разработка/Backend", "Обучение"]}
    due = str(original["due"]) + "+03:00"
    (alarm,) = app.tick(due)
    assert "Прочитать статью" in alarm.text
    assert not app.tick(due)
    choose(app, "Готово", alarm)
    assert (
        read(task)["status"] == "completed"
        and read(task)["source_id"] == read(source)["id"]
    )
    assert read(source)["url"] == URL and read(source)["version"] == 1


def test_two_forwards_and_album_edit_one_report(tmp_path: Path) -> None:
    import asyncio
    from datetime import timedelta
    from unittest.mock import patch

    from tests.integration.article_site import process
    from tests.integration.test_task_albums import part, photo
    from tests.integration.test_task_bulk import menu
    from tests.integration.test_task_forwards import HIDDEN
    from tests.test_capture import incoming

    app = Scenario(tmp_path)
    enable(app)
    active = choose(app, "Начать сбор", menu(app))
    updates = [
        incoming(text="Библиотека FastAPI", forward_origin=HIDDEN, message_id=3),
        incoming(text="Описание Python", forward_origin=HIDDEN, message_id=4),
        part(5, "album", "Фотография"),
        part(6, "album", "Идеи"),
    ]
    for update in updates:
        app.feed(update)
    app.now += timedelta(seconds=4)
    with patch.object(app.bot, "download", side_effect=photo) as fetch:
        for _ in range(3):
            assert asyncio.run(process(app))
        assert app.messages[-1] == active
        report = choose(app, "Завершить сбор", active)
        count = len(app.messages)
        app.restart()
        for update in updates:
            app.feed(update)
        app.restart()
        assert fetch.await_count == 2
    files = [read(p) for p in tmp_path.rglob("*.md")]
    assert len(files) == 3
    assert sorted(str(item.get("tags", [])) for item in files) == [
        "['FastAPI']",
        "['Python']",
        "[]",
    ]
    (album,) = [item for item in files if "Фотография" in str(item["body"])]
    assert album["categories"] == ["Идеи"]
    assert len(app.messages) == count + 1 and app.edits == [app.ids[id(report)]]
    assert "Размечено — 3" in app.messages[-1].text
    details = choose(app, "Показать сохранённые")
    assert visible(details).count("Открыть материал") == 3
    assert "Разработка → Backend" in details.text


def test_closed_source_suggests_only_private_removal_and_cannot_add_more(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_article_plans import linked_plan

    app = Scenario(tmp_path)
    enable(app)
    choose(app, "Сохранить статью и задачу", linked_plan(app))
    download(app, lambda _: response("<article>FastAPI</article>"))
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    (source,) = (tmp_path / "02 Материалы").rglob("*.md")
    app.restart()
    original = task.read_bytes()
    assert read(task)["categories"] == ["Разработка/Backend"]
    (source.parent / ".private").touch()
    source.write_text(source.read_text() + "\n\nЗдоровье")
    app.restart()
    assert "Здоровье" in str(read(source)["categories"])
    assert task.read_bytes() == original
    review = app.message("/review", 9)
    assert "🔒" in review.text and "убрать категорию" in review.text.lower()
    assert "Здоровье" not in review.text
    choose(app, "Принять")
    app.restart()
    assert not read(task).get("categories")
    assert read(task)["status"] == "active"


def test_partial_article_waits_until_all_linked_results_are_durable(
    tmp_path: Path,
) -> None:
    import asyncio

    from tests.disk import fail_directory_sync
    from tests.integration.article_site import process
    from tests.integration.test_task_article_plans import URL

    app = Scenario(tmp_path)
    enable(app)
    choice = app.message(f"{URL}\nМоя мысль — FastAPI\nПрочитать завтра вечером")
    choose(app, "Статья и отдельная заметка", choice)
    choose(app, "Сохранить статью, заметку и задачу")
    folder = tmp_path / "04 Задачи"
    folder.mkdir()
    with fail_directory_sync(folder, OSError()):
        download(app, lambda _: response("<article>FastAPI на Python</article>"))
    assert "Не удалось завершить сохранение" in app.messages[-1].text
    files = list(tmp_path.rglob("*.md"))
    assert len(files) == 3
    saved = [p.read_bytes() for p in files]
    app.restart()
    assert [p.read_bytes() for p in files] == saved
    assert asyncio.run(process(app))
    app.restart()
    assert all(read(f)["categories"] == ["Разработка/Backend"] for f in files)
