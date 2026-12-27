import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest
from aiogram.types import LinkPreviewOptions

from tests.integration.article_site import process
from tests.integration.scenario import Scenario, visible
from tests.test_capture import OWNER, incoming

pytestmark = pytest.mark.usefixtures("database")

URL = "http://example.test/статья_(2025)?id=13&x=99#глава"
REPO = "http://github.com/acme/demo"
SAVE = "Сохранить выбранные"


def test_review_marked_and_visible_links_without_side_effects(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    text = f"🔗 Код\n({URL}).\n{URL}"
    update = incoming(
        text=text,
        entities=[
            {"type": "text_link", "url": REPO, "offset": 3, "length": 3},
            {"type": "url", "offset": 8, "length": len(URL)},
        ],
    )
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        app.feed(update)
        initial = app.messages[-1]
        assert (
            isinstance(initial.link_preview_options, LinkPreviewOptions)
            and initial.link_preview_options.is_disabled
        )
        assert initial.text.count(URL) == 2 and initial.text.index(
            REPO
        ) < initial.text.index(URL)
        assert (
            initial.text.count("Обычный") == 3 and "Репозиторий GitHub" in initial.text
        )
        assert (
            "Обычная статья" in initial.text and "Текст и изображения" in initial.text
        )
        app.click(initial, SAVE, sender=OWNER + 1)
        app.click(initial, SAVE, group=True)
        app.click(initial, "Исключить 1")
        app.click(initial, SAVE)
        app.restart()
        app.click(app.messages[-1], "Исключить 2")
        app.click(app.messages[-1], "Исключить 3")
        empty = app.messages[-1]
        assert SAVE not in visible(empty)
        app.click(empty, "Вернуть 1")
        plan = app.messages[-1]
        app.click(plan, "Отмена")
        app.click(plan, SAVE)
        app.feed(update)
        assert "отменён" in app.messages[-1].text
        assert not asyncio.run(process(app)) and not list(tmp_path.rglob("*.md"))
        app.message(f"{URL}\n{REPO}", 4)
        app.click(app.messages[-1], "Сохранить заметку")
        assert app.read()["body"] == f"{URL}\n{REPO}"


def test_choose_rows_and_link_one_task_at_the_original_time(tmp_path: Path) -> None:
    from shutil import copytree

    from tests.integration.article_site import response, site
    from tests.integration.test_task_article_plans import read

    server = tmp_path / "server"
    server.mkdir()
    app = Scenario(server)
    missing = "http://example.test/missing"
    text = f"{URL}\n{REPO}\n{missing}\n{URL}\nМоя мысль для проекта\nПрочитать завтра в 15:00"
    plan = app.message(text)
    assert SAVE not in visible(plan) and "06.10.2026 15:00" in plan.text
    app.click(plan, "Исключить 4")
    app.click(app.messages[-1], "Изменить способ 2")
    app.click(app.messages[-1], "Оставить ссылку")
    app.click(app.messages[-1], "Комментарий к 1")
    app.click(app.messages[-1], "Поручение к 3")
    confirm = app.messages[-1]
    assert "Только ссылка" in confirm.text and SAVE in visible(confirm)
    app.restart()
    app.click(confirm, SAVE)
    app.click(confirm, SAVE)
    app.restart()
    before = len(app.messages)

    async def finish() -> None:
        async with site(
            lambda r: (
                response(status=404)
                if "/missing " in r
                else response("<article>Синтетическая статья</article>")
            )
        ) as requests:
            assert await process(app)
            assert len(app.messages) == before
            while await process(app):
                pass
            assert len(requests) == 2 and "/missing " in requests[1]

    asyncio.run(finish())
    (result,) = app.messages[before:]
    assert (
        "\n1. " in result.text
        and "\n2. " in result.text
        and "\n3. " in result.text
        and "\n4. " not in result.text
    )
    assert "Задача сохранена" in result.text and "Сайт отказал" in result.text
    offline = copytree(server, tmp_path / "offline")
    files = [read(p) for p in (offline / "02 Материалы").rglob("*.md")]
    assert len(files) == 3
    materials = {row["url"]: row for row in files}
    assert "Синтетическая статья" in str(materials[URL]["body"])
    assert "Моя мысль для проекта" in str(materials[URL]["body"])
    assert materials[REPO]["type"] == materials[missing]["type"] == "bookmark"
    assert all("Моя мысль" not in str(materials[u]["body"]) for u in (REPO, missing))
    (task,) = (offline / "04 Задачи").glob("*.md")
    assert read(task)["source_id"] == materials[missing]["id"]
    assert read(task)["due"] == "2026-10-06T15:00"
    app.restart()
    app.click(confirm, SAVE)
    assert not asyncio.run(process(app))
    (signal,) = app.tick("2026-10-06T12:00Z")
    assert "Прочитать" in signal.text and not app.tick("2026-10-06T12:01Z")


def test_private_permissions_per_address_and_revoked_plans(tmp_path: Path) -> None:
    from tests.integration.article_site import download, response
    from tests.integration.test_task_article_plans import read

    app = Scenario(tmp_path)
    app.message("/save_private", 1)
    text = f"{URL}\n{REPO}"
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        app.feed(incoming(text=text, message_id=2, chat={"id": OWNER, "type": "group"}))
        plan = app.message(text)
        assert plan.text.count("🔒") >= 2 and plan.text.count("Только ссылка") == 2
        app.click(plan, "Изменить способ 1")
        app.click(app.messages[-1], "Только текст")
        approved = app.messages[-1]
        assert "Только текст" in approved.text and "разов" in approved.text.lower()
        app.restart()
        app.click(approved, SAVE)
    requests = download(
        app, lambda _: response('<article>Приватный текст<img src="/pic"></article>')
    )
    assert len(requests) == 1 and "example.test" in requests[0]
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        assert asyncio.run(process(app)) and not asyncio.run(process(app))
        assert "🔒" in app.messages[-1].text
        files = list(tmp_path.rglob("*.md"))
        assert len(files) == 2 and all(read(p)["private"] is True for p in files)
        assert "🔒" not in app.message("/note Далее", 3).text
        visible_plan = app.message(text, 4)
        (tmp_path / "02 Материалы/.private").touch()
        app.click(visible_plan, SAVE)
        assert not asyncio.run(process(app))
        assert URL not in app.messages[-1].text and "🔒" in app.messages[-1].text
        assert URL not in app.message(text, 4).text


def test_forward_links_require_an_explicit_action_and_keep_the_quote_inert(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_forwards import HIDDEN

    app = Scenario(tmp_path)
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        app.feed(
            incoming(
                text=f"Код\nПрочитать завтра\n{URL}",
                forward_origin=HIDDEN,
                entities=[{"type": "text_link", "url": REPO, "offset": 0, "length": 3}],
            )
        )
        assert asyncio.run(process(app)) and not asyncio.run(process(app))
        post = app.messages[-1]
        assert "Выбрать ссылки" in visible(post)
        app.restart()
        app.click(post, "Выбрать ссылки")
        first = app.messages[-1]
        assert (
            REPO in first.text
            and URL in first.text
            and "Поручение" not in visible(first)
        )
        app.click(first, "Исключить 2")
        app.click(app.messages[-1], "Изменить способ 1")
        app.click(app.messages[-1], "Оставить ссылку")
        confirm = app.messages[-1]
        app.click(post, "Выбрать ссылки")
        assert app.messages[-1].text == confirm.text
        app.click(confirm, SAVE)
        assert asyncio.run(process(app))
        app.click(post, "Выбрать ссылки")
        assert SAVE not in visible(app.messages[-1]) and not asyncio.run(process(app))
        assert (
            len(list(tmp_path.rglob("*.md"))) == 2
            and "Нет задач" in app.message("/tasks", 5).text
        )


def test_long_collection_result_rechecks_access_on_every_button(tmp_path: Path) -> None:
    from tests.integration.article_site import response, site

    app = Scenario(tmp_path)
    links = [f"http://example.test/row/{number}" for number in range(10)]
    plan = app.message("\n".join(links))
    app.click(plan, "Следующие строки")
    last = app.messages[-1]
    assert links[-1] in last.text
    app.click(last, SAVE)

    async def finish() -> None:
        async with site(lambda _: response(status=403)) as requests:
            while await process(app):
                pass
            assert len(requests) == 10

    asyncio.run(finish())
    result = app.messages[-1]
    assert "1. Сохранена" in result.text and len(result.text) < 4096
    app.click(result, "Следующие строки")
    assert "10. Сохранена" in app.messages[-1].text
    (tmp_path / "02 Материалы/.private").touch()
    app.click(result, "Следующие строки")
    assert "🔒" in app.messages[-1].text and ".md" not in app.messages[-1].text
    app.click(result, "1. Попробовать снова")
    assert ".md" not in app.messages[-1].text
    assert not asyncio.run(process(app))


def test_access_closed_between_rows_stops_download_and_hides_report(
    tmp_path: Path,
) -> None:
    from tests.integration.article_site import download, response
    from tests.integration.test_task_article_plans import read

    app = Scenario(tmp_path)
    text = f"{URL}\n{REPO}"
    plan = app.message(text)
    app.click(plan, SAVE)
    assert (
        len(
            download(
                app,
                lambda _: response(
                    "<article><h1>Скрытый заголовок</h1>Текст</article>"
                ),
            )
        )
        == 1
    )
    (tmp_path / "02 Материалы/.private").touch()
    before = len(app.messages)
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        app.restart()
        assert asyncio.run(process(app))
        app.click(plan, SAVE)
        app.message(text)
        assert not asyncio.run(process(app))
    assert "🔒" in app.messages[before].text
    for message in app.messages[before:]:
        assert (
            "Скрытый" not in visible(message)
            and URL not in visible(message)
            and REPO not in visible(message)
        )
    files = [read(p) for p in tmp_path.rglob("*.md")]
    assert len(files) == 2
    (closed,) = [item for item in files if item["url"] == REPO]
    assert closed["private"] is True and closed["type"] == "bookmark"
