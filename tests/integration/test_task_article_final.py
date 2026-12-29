import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.integration.article_site import download, response
from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_article_images import HTTP, illustrated
from tests.integration.test_task_article_plans import MESSAGE, answer, linked_plan, read
from tests.integration.test_task_article_recovery import stop_after
from tests.test_capture import incoming

pytestmark = pytest.mark.usefixtures("database")


def test_bookmark_inherits_added_source_on_retry(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/note Источник", 1)
    (source,) = tmp_path.rglob("*.md")
    app.message(HTTP)
    download(app, lambda _: response(status=503))
    (bookmark,) = (tmp_path / "02 Материалы").rglob("*.md")
    bookmark.write_text(
        bookmark.read_text().replace(
            "---\n", f"---\nsource_id: {read(source)['id']}\n", 1
        )
    )
    app.click(app.messages[-1], "Попробовать снова")
    assert not download(app, illustrated)
    app.click(app.messages[-1], "Попробовать снова")
    source.write_text(source.read_text().replace("---\n", "---\nprivate: true\n", 1))
    assert not download(app, illustrated)
    app.click(app.messages[-1], "Только текст")
    assert len(download(app, illustrated)) == 1
    assert read(bookmark)["private"] is True


@pytest.mark.parametrize("published", [False, True])
def test_standalone_rechecks_origin_after_restart(
    tmp_path: Path, published: bool
) -> None:
    app = Scenario(tmp_path)
    app.message("/note Источник", 1)
    (source,) = tmp_path.rglob("*.md")
    app.feed(
        incoming(
            text=MESSAGE, date=app.sent, reply_to_message=incoming(message_id=1).message
        )
    )
    app.click(app.messages[-1], "Только задача со ссылкой")
    if published:
        with stop_after("Задача "):
            app.click(app.messages[-1], "Сохранить задачу со ссылкой")
    else:
        with (
            patch("os.link", side_effect=asyncio.CancelledError),
            pytest.raises(asyncio.CancelledError),
        ):
            app.click(app.messages[-1], "Сохранить задачу со ссылкой")
    source.write_text(source.read_text().replace("---\n", "---\nprivate: true\n", 1))
    app.restart()
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    if published:
        assert "не подтверждена" in app.messages[-1].text
        assert read(task)["private"] is False
    else:
        assert read(task)["private"] is True and "🔒" in app.messages[-1].text


def test_task_receipt_retried_with_series_choices(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.now = app.sent = app.now.replace(hour=8)
    plan = app.message(f"{HTTP}\nКаждый день в 9 читать")
    with (
        patch.object(app, "exchange", side_effect=[True, asyncio.CancelledError]),
        pytest.raises(asyncio.CancelledError),
    ):
        app.click(plan, "Сохранить задачу со ссылкой")
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    saved = task.stat().st_ino, task.read_bytes()
    app.restart()
    assert "Задача сохранена" in app.messages[-1].text
    assert (task.stat().st_ino, task.read_bytes()) == saved
    count = len(app.messages)
    app.restart()
    assert len(app.messages) == count
    app.click(app.messages[-1], "Накопить все")
    assert read(task)["missed_policy"] == "all"


def test_receipt_not_blocked_by_earlier_delivery_failure(tmp_path: Path) -> None:
    from datetime import timedelta

    app = Scenario(tmp_path)
    app.message(HTTP, 1)
    app.message(f"{HTTP}?second")
    with patch.object(app, "exchange", side_effect=OSError):
        download(app, lambda _: response("<article><h1>Первый</h1>Текст</article>"))
    assert (
        len(
            download(
                app,
                lambda _: response("<article><h1>Второй</h1>Другой текст</article>"),
            )
        )
        == 1
    )
    assert "Второй" in app.messages[-1].text
    app.now += timedelta(minutes=2)
    from tests.integration.article_site import process

    assert not asyncio.run(process(app))
    assert "Второй" in app.messages[-1].text
    assert (tmp_path / "02 Материалы/Статьи/Первый.md").exists()


def test_repeat_button_reports_only_current_decision(tmp_path: Path) -> None:
    from aiogram import Bot
    from aiogram.methods import AnswerCallbackQuery

    class Chat(Scenario):
        status: str | None = None

        async def exchange(self, bot: Bot, method: object, **kwargs: object) -> object:
            if isinstance(method, AnswerCallbackQuery):
                self.status = method.text
            return await super().exchange(bot, method, **kwargs)

    app = Chat(tmp_path)
    draft = app.message(f"{HTTP}\nМожет, прочитать завтра?")
    app.click(draft, "Сохранить статью и задачу")
    app.click(draft, "Сохранить задачу со ссылкой")
    assert app.status is None
    app.click(draft, "Сохранить статью и задачу")
    assert app.status == "Ссылка принята"
    download(app, illustrated)
    app.restart()
    interactions = len(app.messages)
    app.click(draft, "Сохранить статью и задачу")
    assert "Статья сохранена" in (app.status or "")
    assert len(list(tmp_path.rglob("*.md"))) == 2
    assert len(set(app.ids.values())) == 2
    assert len(app.messages) == interactions == 4
    assert app.edits == [app.ids[id(app.messages[1])]] * 2
    assert "🔗 Связанные материалы · 1" in visible(app.messages[-1])


def test_due_edit_ignores_url_numbers(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.click(linked_plan(app), "Изменить план")
    app.click(app.messages[-1], "Срок")
    app.sent = app.now
    url = f"{HTTP}/2026-12-28#20:00"
    answer(app, url, 3)
    assert "Пришлите новый срок" in app.messages[-1].text
    answer(app, f"Вот ссылка {url}", 4)
    assert "Уточните дату или время" in app.messages[-1].text
    answer(app, f"завтра в 16:00 {url}", 5)
    assert "07.10.2026 16:00" in app.messages[-1].text


@pytest.mark.parametrize("editing", [True, False])
def test_separate_task_sentences_require_choice(tmp_path: Path, editing: bool) -> None:
    app = Scenario(tmp_path)
    tasks = "Прочитать. Обсудить завтра"
    if editing:
        app.click(linked_plan(app), "Изменить план")
        app.click(app.messages[-1], "Поручение")
        answer(app, tasks, 3)
        assert "Пришлите одно поручение" in app.messages[-1].text
    else:
        assert "пришлите материал отдельно" in app.message(f"{HTTP}\n{tasks}").text
        app.click(app.messages[-1], "Сохранить заметку")
        assert tasks in str(app.read()["body"])


def test_login_prompt_outside_form_is_not_an_article(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message(HTTP)
    form = "<form><input type=password></form>"
    download(
        app,
        lambda _: response(
            f"<main><h1>Вход</h1><p>Введите логин и пароль</p>{form}</main>"
        ),
    )
    assert app.read()["type"] == "bookmark" and "вход" in app.messages[-1].text
    app.click(app.messages[-1], "Попробовать снова")
    download(
        app,
        lambda _: response(
            f"<main><h1>Вход</h1>{form}<article>Открытый текст</article></main>"
        ),
    )
    assert app.read()["type"] == "article" and "Открытый текст" in str(
        app.read()["body"]
    )


@pytest.mark.parametrize("encoding", ["windows-1251", "utf-8"])
def test_html_encoding_without_http_charset(tmp_path: Path, encoding: str) -> None:
    app = Scenario(tmp_path)
    app.message(HTTP)
    meta = '<meta charset="windows-1251">' if encoding == "windows-1251" else ""
    page = f"<html><head>{meta}<title>Оптика</title></head><body><article>Угол падения</article></body></html>".encode(
        encoding
    )
    download(app, lambda _: response(page).replace(b"; charset=utf-8", b""))
    assert app.read()["title"] == "Оптика" and "Угол падения" in str(app.read()["body"])


def test_only_versioned_summary_embed_in_article(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message(HTTP)
    download(app, lambda _: response(status=503))
    assert "![[" not in str(app.read()["body"])
    app.click(app.messages[-1], "Попробовать снова")
    download(app, lambda _: response("<article>Текст ![[Другой документ]]</article>"))
    article = app.read()
    body = str(article["body"])
    assert "![[" not in body and "summary_link" not in article


def test_alias_disambiguates_task_and_note_links(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    (tmp_path / "тема.md").write_text("Другая запись")
    app.click(
        app.message(f"{HTTP}\nМысль про текст\nПрочитать завтра"),
        "Статья и отдельная заметка",
    )
    app.click(app.messages[-1], "Сохранить статью, заметку и задачу")
    download(app, illustrated)
    for folder in ["01 Заметки", "04 Задачи"]:
        (target,) = (tmp_path / folder).glob("*.md")
        assert read(target)["source_link"] == "[[02 Материалы/Статьи/Тема|Тема]]"
    assert (tmp_path / "тема.md").read_text() == "Другая запись"


@pytest.mark.parametrize("stage", ["open", "close", "outage"])
def test_cancelled_worker_closes_late_connection(tmp_path: Path, stage: str) -> None:
    from threading import Event

    import psycopg

    from tests.integration.article_site import process
    from tests.integration.scenario import DB

    app = Scenario(tmp_path)

    async def interrupt(db: psycopg.Connection[tuple[object, ...]]) -> None:
        loop = asyncio.get_running_loop()
        ready = asyncio.Event()
        release = Event()
        close = db.close

        def delay(phase: str) -> None:
            if stage == phase:
                loop.call_soon_threadsafe(ready.set)
                assert release.wait(5)

        def connect(
            *args: object, **kwargs: object
        ) -> psycopg.Connection[tuple[object, ...]]:
            if stage == "outage":
                delay("outage")
                raise psycopg.OperationalError
            delay("open")
            return db

        def disconnect() -> None:
            delay("close")
            close()

        with (
            patch("psycopg.connect", new=connect),
            patch.object(db, "close", new=disconnect),
        ):
            worker = asyncio.create_task(process(app))
            await asyncio.wait_for(ready.wait(), timeout=5)
            worker.cancel()
            await asyncio.sleep(0)
            stopped_early = worker.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await worker
            assert not stopped_early and (stage == "outage" or db.closed)

    with psycopg.connect(DB, autocommit=True) as db:
        asyncio.run(interrupt(db))
