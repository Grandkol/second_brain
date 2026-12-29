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
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    task_before = read(task)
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
    assert read(task) == {**task_before, "categories": ["Разработка/Backend"]}
    due = str(task_before["due"]) + "+03:00"
    (alarm,) = app.tick(due)
    assert URL in choose(app, "Открыть задачу", alarm).text and not app.tick(due)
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
    for tag in ("FastAPI", "Python"):
        (matching,) = [item for item in files if tag in str(item["body"])]
        assert matching["tags"] == [tag]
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


def test_recheck_reading_source_when_accepting_a_category_removal(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_article_plans import URL
    from tests.integration.test_task_materials import READ

    app = Scenario(tmp_path)
    enable(app)
    app.sent = app.now = app.sent.replace(hour=18)
    app.message(f"{URL}\n{READ}")
    download(app, lambda _: response("<article>FastAPI на Python</article>"))
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    (source,) = (tmp_path / "02 Материалы").rglob("*.md")
    app.restart()
    original = task.read_bytes()
    before = source.read_text()
    source.write_text(before.replace('["Разработка/Backend"]', "[]"))
    app.restart()
    review = app.message("/review", 9)
    assert "убрать категорию" in review.text.lower()
    source.write_text(before)
    choose(app, "Принять", review)
    assert task.read_bytes() == original


def test_uneditable_bulk_report_and_one_invalid_file_keep_other_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from aiogram import Bot
    from aiogram.methods import EditMessageText

    from tests.integration.article_site import process
    from tests.integration.test_task_bulk import menu
    from tests.integration.test_task_forwards import HIDDEN
    from tests.test_capture import incoming

    app = Scenario(tmp_path)
    enable(app)
    active = choose(app, "Начать сбор", menu(app))
    for n, name in enumerate(("Python", "FastAPI"), 3):
        app.feed(incoming(text=name, forward_origin=HIDDEN, message_id=n))
        assert asyncio.run(process(app))
    report = choose(app, "Завершить сбор", active)
    (invalid,) = [p for p in tmp_path.rglob("*.md") if "Python" in str(read(p)["body"])]
    invalid.write_text(invalid.read_text().replace("---\n", "---\ntags: 1\n", 1))
    original = invalid.read_bytes()
    exchange = app.exchange
    attempted = []

    async def unavailable(bot: Bot, method: object, **kwargs: object) -> object:
        if isinstance(method, EditMessageText):
            assert method.message_id == app.ids[id(report)]
            attempted.append(method.text)
            raise OSError
        return await exchange(bot, method, **kwargs)

    monkeypatch.setattr(app, "exchange", unavailable)
    app.restart()
    app.restart()
    assert len(attempted) == 1 and "Размечено — 1" in str(attempted[0])
    assert invalid.read_bytes() == original and app.messages[-1] == report
    details = choose(app, "Показать сохранённые", report)
    assert "Разработка → Backend" in details.text


def test_task_exclusion_survives_offline_sync_and_cancellation(tmp_path: Path) -> None:
    from datetime import timedelta
    from shutil import copyfile

    from tests.integration.test_task_article_plans import URL
    from tests.integration.test_task_materials import READ
    from tests.integration.test_task_obsidian import proof

    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault)
    enable(app)
    app.sent = app.now = app.sent.replace(hour=18)
    app.message(f"{URL}\n{READ}")
    download(app, lambda _: response("<article>FastAPI на Python</article>"))
    (task,) = (vault / "04 Задачи").glob("*.md")
    (source,) = (vault / "02 Материалы").rglob("*.md")
    app.restart()
    original = read(task)
    peer = copyfile(task, tmp_path / "peer.md")
    assert "Общая версия подтверждена" in app.message(proof(peer), 3).text
    peer.write_text(
        peer.read_text().replace(
            '["Разработка/Backend"]', '["Моя категория"] # оставить'
        )
    )
    copyfile(peer, task)
    app.restart()
    app.now += timedelta(seconds=3)
    app.restart()
    source.write_text(source.read_text() + "\n\nОбучение")
    app.restart()
    assert read(task) == {**original, "categories": ["Моя категория", "Обучение"]}
    assert "# оставить" in task.read_text()
    card = app.open_task(app.message("/tasks", 4))
    assert URL in card.text and "Моя категория" in card.text
    choose(app, "Отменить задачу", card)
    choose(app, "Подтвердить отмену")
    app.restart()
    assert read(task)["status"] == "cancelled" and URL in source.read_text()
    assert not app.tick("2026-10-06T11:00+03:00")


