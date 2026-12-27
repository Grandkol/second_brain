import asyncio
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.integration.article_site import download, process, response
from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_sources import PAGE, POST, REPO

pytestmark = pytest.mark.usefixtures("database")


def test_source_folders_control_single_and_collection_access(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    folder = tmp_path / "02 Материалы" / "GitHub"
    folder.mkdir(parents=True)
    (folder / ".private").touch()
    plan = app.message(REPO)
    assert "🔒" in plan.text
    app.click(plan, "Сохранить закладку")
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        assert asyncio.run(process(app))
        assert list(folder.glob("*.md"))
        selection = app.message(f"{REPO}2\n{POST}", 3)
        assert "🔒" in selection.text
        app.click(selection, "Сохранить выбранные")
        assert asyncio.run(process(app)) and asyncio.run(process(app))
    assert len(list(folder.glob("*.md"))) == 2
    assert list((folder.parent / "Telegram").glob("*.md"))


def test_retry_hides_web_receipt_after_folder_closes(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message(POST)
    with (
        patch.object(app, "exchange", side_effect=asyncio.CancelledError),
        pytest.raises(asyncio.CancelledError),
    ):
        download(app, lambda _: response(PAGE))
    (file,) = tmp_path.rglob("*.md")
    (file.parent / ".private").touch()
    app.now += timedelta(minutes=2)
    assert asyncio.run(process(app))
    reply = app.messages[-1]
    assert "🔒" in reply.text and file.name not in reply.text
    assert "Полевой журнал" not in visible(reply) and not reply.reply_markup


def test_one_shot_private_match_waits_for_private_mode(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/save_private", 1)
    app.click(app.message(f"{REPO}\n{REPO}"), "Сохранить выбранные")
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        assert asyncio.run(process(app)) and asyncio.run(process(app))
        assert app.read()["private"] is True
        result = app.messages[-1]
        assert "Совпадение" not in visible(result) and REPO not in visible(result)
        assert "/private_on" in result.text
        app.click(result, "2. Выбрать действие")
        assert REPO not in visible(app.messages[-1])
        app.restart()
        app.message("/private_on", 3)
        app.click(result, "2. Выбрать действие")
        assert REPO in app.messages[-1].text
        app.click(app.messages[-1], "Открыть материал")
        assert not asyncio.run(process(app))
        assert app.read()["url"] == REPO


def test_renamed_match_requires_fresh_task_confirmation(tmp_path: Path) -> None:
    from tests.integration.test_task_article_images import HTTP
    from tests.integration.test_task_article_plans import read

    app = Scenario(tmp_path)
    app.message(HTTP)
    download(app, lambda _: response("<article>Первый текст</article>"))
    (original,) = tmp_path.rglob("*.md")
    task = "Прочитать завтра в 15:00"
    app.message(f"{HTTP}\n{task}", 3)
    assert asyncio.run(process(app))
    stale = app.messages[-1]
    moved = original.rename(tmp_path / "Новая глава.md")
    app.restart()
    app.click(stale, "Подтвердить привязку")
    updated = app.messages[-1]
    assert moved.name in updated.text and "06.10.2026 15:00" in updated.text
    app.click(stale, "Сохранить отдельную копию")
    assert not asyncio.run(process(app))
    assert list(tmp_path.rglob("*.md")) == [moved]
    app.click(updated, "Подтвердить привязку")
    assert asyncio.run(process(app))
    (saved,) = (tmp_path / "04 Задачи").glob("*.md")
    assert read(saved)["source_id"] == read(moved)["id"]
    assert read(saved)["due"] == "2026-10-06T15:00"


@pytest.mark.usefixtures("legacy_web_images")
def test_repeated_comparison_after_move_relinks_images(tmp_path: Path) -> None:
    import re
    from urllib.parse import unquote

    from tests.integration.test_task_article_images import HTTP, PNG, illustrated
    from tests.integration.test_task_article_plans import read

    app = Scenario(tmp_path)
    app.message(HTTP)
    download(app, lambda _: response("<article>Исходный текст</article>"))
    (original,) = tmp_path.rglob("*.md")
    app.click(app.messages[-1], "Проверить обновление")
    download(app, illustrated)
    moved = original.rename(tmp_path / "Заголовок.md")
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        app.click(app.messages[-1], "Подтвердить обновление")
        app.restart()
        app.click(app.messages[-1], "Сравнить заново")
        app.click(app.messages[-1], "Подтвердить обновление")
        assert read(moved)["version"] == 2
        (link,) = re.findall(r"!\[\]\((.+?)\)", moved.read_text())
        assert (moved.parent / unquote(link)).read_bytes() == PNG


def test_album_review_hides_closed_projects_and_their_ids(tmp_path: Path) -> None:
    from tests.integration.test_task_albums import part, photo

    app = Scenario(tmp_path)
    with patch.object(app.bot, "download", side_effect=photo):
        app.feed(part(4, "A", "Первый"))
        app.now += timedelta(seconds=3)
        assert asyncio.run(process(app))
        card = app.messages[-1]
        (file,) = tmp_path.rglob("*.md")
        projects = tmp_path / "03 Проекты"
        (projects / "Закрытые").mkdir(parents=True)
        ids = [f"00000000-0000-4000-8000-00000000000{i}" for i in range(3)]
        for i, label in enumerate(["Закрытые/Секрет", "Производный", "Открытый"]):
            extra = f"source_id: {ids[0]}\n" if i == 1 else ""
            (projects / f"{label}.md").write_text(
                f"---\nid: {ids[i]}\n{extra}---\n# Проект"
            )
            app.click(card, "Связать с проектом")
            app.click(app.messages[-1], label)
            assert ids[i] in file.read_text()
        (projects / "Закрытые/.private").touch()
        app.feed(part(5, "A", "Второй"))
        app.click(app.messages[-1], "Сравнить дополнение")
        assert asyncio.run(process(app))
        review = visible(app.messages[-1])
        assert "Открытый" in review and "Второй" in review
        assert all(
            secret not in review for secret in ("Секрет", "Производный", *ids[:2])
        )
        app.click(app.messages[-1], "Добавить к альбому")
        assert all(key in file.read_text() for key in ids)
        assert "Второй" in file.read_text()


def test_late_album_download_interrupted_needs_explicit_retry(tmp_path: Path) -> None:
    from tests.integration.test_task_albums import part, photo
    from tests.integration.test_task_article_plans import read

    app = Scenario(tmp_path)
    with patch.object(app.bot, "download", side_effect=photo) as telegram:
        app.feed(part(4, "A", "Начало"))
        app.now += timedelta(seconds=3)
        assert asyncio.run(process(app))
        (file,) = tmp_path.rglob("*.md")
        app.feed(part(5, "A", "Поздний кадр"))
        offer = app.messages[-1]
        app.click(offer, "Сравнить дополнение")
        with (
            patch.object(app.bot, "download", side_effect=asyncio.CancelledError),
            pytest.raises(asyncio.CancelledError),
        ):
            asyncio.run(process(app))
        app.restart()
        assert asyncio.run(process(app))
        assert not asyncio.run(process(app))
        assert "Сравнить дополнение" in visible(app.messages[-1])
        assert read(file)["version"] == 1 and telegram.call_count == 1
        app.click(offer, "Сравнить дополнение")
        assert not asyncio.run(process(app))
        app.click(offer, "Сравнить дополнение", query="retry")
        assert asyncio.run(process(app))
        assert "Поздний кадр" in app.messages[-1].text
        app.click(app.messages[-1], "Добавить к альбому")
        assert read(file)["version"] == 2 and "Поздний кадр" in file.read_text()
        assert [call.args[0] for call in telegram.call_args_list] == ["4", "5"]
        app.click(offer, "Сравнить дополнение")
        assert not asyncio.run(process(app))


@pytest.mark.parametrize("kind", ["late", "retry"])
def test_failed_forward_comparison_delivery_is_reopenable(
    tmp_path: Path, kind: str
) -> None:
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendMessage

    from tests.integration.test_task_albums import part, photo
    from tests.integration.test_task_article_plans import read
    from tests.test_capture import OWNER

    app = Scenario(tmp_path)
    app.feed(part(4, "A", "Начало"))
    app.now += timedelta(seconds=3)
    with patch.object(
        app.bot, "download", side_effect=photo if kind == "late" else OSError
    ):
        assert asyncio.run(process(app))
    (file,) = tmp_path.rglob("*.md")
    card = app.messages[-1]
    if kind == "late":
        app.feed(part(5, "A", "Поздний кадр"))
    offer = app.messages[-1]
    action = "Сравнить дополнение" if kind == "late" else "Повторить вложения"
    save = "Добавить к альбому" if kind == "late" else "Добавить вложения"
    app.click(offer, action)
    error = TelegramBadRequest(
        method=SendMessage(chat_id=OWNER, text="test"), message="rejected"
    )
    with patch.object(app.bot, "download", side_effect=photo) as telegram:
        with (
            patch.object(app, "exchange", side_effect=error),
            pytest.raises(TelegramBadRequest),
        ):
            asyncio.run(process(app))
        app.restart()
        assert not asyncio.run(process(app))
        app.click(offer, action)
        assert "Открыть сравнение" in visible(app.messages[-1])
        app.click(app.messages[-1], "Открыть сравнение")
        assert save in visible(app.messages[-1])
        app.click(card, "Открыть материал")
        app.click(app.messages[-1], "Открыть сравнение")
        app.click(app.messages[-1], save)
        assert read(file)["version"] == 2 and "Пропущено" not in file.read_text()
        assert telegram.call_count == 1
        app.click(offer, action)
        assert not asyncio.run(process(app))
