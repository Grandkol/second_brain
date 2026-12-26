from pathlib import Path

import pytest

from tests.integration.article_site import download, response
from tests.integration.scenario import Scenario
from tests.integration.test_task_article_images import HTTP, illustrated
from tests.integration.test_task_article_plans import (
    COMMENT,
    PAGE,
    linked_plan,
    read,
)
from tests.test_capture import incoming

pytestmark = pytest.mark.usefixtures("database")


def archive(vault: Path, document: Path) -> Path:
    version = vault / ".stversions" / document.relative_to(vault)
    version = version.with_stem(f"{version.stem}~20261005-120000")
    version.parent.mkdir(parents=True, exist_ok=True)
    version.write_bytes(document.read_bytes())
    return version


def test_private_text_with_unrelated_syncthing_version(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/note Первая версия", 1)
    (note,) = (tmp_path / "Inbox").glob("*.md")
    version = archive(tmp_path, note)
    note.write_text(note.read_text().replace("Первая", "Вторая"))

    app.message("/save_private", 2)
    app.message(HTTP, 3)
    assert not download(app, illustrated)
    (bookmark,) = (tmp_path / "02 Материалы/Статьи").glob("*.md")
    original = read(bookmark)
    assert original["type"] == "bookmark" and original["private"] is True

    app.click(app.messages[-1], "Только текст")
    (request,) = download(app, illustrated)
    assert "/article " in request and not list(tmp_path.rglob("*.png"))
    article = read(bookmark)
    assert article["private"] is True and article["id"] == original["id"]
    assert article["type"] == "article" and "Описание" in str(article["body"])
    assert "Первая версия" in version.read_text()


def test_retry_linked_bookmark_with_its_own_archived_version(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.click(linked_plan(app), "Сохранить статью и задачу")
    download(app, lambda _: response(status=503))
    (bookmark,) = (tmp_path / "02 Материалы/Статьи").glob("*.md")
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    version = archive(tmp_path, bookmark)
    before = version.read_bytes()
    task_before = task.read_bytes()
    assert read(bookmark)["type"] == "bookmark"
    app.restart()
    app.click(app.messages[-1], "Попробовать снова")
    assert len(download(app, lambda _: PAGE)) == 1
    article = read(bookmark)
    assert article["type"] == "article" and COMMENT in str(article["body"])
    assert read(task)["source_id"] == article["id"]
    assert task.read_bytes() == task_before and version.read_bytes() == before
    assert list(task.parent.glob("*.md")) == [task]


def test_archive_does_not_disambiguate_live_link(tmp_path: Path) -> None:
    history = tmp_path / ".stversions" / "old"
    history.mkdir(parents=True)
    (history / "тема.md").write_text("Архив")
    app = Scenario(tmp_path)
    app.click(app.message(f"{HTTP}\nПрочитать завтра"), "Сохранить статью и задачу")
    download(app, illustrated)
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    assert read(task)["source_link"] == "[[02 Материалы/Статьи/Тема]]"


@pytest.mark.parametrize("folder", ["Inbox", "Notes/.stversions"])
def test_active_duplicate_still_blocks_retry(tmp_path: Path, folder: str) -> None:
    app = Scenario(tmp_path)
    app.message(HTTP)
    download(app, lambda _: response(status=503))
    (bookmark,) = (tmp_path / "02 Материалы/Статьи").glob("*.md")
    duplicate = tmp_path / folder / "copy.md"
    duplicate.parent.mkdir(parents=True, exist_ok=True)
    duplicate.write_bytes(bookmark.read_bytes())
    app.click(app.messages[-1], "Попробовать снова")
    assert not download(app, illustrated)
    assert read(bookmark)["type"] == "bookmark"
    assert duplicate.read_bytes() == bookmark.read_bytes()


def test_archive_cannot_satisfy_missing_reply_source(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/note Источник", 1)
    (note,) = (tmp_path / "Inbox").glob("*.md")
    archive(tmp_path, note)
    note.unlink()
    app.feed(
        incoming(
            text=HTTP, message_id=2, reply_to_message=incoming(message_id=1).message
        )
    )
    assert not download(app, illustrated)
    app.click(app.messages[-1], "Только текст")
    assert not download(app, illustrated)
    (bookmark,) = (tmp_path / "02 Материалы/Статьи").glob("*.md")
    assert read(bookmark)["private"] is True


def test_symlink_is_not_a_syncthing_archive(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message(HTTP)
    download(app, lambda _: response(status=503))
    (tmp_path / ".stversions").symlink_to(tmp_path / "02 Материалы")
    app.click(app.messages[-1], "Попробовать снова")
    assert not download(app, illustrated)
