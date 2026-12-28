"""Current source capture contract with AI enabled for unrelated tasks."""

import asyncio
from datetime import datetime
from pathlib import Path
from uuid import UUID

import psycopg
import pytest

from tests.integration.article_site import download, process, response
from tests.integration.scenario import DB, Scenario, visible
from tests.integration.test_task_article_plans import URL, read
from tests.integration.test_task_forwards import CHANNEL, HIDDEN
from tests.integration.test_task_sources import REPO
from tests.integration.test_task_summaries import Analyst, analyze
from tests.test_capture import incoming

pytestmark = pytest.mark.usefixtures("database", "offline_ai")

PAGE = response('<article>Описание лампы<img src="/file"></article>')


def assert_local(app: Scenario, model: Analyst) -> None:
    app.restart()
    assert not analyze(app) and not model.inputs
    with psycopg.connect(DB) as db:
        for table in ("source_summaries", "ai_attempts", "ai_jobs"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
    for file in app.vault.rglob("*.md"):
        assert "05 Конспекты" not in file.read_text()
    assert not list(app.vault.rglob("*.png"))
    assert not any("конспект" in visible(m).lower() for m in app.messages)


def test_source_and_alarm_without_analysis(tmp_path: Path) -> None:
    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    app.sent = app.now = datetime.fromisoformat("2026-10-05T18:00+03:00")
    app.message(f"{URL}\nЗавтра в 11 это почитать")
    assert len(download(app, lambda _: PAGE)) == 1
    (article,) = (tmp_path / "02 Материалы").rglob("*.md")
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    assert read(task)["source_id"] == read(article)["id"]
    assert read(article)["url"] == URL and "Описание лампы" in article.read_text()
    assert "пропущена" not in article.read_text()
    app.restart()
    (alarm,) = app.tick("2026-10-06T11:00+03:00")
    app.click(alarm, "Открыть задачу")
    assert URL in app.messages[-1].text
    assert URL in app.open_task(app.message("/tasks", 6)).text
    (article.parent / ".private").touch()
    assert URL not in app.open_task(app.message("/tasks", 7)).text
    assert_local(app, model)


def test_repository_weekend_and_update(tmp_path: Path) -> None:
    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    app.now = app.sent = datetime.fromisoformat("2026-10-05T18:00+03:00")
    app.message(f"{REPO} на выходных это разобрать")

    def page(text: str) -> bytes:
        return response(
            f'<div id="readme"><article class="markdown-body">{text}<img src="/pic"></article></div>'
        )

    assert len(download(app, lambda _: page("Plant guide"))) == 1
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    assert read(task)["due"] == "2026-10-10"
    (article,) = (tmp_path / "02 Материалы").rglob("*.md")
    assert "Plant guide" in article.read_text()
    app.click(app.messages[-1], "Проверить обновление")
    assert len(download(app, lambda _: page("Second guide"))) == 1
    app.click(app.messages[-1], "Подтвердить обновление")
    assert "Second guide" in article.read_text()
    assert REPO in app.open_task(app.message("/tasks", 6)).text
    assert_local(app, model)


def test_multiple_forwarded_posts_stay_local(tmp_path: Path) -> None:
    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    for i, origin in enumerate([CHANNEL, HIDDEN, HIDDEN], 10):
        app.feed(
            incoming(text=f"Завтра позвонить {i}", message_id=i, forward_origin=origin)
        )
        assert asyncio.run(process(app))
    files = [read(f) for f in tmp_path.rglob("*.md")]
    assert len({UUID(str(f["id"])) for f in files}) == 3
    assert all(f["type"] == "forward" for f in files)
    assert any(f.get("url") == "https://t.me/cosmos/345" for f in files)
    app.click(app.message("/ai", 16), "Очередь")
    assert_local(app, model)


def test_comment_survives_source_refresh(tmp_path: Path) -> None:
    from tests.integration.test_task_article_plans import COMMENT, linked_plan

    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    app.click(linked_plan(app), "Сохранить статью и задачу")
    assert len(download(app, lambda _: PAGE)) == 1
    (article,) = (tmp_path / "02 Материалы").rglob("*.md")
    assert COMMENT in article.read_text()
    for title in ("Обновление", "Новая редакция"):
        app.click(app.messages[-1], "Проверить обновление", query=title)

        def updated(_: str, text: str = title) -> bytes:
            return response(f"<article>{text}</article>")

        assert len(download(app, updated)) == 1
        app.click(app.messages[-1], "Подтвердить обновление")
        assert article.read_text().count(COMMENT) == 1
        assert title in article.read_text()
        assert "Статья обновлена" in app.messages[-1].text
        assert "Метаданные" not in app.messages[-1].text
    assert_local(app, model)


@pytest.mark.parametrize("day,due", [(9, 10), (10, 10), (11, 11)])
def test_weekend_without_time(tmp_path: Path, day: int, due: int) -> None:
    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    app.now = app.sent = datetime.fromisoformat(f"2026-10-{day:02d}T23:30+03:00")
    app.message(f"На выходных это разобрать {URL}")
    assert len(download(app, lambda _: response(status=503))) == 1
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    assert read(task)["due"] == f"2026-10-{due}"
    assert URL in app.open_task(app.message("/tasks", 6)).text
    assert_local(app, model)


def test_upgrade_retires_pending_summaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from second_brain import material_policy
    from tests.integration.test_task_summaries import article

    model = Analyst()
    with monkeypatch.context() as legacy:
        legacy.setattr(material_policy, "SOURCE_SUMMARIES", True)
        app = Scenario(tmp_path, provider=model.provider)
        article(app)
        before = {p: p.read_bytes() for p in tmp_path.rglob("*.md")}
        assert before
        with psycopg.connect(DB) as db:
            assert db.execute("SELECT state FROM source_summaries").fetchone() == (
                "waiting",
            )
    app.restart()
    assert not analyze(app) and not model.inputs
    with psycopg.connect(DB) as db:
        assert db.execute("SELECT state FROM source_summaries").fetchone() == (
            "cancelled",
        )
        assert not db.execute("SELECT FROM ai_attempts").fetchall()
    assert {p: p.read_bytes() for p in tmp_path.rglob("*.md")} == before


def test_read_tomorrow_without_time(tmp_path: Path) -> None:
    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    app.now = app.sent = datetime.fromisoformat("2026-10-05T18:00+03:00")
    app.message(f"{URL} завтра это почитать")
    assert len(download(app, lambda _: PAGE)) == 1
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    assert read(task)["due"] == "2026-10-06"
    assert URL in app.open_task(app.message("/tasks", 6)).text
    assert_local(app, model)


def test_reading_comment_and_resent_link(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message(URL, 2)
    download(app, lambda _: PAGE)
    (article,) = tmp_path.rglob("*.md")
    app.sent = app.now = datetime.fromisoformat("2026-10-06T18:00:00+03:00")
    app.message("Прочитать завтра", 10)
    (task,) = (tmp_path / "Inbox").glob("*.md")
    app.message(URL, 11)
    assert asyncio.run(process(app))
    app.click(app.messages[-1], "Проверить обновление")
    download(app, lambda _: response("<article>Изменённая статья</article>"))
    app.click(app.messages[-1], "Подтвердить обновление")
    app.restart()
    card = app.open_task(app.message("/tasks", 15))
    assert URL in card.text and "Читать статью" not in visible(card)
    assert read(task)["source_id"] == read(article)["id"]
    assert read(task)["due"] == "2026-10-07"
    assert read(task)["body"] == "Прочитать завтра"
    assert read(article)["version"] == 2
    assert len(list((tmp_path / "Inbox").glob("*.md"))) == 1
    assert not list((tmp_path / "04 Задачи").glob("*.md"))


@pytest.mark.parametrize("kind", ["page", "bookmark", "forward", "hidden"])
def test_forward_comment_reminder(tmp_path: Path, kind: str) -> None:
    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    app.sent = app.now = datetime.fromisoformat("2026-10-05T18:00+03:00")
    app.message("Прочитать завтра в 11", 20)
    expected = URL
    if kind in {"forward", "hidden"}:
        app.feed(
            incoming(
                text=URL,
                message_id=21,
                date=app.sent,
                forward_origin=CHANNEL if kind == "forward" else HIDDEN,
            )
        )
        assert asyncio.run(process(app))
        if kind == "forward":
            expected = "https://t.me/cosmos/345"
    else:
        app.message(URL, 21)
        download(app, lambda _: response(status=503) if kind == "bookmark" else PAGE)
    app.tick("2026-10-05T18:00:02+03:00")
    (task,) = (tmp_path / "Inbox").glob("*.md")
    (source,) = (tmp_path / "02 Материалы").rglob("*.md")
    assert read(task)["source_id"] == read(source)["id"]
    assert source.stem in str(read(task)["source_link"])
    raw = task.read_bytes()
    app.restart()
    (alarm,) = app.tick("2026-10-06T11:00+03:00")
    app.click(alarm, "Открыть задачу")
    assert expected in app.messages[-1].text
    assert task.read_bytes() == raw
    assert_local(app, model)


@pytest.mark.parametrize(
    "reason", ["later", "gap", "command", "other", "edited", "private", "several"]
)
def test_unrelated_task_stays_unlinked(tmp_path: Path, reason: str) -> None:
    from datetime import timedelta

    app = Scenario(tmp_path)
    app.sent = app.now = datetime.fromisoformat("2026-10-05T18:00+03:00")
    app.message(
        {"command": "/task Прочитать завтра", "other": "Прочитать завтра книгу"}.get(
            reason, "Прочитать завтра"
        ),
        10,
    )
    (task,) = (tmp_path / "Inbox").glob("*.md")
    if reason == "edited":
        task.write_text(task.read_text() + "\nМоя правка")
    before = task.read_bytes()
    if reason == "later":
        app.sent += timedelta(seconds=1)
    app.message(URL, 12 if reason == "gap" else 11)
    if reason == "several":
        app.message("http://example.test/other", 12)
    download(app, lambda _: PAGE)
    if reason == "private":
        (article,) = (tmp_path / "02 Материалы").rglob("*.md")
        (article.parent / ".private").touch()
    app.restart()
    app.tick("2026-10-05T18:00:05+03:00")
    assert task.read_bytes() == before
    assert "source_id" not in read(task)
