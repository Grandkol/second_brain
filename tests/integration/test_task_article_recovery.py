import asyncio
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import psycopg
import pytest

from tests.disk import fail_directory_sync
from tests.integration.article_site import download, process
from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_article_images import PNG, illustrated
from tests.integration.test_task_article_plans import linked_plan, read

pytestmark = pytest.mark.usefixtures("database")

URL = "http://example.test/article"
COMMENT = "Моя мысль про материал"
MESSAGE = f"{URL}\n{COMMENT}\nПрочитать завтра вечером"


def test_recover_unsent_draft_once(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    with (
        patch.object(app, "exchange", side_effect=asyncio.CancelledError),
        pytest.raises(asyncio.CancelledError),
    ):
        app.message(MESSAGE)
    app.restart()
    (draft,) = app.messages
    assert "Что сохранить?" in draft.text
    app.restart()
    assert app.messages == [draft] and not asyncio.run(process(app))
    assert not list(tmp_path.rglob("*.md"))
    app.click(draft, "Статья с комментарием")
    assert "06.10.2026 20:00" in app.messages[-1].text
    app.click(app.messages[-1], "Отмена")
    assert "отменён" in app.messages[-1].text


@pytest.mark.usefixtures("legacy_web_images")
def test_failed_task_sync_rechecks_plan_on_restart(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.click(app.message(MESSAGE), "Статья и отдельная заметка")
    app.click(app.messages[-1], "Сохранить статью, заметку и задачу")
    folder = tmp_path / "04 Задачи"
    folder.mkdir()
    with fail_directory_sync(folder, OSError("test disk failure")):
        assert len(download(app, illustrated)) == 2
    partial = app.messages[-1].text
    for part in (
        "Не удалось завершить сохранение",
        "Статья сохранена",
        "Заметка сохранена",
        "Задача не подтверждена",
    ):
        assert part in partial
    assert not asyncio.run(process(app)) and app.message(MESSAGE).text == partial
    (image,) = tmp_path.rglob("*.png")
    assert image.read_bytes() == PNG
    docs = {p: p.read_bytes() for p in tmp_path.rglob("*.md")}
    assert len(docs) == 3 and not app.tick("2026-10-06T17:00Z")
    app.restart()
    assert not download(app, illustrated)
    assert "Задача сохранена" in app.messages[-1].text
    assert docs == {p: p.read_bytes() for p in tmp_path.rglob("*.md")}
    assert [image] == list(tmp_path.rglob("*.png"))
    (signal,) = app.tick("2026-10-06T17:01Z", workers=2)
    assert (
        "Пропущенные напоминания" in signal.text and "Прочитать статью" in signal.text
    )
    app.restart()
    assert not asyncio.run(process(app)) and not app.tick("2026-10-06T17:02Z")


@contextmanager
def stop_after(prefix: str) -> Iterator[None]:
    link = os.link

    def stop(src: str, dst: str, *, dst_dir_fd: int) -> None:
        link(src, dst, dst_dir_fd=dst_dir_fd)
        if dst.startswith(prefix):
            raise asyncio.CancelledError

    with patch("os.link", stop), pytest.raises(asyncio.CancelledError):
        yield


@pytest.mark.parametrize(
    "target", ["1.png", "Тема.md", "Заметка "], ids=["image", "source", "note"]
)
@pytest.mark.usefixtures("legacy_web_images")
def test_removed_confirmed_file_is_not_recreated(tmp_path: Path, target: str) -> None:
    app = Scenario(tmp_path)
    app.click(app.message(MESSAGE), "Статья и отдельная заметка")
    app.click(app.messages[-1], "Сохранить статью, заметку и задачу")
    with stop_after("Задача "):
        download(app, illustrated)
    (missing,) = tmp_path.rglob(f"{target}*")
    missing.unlink()
    app.restart()
    assert not download(app, illustrated)
    assert not missing.exists() and "не подтвержден" in app.messages[-1].text
    assert not app.tick("2026-10-06T17:00Z")


@pytest.mark.usefixtures("legacy_web_images")
def test_close_plan_after_first_image(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.click(app.message(MESSAGE), "Статья и отдельная заметка")
    app.click(app.messages[-1], "Сохранить статью, заметку и задачу")
    with stop_after("1.png"):
        download(app, illustrated)
    folder = tmp_path / "01 Заметки"
    folder.mkdir()
    (folder / ".private").touch()
    app.restart()
    assert not download(app, illustrated)
    docs = list(tmp_path.rglob("*.md"))
    assert len(docs) == 3 and all(
        read(p)["private"] and "Тема" not in p.name for p in docs
    )
    (image,) = tmp_path.rglob("*.png")
    assert image.read_bytes() == PNG and (image.parent / ".private").exists()
    assert "🔒" in app.messages[-1].text


@pytest.mark.parametrize("conflict", ["case", "duplicate", "edit", "version", "hidden"])
def test_ambiguous_source_blocks_task(tmp_path: Path, conflict: str) -> None:
    app = Scenario(tmp_path)
    app.click(linked_plan(app, MESSAGE), "Сохранить статью и задачу")
    with stop_after("Тема.md"):
        download(app, illustrated)
    (article,) = tmp_path.rglob("*.md")
    if conflict == "case":
        article.with_name("ТЕМА.md").write_text("Другая запись")
    elif conflict == "duplicate":
        (tmp_path / "duplicate.md").write_bytes(article.read_bytes())
    elif conflict == "edit":
        article.write_text(article.read_text().replace(COMMENT, "Новая мысль"))
    elif conflict == "version":
        article.write_text(article.read_text().replace("version: 1", "version: 2"))
    else:
        article.with_name(".Тема.md.conflict").write_text("Вторая версия")
    existing = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    app.restart()
    assert not download(app, illustrated)
    assert "не подтвержден" in app.messages[-1].text
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == existing
    assert not app.tick("2026-10-06T17:00Z")


@pytest.mark.usefixtures("legacy_web_images")
def test_retry_after_interrupted_download_keeps_edits_and_completed_task(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from tests.integration.article_site import site

    app = Scenario(tmp_path)
    app.click(linked_plan(app, MESSAGE), "Сохранить статью и задачу")

    async def cancel() -> None:
        gate = asyncio.Event()
        async with asyncio.timeout(5), site(illustrated, gate=gate) as requests:
            task = asyncio.create_task(process(app))
            while not requests:
                await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert len(requests) == 1

    asyncio.run(cancel())
    app.restart()
    assert not download(app, illustrated)
    prompt = app.messages[-1]
    assert "прервана" in prompt.text
    (article,) = (tmp_path / "02 Материалы/Статьи").glob("*.md")
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    original = read(article)
    assert original["type"] == "bookmark" and COMMENT in article.read_text()
    app.click(app.open_task(app.message("/tasks", 3)), "Выполнено")
    assert read(task)["status"] == "completed"
    done = task.read_bytes()
    article.write_text(article.read_text().replace(COMMENT, "Исправленная мысль"))
    app.click(prompt, "Попробовать снова")
    assert not download(app, illustrated)
    changed = app.messages[-1]
    assert "изменилась" in changed.text
    app.click(changed, "Попробовать снова")
    app.click(changed, "Попробовать снова")
    assert len(download(app, illustrated)) == 2
    app.restart()
    app.click(changed, "Попробовать снова")
    assert not asyncio.run(process(app))
    assert read(article)["type"] == "article" and read(article)["id"] == original["id"]
    assert (
        "Исправленная мысль" in article.read_text()
        and read(task)["source_id"] == original["id"]
    )
    assert read(task)["source_link"] == f"[[02 Материалы/Статьи/{article.stem}]]"
    assert task.read_bytes() == done and not app.tick("2026-10-06T17:00Z")
    assert (
        len(list(tmp_path.rglob("*.png"))) == 1
        and len(list(tmp_path.glob("0*/**/*.md"))) == 2
    )
    assert all(
        value not in caplog.text
        for value in (URL, COMMENT, "Исправленная мысль", article.name)
    )


@pytest.mark.parametrize("stage", ["accepted", "image", "material", "task", "receipt"])
@pytest.mark.usefixtures("legacy_web_images")
def test_restart_completes_confirmed_plan_once(tmp_path: Path, stage: str) -> None:
    from datetime import datetime

    app = Scenario(tmp_path)
    draft = linked_plan(app, MESSAGE)
    if stage == "accepted":
        with (
            patch.object(app, "exchange", side_effect=[True, asyncio.CancelledError]),
            pytest.raises(asyncio.CancelledError),
        ):
            app.click(draft, "Сохранить статью и задачу")
    else:
        app.click(draft, "Сохранить статью и задачу")
        if stage == "receipt":
            with (
                patch.object(app, "exchange", side_effect=asyncio.CancelledError),
                pytest.raises(asyncio.CancelledError),
            ):
                download(app, illustrated)
        else:
            with stop_after(
                {"image": "1.png", "material": "Тема.md", "task": "Задача "}[stage]
            ):
                download(app, illustrated)
    saved = {
        p: (p.stat().st_ino, p.read_bytes()) for p in tmp_path.rglob("*") if p.is_file()
    }
    app.restart()
    if stage == "accepted":
        assert app.messages[-1].text == "Ссылка принята"
    app.click(draft, "Сохранить статью и задачу")
    assert len(download(app, illustrated)) == (2 if stage == "accepted" else 0)
    assert app.message(MESSAGE).text == app.messages[-2].text
    assert "Задача сохранена" in app.messages[-1].text
    assert all((p.stat().st_ino, p.read_bytes()) == data for p, data in saved.items())
    (source,) = (tmp_path / "02 Материалы/Статьи").glob("*.md")
    (target,) = (tmp_path / "04 Задачи").glob("*.md")
    assert (
        read(source)["version"] == 1 and read(target)["source_id"] == read(source)["id"]
    )
    assert read(target)["due"] == "2026-10-06T20:00"
    assert datetime.fromisoformat(str(read(target)["created"])) == app.sent
    assert (
        len(list(tmp_path.rglob("*.png"))) == 1
        and len(list(tmp_path.glob("0*/**/*.md"))) == 2
    )
    app.restart()
    assert not asyncio.run(process(app))
    (notice,) = app.tick("2026-10-06T17:00Z", workers=2)
    assert "Прочитать статью" in notice.text and not app.tick("2026-10-06T17:01Z")


def test_database_outage_does_not_accept_link(
    database: psycopg.Connection[tuple[object, ...]],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from tests.integration.test_recovery import Telegram
    from tests.test_capture import incoming

    telegram = Telegram(tmp_path, 503001)

    def outage() -> None:
        database.execute("ALTER DATABASE recovery ALLOW_CONNECTIONS false")

    telegram.on_receive = outage
    try:
        with (
            patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError),
            pytest.raises(SystemExit),
        ):
            telegram.run(incoming(text=URL))
    finally:
        database.execute("ALTER DATABASE recovery ALLOW_CONNECTIONS true")
    assert telegram.offsets == [None]
    (reply,) = telegram.replies
    assert "баз" in reply and "Ссылка принята" not in reply
    assert not list(tmp_path.iterdir())
    assert URL not in caplog.text and "secret-marker" not in caplog.text


def test_task_folder_symlink_stops_plan_and_signals(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    outside = tmp_path / "outside"
    vault.mkdir()
    outside.mkdir()
    app = Scenario(vault)
    app.click(linked_plan(app, MESSAGE), "Сохранить статью и задачу")
    (vault / "04 Задачи").symlink_to(outside)
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        assert asyncio.run(process(app))
    assert "Задача не подтверждена" in app.messages[-1].text
    assert not list(outside.iterdir())
    assert not app.tick("2026-10-06T17:00Z")


@pytest.mark.parametrize("when", ["queue", "page", "restart", "allow"])
@pytest.mark.usefixtures("legacy_web_images")
def test_private_plan_uses_one_current_grant(tmp_path: Path, when: str) -> None:
    app = Scenario(tmp_path)
    app.message("/save_private", 1)
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        app.click(app.message(MESSAGE), "Статья и отдельная заметка")
        app.click(app.messages[-1], "Изменить план")
        app.click(app.messages[-1], "Текст и изображения")
        preview = app.messages[-1]
        assert "Текст и изображения" in preview.text and "🔒" in preview.text
        assert not asyncio.run(process(app)) and not list(tmp_path.rglob("*.md"))
        app.click(preview, "Сохранить статью, заметку и задачу")

    def close() -> None:
        folder = tmp_path / "04 Задачи"
        folder.mkdir()
        (folder / ".private").touch()

    if when == "queue":
        close()
    elif when == "restart":
        app.restart()

    def reply(request: str) -> bytes:
        if when == "page":
            close()
        return illustrated(request)

    if when in ("queue", "restart"):
        with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
            assert asyncio.run(process(app))
    else:
        assert len(download(app, reply)) == (2 if when == "allow" else 1)
    files = list(tmp_path.rglob("*.md"))
    assert len(files) == 3 and all(
        read(p)["private"] and "Тема" not in p.name for p in files
    )
    if when == "allow":
        (image,) = tmp_path.rglob("*.png")
        assert image.read_bytes() == PNG and (image.parent / ".private").exists()
    else:
        assert not list(tmp_path.rglob("*.png"))
    app.click(preview, "Сохранить статью, заметку и задачу")
    assert not asyncio.run(process(app))


@pytest.mark.parametrize(
    ("button", "status"),
    [("Выполнено", "completed"), ("Отменить задачу", "cancelled")],
    ids=["done", "cancel"],
)
@pytest.mark.usefixtures("legacy_web_images")
def test_offline_changes_after_recovery_preserve_images(
    tmp_path: Path, button: str, status: str
) -> None:
    from shutil import copytree

    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault)
    app.click(linked_plan(app, MESSAGE), "Сохранить статью и задачу")
    with stop_after("Тема.md"):
        download(app, illustrated)
    app.restart()
    assert not download(app, illustrated)
    desktop = copytree(vault, tmp_path / "desktop")
    (article,) = (desktop / "02 Материалы/Статьи").glob("*.md")
    (task,) = (desktop / "04 Задачи").glob("*.md")
    (image,) = desktop.rglob("*.png")
    article.write_text(article.read_text().replace(COMMENT, "Офлайн-правка"))
    task.write_text(task.read_text().replace("T20:00", "T21:00"))
    copytree(desktop, vault, dirs_exist_ok=True)
    assert not app.tick("2026-10-06T06:58Z") and not app.tick("2026-10-06T06:59Z")
    (digest,) = app.tick("2026-10-06T07:00Z")
    assert "21:00" in digest.text and "20:00" not in digest.text
    assert "21:00" in app.open_task(app.message("/today", 3)).text
    assert not app.tick("2026-10-06T17:00Z")
    (signal,) = app.tick("2026-10-06T18:00Z", workers=2)
    app.close_from_alarm(signal, button)
    assert read(vault / task.relative_to(desktop))["status"] == status
    assert (vault / article.relative_to(desktop)).read_bytes() == article.read_bytes()
    assert (
        (vault / image.relative_to(desktop)).read_bytes() == image.read_bytes() == PNG
    )
    assert not app.tick("2026-10-06T18:01Z")


def test_recovery_allows_other_reminders_and_reports_missed_deadline(
    tmp_path: Path,
) -> None:
    from threading import Event

    app = Scenario(tmp_path)
    app.message("/task 2026-10-06 в 01:30 звонок", 1)
    app.message(f"{URL}\nПрочитать завтра в 01:30")
    with stop_after("Тема.md"):
        download(app, illustrated)
    app.restart()
    paused, release = Event(), Event()
    link = os.link

    def wait_on_disk(src: str, dst: str, *, dst_dir_fd: int) -> None:
        if dst.startswith("Задача "):
            paused.set()
            assert release.wait(10)
        link(src, dst, dst_dir_fd=dst_dir_fd)

    async def restore() -> None:
        with (
            patch("os.link", wait_on_disk),
            patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError),
        ):
            job = asyncio.create_task(process(app))
            try:
                assert await asyncio.to_thread(paused.wait, 5)
                listing = await asyncio.to_thread(app.message, "/tasks", 3)
                assert "звонок" in visible(listing)
                (signal,) = await asyncio.to_thread(app.tick, "2026-10-05T22:30Z")
                assert "звонок" in signal.text and not job.done()
            finally:
                release.set()
            assert await job

    asyncio.run(restore())
    (missed,) = app.tick("2026-10-05T22:31Z", workers=2)
    assert (
        "Пропущенные напоминания" in missed.text
        and "Прочитать статью" in missed.text
        and "звонок" not in missed.text
    )
    assert not app.tick("2026-10-05T22:32Z")