def test_uncertain_study_task_and_service_records(tmp_path: Path) -> None:
    from uuid import uuid4

    app = Scenario(tmp_path)
    enable(app)
    app.message("/task Изучить FastAPI или Python")
    (study,) = tmp_path.rglob("*.md")
    for folder, kind in [
        ("09 Архив", "note"),
        ("Материалы", "summary"),
        ("Сводки", "digest"),
        ("Корзина", "note"),
    ]:
        directory = tmp_path / folder
        directory.mkdir()
        (directory / "legacy.md").write_text(
            f"---\nid: {uuid4()}\ntype: {kind}\n---\nFastAPI"
        )
    before = {p: p.read_bytes() for p in tmp_path.rglob("*.md")}
    app.restart()
    assert all(p.read_bytes() == value for p, value in before.items())
    view = app.message("/review", 9)
    assert "Выбрано 1 из 1" in view.text
    choose(app, "Принять")
    assert read(study).get("tags") or read(study).get("categories")


def test_private_reminder_on_a_note_inherits_inside_the_closed_area(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    enable(app)
    app.message("/save_private", 2)
    app.message("/note FastAPI на Python", 3)
    app.restart()
    choose(app, "🔔 Напомнить")
    choose(app, "Завтра в 10:00")
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    original = read(task)
    assert original["private"] is True
    app.restart()
    assert read(task) == {**original, "categories": ["Разработка/Backend"]}
    opened = choose(app, "Открыть задачу")
    assert "🔒" in opened.text and "Разработка → Backend" in opened.text


def test_replacement_categories_follow_the_current_article(tmp_path: Path) -> None:
    from tests.integration.test_task_article_plans import linked_plan

    app = Scenario(tmp_path)
    enable(app)
    choose(app, "Сохранить статью и задачу", linked_plan(app))
    download(app, lambda _: response("<article>FastAPI</article>"))
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    (source,) = (tmp_path / "02 Материалы").rglob("*.md")
    app.restart()
    original = task.read_bytes()
    source.write_text(
        source.read_text().replace('["Разработка/Backend"]', '["Обучение"]')
    )
    app.restart()
    previous = app.message("/review", 9)
    assert "добавить категорию «Обучение»" in previous.text
    source.write_text(source.read_text().replace('["Обучение"]', '["Финансы"]'))
    app.restart()
    current = app.message("/review", 10)
    choose(app, "Принять", previous)
    assert task.read_bytes() == original
    assert "добавить категорию «Финансы»" in current.text
    choose(app, "Принять", current)
    assert read(task)["categories"] == ["Разработка/Backend", "Финансы"]


def test_manual_restoration_cancels_inherited_removal(tmp_path: Path) -> None:
    from tests.integration.test_task_article_plans import linked_plan

    app = Scenario(tmp_path)
    enable(app)
    choose(app, "Сохранить статью и задачу", linked_plan(app))
    download(app, lambda _: response("<article>FastAPI</article>"))
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    (source,) = (tmp_path / "02 Материалы").rglob("*.md")
    app.restart()
    original = task.read_bytes()
    source.write_text(source.read_text().replace('["Разработка/Backend"]', "[]"))
    app.restart()
    previous = app.message("/review", 9)
    assert "убрать категорию" in previous.text
    task.write_text(task.read_text().replace('["Разработка/Backend"]', "[]"))
    app.restart()
    task.write_bytes(original)
    app.restart()
    current = app.message("/review", 10)
    choose(app, "Принять", previous)
    assert "Предложений пока нет" in current.text
    assert task.read_bytes() == original


def test_current_study_task_card_recovers_label_controls(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    enable(app)
    app.message("/task Изучить FastAPI")
    app.restart()
    original = app.messages[-1]
    card = app.open_task(app.message("/tasks", 3))
    app.reschedule(card, "На завтра")
    app.restart()
    assert "/tasks" in choose(app, "Отменить разметку", original).text
    assert "устарело" in choose(app, "Разметка", card).text
    fresh = app.open_task(app.message("/tasks", 4))
    labels = choose(app, "Разметка", fresh)
    assert "FastAPI" in labels.text
    (task,) = (tmp_path / "Inbox").glob("*.md")
    due = read(task)["due"]
    choose(app, "Отменить разметку", labels)
    assert not read(task)["tags"] and read(task)["due"] == due
    app.message("/task Купить молоко", 5)
    other = app.open_task(app.message("/tasks", 6), 2)
    assert "Купить молоко" in other.text and "Разметка" not in visible(other)
