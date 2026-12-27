import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from shutil import copytree
from time import monotonic
from typing import Any
from unittest.mock import patch

import pytest

from tests.integration.article_site import download, process, response
from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_albums import part, photo
from tests.integration.test_task_article_images import PNG, picture
from tests.integration.test_task_article_plans import URL, read
from tests.integration.test_task_forwards import HIDDEN
from tests.integration.test_task_summaries import FACT, LIMIT, Analyst, analyze
from tests.test_capture import incoming

pytestmark = pytest.mark.usefixtures("database", "offline_ai")
READ = "Завтра в 11 прочитать статью"
VIDEO = "http://www.youtube.com/watch?v=Qr4mnop3456&list=secret"
CASES = {
    # Source, kind, number of local images, reading task, summary.
    "33": (URL, "article", 1, False, True),
    "34": (URL + "\n" + READ, "article", 1, True, True),
    "35": ("Купите билет\n\n" + FACT, "forward", 0, False, True),
    "36": (FACT, "forward", 2, False, True),
    "37": (VIDEO, "article", 0, False, True),
    "38": (URL, "bookmark", 0, False, False),
}


class Reader(Analyst):
    def exchange(
        self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        prompt, data = body["input"]
        assert prompt["role"] == "developer" and "JSON" in prompt["content"]
        assert data["role"] == "user" and body["store"] is False and "tools" not in body
        assert set(json.loads(data["content"])) == {"kind", "blocks"}
        return super().exchange(url, headers, body, timeout)


def illustrated(request: str) -> bytes:
    if "/image " in request:
        return picture(PNG)
    return response(
        f'<article><p>{FACT}</p><p>{LIMIT}</p><img src="/image"><p>/task Купить билет</p></article>'
    )


@pytest.mark.parametrize("number", CASES)
def test_material_capture(tmp_path: Path, number: str) -> None:
    text, kind, images, task, summary = CASES[number]
    server = tmp_path / "server"
    server.mkdir()
    reader = Reader()
    app = Scenario(server, provider=reader.provider)
    app.sent = app.now = datetime.fromisoformat("2026-10-05T18:00+03:00")
    start = monotonic()
    if number == "36":
        app.feed(part(5, "album", text, date=app.sent))
        app.feed(part(6, "album", "", date=app.sent))
        app.feed(part(5, "album", text, date=app.sent))
    elif number == "35":
        app.feed(incoming(text=text, forward_origin=HIDDEN, date=app.sent))
    else:
        app.message(text)
    assert monotonic() - start <= 1
    (accepted,) = app.messages
    assert "принята" in accepted.text and not list(server.rglob("*.md"))
    if kind == "forward":
        app.now += timedelta(seconds=4)
        with patch.object(app.bot, "download", side_effect=photo):
            assert asyncio.run(process(app))
    elif number == "37":
        assert (
            len(
                download(
                    app,
                    lambda _: response(
                        f'<meta property="og:title" content="Тест"><meta property="og:description" content="{FACT}">'
                    ),
                )
            )
            == 1
        )
    elif number == "38":
        download(app, lambda _: response(status=404))
    else:
        assert len(download(app, illustrated)) == 2
    saved = app.messages[-1]
    assert "сохранена" in saved.text.lower()
    assert ("Готовлю конспект" in saved.text) is summary
    assert ("Остановить анализ" in visible(saved)) is summary
    assert analyze(app) is summary
    card = app.messages[-1]
    assert app.edits == [app.ids[id(accepted)]] * (1 + summary)
    assert len(app.messages) == 2 + summary
    if summary:
        assert (
            "Конспект готов" in card.text and FACT in card.text and LIMIT in card.text
        )
        assert "Оригинал" in visible(card) and "Читать конспект" in visible(card)
        (payload,) = reader.inputs
        assert FACT in payload
        for marker in (
            "?id=",
            "secret",
            "HiddenMarker",
            "img-",
            "cosmos",
            ".png",
            "Qr4mnop3456",
            READ,
        ):
            assert marker not in payload
    else:
        assert not reader.inputs and "Сайт отказал в выдаче страницы" in card.text
    for root in server, copytree(server, tmp_path / "desktop"):
        assert len(list(root.rglob("*.md"))) == 1 + task + summary
        (source,) = (root / "02 Материалы").rglob("*.md")
        fields = read(source)
        assert fields["type"] == kind
        if kind != "forward":
            assert fields["url"] == text.splitlines()[0]
        if number == "35":
            assert "Купите билет" in source.read_text()
        if number == "37":
            assert "без просмотра ролика" in card.text
        files = list(root.rglob("*.png"))
        assert len(files) == images and all(p.name in source.read_text() for p in files)
        if summary:
            (file,) = (root / "05 Конспекты").glob("*.md")
            assert read(file)["source_id"] == fields["id"]
            assert read(file)["version"] == fields["version"] == 1
            assert FACT in file.read_text() and FACT in source.read_text()
        if task:
            (item,) = (root / "04 Задачи").glob("*.md")
            data = read(item)
            assert data["due"] == "2026-10-06T11:00" and data["body"] == READ
            assert data["source_id"] == fields["id"] and source.stem in str(
                data["source_link"]
            )
            assert data["reminders"] == ["due"] and "11:00" in card.text
        if kind == "bookmark":
            assert fields["reason"] and str(fields["reason"]) in card.text
    signals = app.tick("2026-10-06T11:00+03:00", workers=2)
    assert len(signals) == int(task) and not app.tick("2026-10-06T11:00+03:00")
    budget = app.message("/budget", 9).text
    assert ("$0,02" if summary else "$15,00") in budget
    assert ("$14,98" if summary else "$15,00") in budget
    app.verified(number, start, accepted, card, cents=2 * len(reader.inputs))


@pytest.mark.parametrize("shared", [False, True])
def test_restore_source_and_owned_media(tmp_path: Path, shared: bool) -> None:
    app = Scenario(tmp_path)
    app.message(URL)
    download(app, illustrated)
    card = app.messages[-1]
    (source,) = tmp_path.rglob("*.md")
    (image,) = tmp_path.rglob("*.png")
    original = source.read_bytes()
    if shared:
        (tmp_path / "Другая.md").write_text(f"![[{image.relative_to(tmp_path)}]]")
    app.click(card, "Отменить")
    assert not source.exists() and image.exists() is shared
    app.restart()
    app.message(URL)
    assert not source.exists()
    app.click(card, "Отменить")
    app.click(app.messages[-1], "Восстановить")
    assert source.read_bytes() == original and image.read_bytes() == PNG


@pytest.mark.parametrize(
    "stage", ["queued", "running", "published", "reading", "signal"]
)
def test_material_cancellation(tmp_path: Path, stage: str) -> None:
    from concurrent.futures import ThreadPoolExecutor

    model = Reader()
    app = Scenario(tmp_path, provider=model.provider)
    app.sent = app.now = datetime.fromisoformat("2026-10-05T18:00+03:00")
    app.message(CASES["34"][0])
    download(app, illustrated)
    saved = app.messages[-1]
    (source,) = (tmp_path / "02 Материалы").rglob("*.md")
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    (image,) = tmp_path.rglob("*.png")
    original = source.read_bytes()
    assert "прочитать статью" in visible(app.message("/tasks", 5)).lower()
    if stage == "published":
        assert analyze(app)
        card = app.messages[-1]
        assert "материал, задачу и конспект" in card.text
        (summary,) = (tmp_path / "05 Конспекты").glob("*.md")
        before = summary.read_bytes()
        app.restart()
        app.click(card, "Отменить всё")
        assert not source.exists() and not image.exists() and not summary.exists()
        assert read(task)["status"] == "cancelled"
        app.restart()
        app.click(card, "Отменить всё")
        app.click(app.messages[-1], "Восстановить")
        assert summary.read_bytes() == before and image.read_bytes() == PNG
    else:
        action = "Отменить чтение" if stage == "reading" else "Остановить анализ"
        model.release.clear()
        if stage == "queued":
            app.restart()
            app.click(saved, action)
        else:
            with ThreadPoolExecutor() as pool:
                worker = pool.submit(analyze, app)
                try:
                    assert model.pending.wait(5)
                    if stage == "signal":
                        (alarm,) = app.tick("2026-10-06T11:00+03:00")
                        assert "прочитать статью" in alarm.text.lower()
                    app.click(saved, action)
                    count = len(app.messages)
                finally:
                    model.release.set()
                assert worker.result()
            if stage != "reading":
                assert len(app.messages) == count
        app.restart()
        app.click(saved, action)
        assert image.read_bytes() == PNG
        assert read(task)["status"] == ("cancelled" if stage == "reading" else "active")
        assert bool(list((tmp_path / "05 Конспекты").glob("*.md"))) is (
            stage == "reading"
        )
    assert source.read_bytes() == original and not analyze(app)
    assert len(model.inputs) == int(stage != "queued")
    assert ("$15,00" if stage == "queued" else "$14,98") in app.message(
        "/budget", 6
    ).text
    assert len(app.tick("2026-10-06T11:00+03:00")) == int(
        stage in ("queued", "running")
    )
    assert not app.tick("2026-10-06T11:01+03:00")


@pytest.mark.parametrize(
    "change", ["link", "markdown", "article", "summary", "image", "due"]
)
def test_undo_rechecks_whole_source_set(tmp_path: Path, change: str) -> None:
    server = tmp_path / "server"
    server.mkdir()
    app = Scenario(server, provider=Reader().provider)
    app.message(CASES["34"][0])
    download(app, illustrated)
    assert analyze(app)
    card = app.messages[-1]
    desktop = copytree(server, tmp_path / "desktop")
    (article,) = (desktop / "02 Материалы").rglob("*.md")
    if change == "link":
        (desktop / "Другая.md").write_text(f"[[{article.stem}]]")
    elif change == "markdown":
        (desktop / "Другая.md").write_text(
            f'[статья](<{article.relative_to(desktop)}> "источник")'
        )
    elif change == "image":
        (image,) = desktop.rglob("*.png")
        image.write_bytes(b"edited")
    else:
        (file,) = (
            p
            for p in desktop.rglob("*.md")
            if read(p)["type"] == ("task" if change == "due" else change)
        )
        file.write_text(file.read_text().replace("11:00", "12:00") + "\nПравка")
    copytree(desktop, server, dirs_exist_ok=True)
    app.click(card, "Отменить всё")
    assert "Сверьте" in app.messages[-1].text
    assert all(
        (server / p.relative_to(desktop)).read_bytes() == p.read_bytes()
        for p in desktop.rglob("*")
        if p.is_file()
    )


@pytest.mark.parametrize("categories", [False, True])
def test_local_source_details(
    tmp_path: Path, categories: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    if categories:
        monkeypatch.setenv("MATERIAL_CATEGORIES", "Обработка,Астрономия")
    else:
        monkeypatch.delenv("MATERIAL_CATEGORIES", raising=False)
    model = Reader()
    app = Scenario(tmp_path, provider=model.provider)
    app.message(URL)
    download(app, illustrated)
    assert analyze(app)
    card = app.messages[-1]
    original = {p: p.read_bytes() for p in tmp_path.rglob("*.md")}
    app.click(card, "Подробнее")
    details = app.messages[-1]
    assert ("Возможная категория · Обработка" in details.text) is categories
    assert "Астрономия" not in details.text
    app.click(details, "К карточке")
    assert FACT in app.messages[-1].text and len(model.inputs) == 1
    assert app.edits == [101] * 4
    assert {p: p.read_bytes() for p in tmp_path.rglob("*.md")} == original


def test_cancel_before_source_saved(tmp_path: Path) -> None:
    from tests.integration.article_site import site

    model = Reader()
    app = Scenario(tmp_path, provider=model.provider)
    first = app.message(CASES["34"][0])
    app.message(CASES["34"][0])
    assert len(app.messages) == 1

    async def cancel() -> None:
        gate = asyncio.Event()
        async with asyncio.timeout(8), site(illustrated, gate=gate) as requests:
            worker = asyncio.create_task(process(app))
            while not requests:
                await asyncio.sleep(0.01)
            await asyncio.to_thread(app.click, first, "Отменить")
            gate.set()
            assert await worker
            assert len(requests) == 1

    asyncio.run(cancel())
    app.restart()
    app.message(CASES["34"][0])
    assert not asyncio.run(process(app)) and not analyze(app)
    assert not model.inputs and not list(tmp_path.rglob("*.md"))
    assert not app.tick("2026-10-06T11:00+03:00")
    assert "отмен" in app.messages[-1].text.lower()


def test_source_undo_preserves_new_edition(tmp_path: Path) -> None:
    from tests.integration.test_task_versions import CHECK, SAVE

    app = Scenario(tmp_path)
    app.message(URL)
    download(app, illustrated)
    saved = app.messages[-1]
    app.click(saved, CHECK)
    download(app, lambda _: response("<article>Вторая редакция</article>"))
    app.click(app.messages[-1], SAVE)
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert any(p.name == "v1.md" for p in before)
    app.click(saved, "Отменить")
    assert "Сверьте" in app.messages[-1].text
    assert all(p.read_bytes() == data for p, data in before.items())


def test_closed_source_blocks_old_material_buttons(tmp_path: Path) -> None:
    app = Scenario(tmp_path, provider=Reader().provider)
    app.message(CASES["34"][0])
    download(app, illustrated)
    assert analyze(app)
    card = app.messages[-1]
    (source,) = (tmp_path / "02 Материалы").rglob("*.md")
    (source.parent / ".private").touch()
    before = {p: p.read_bytes() for p in tmp_path.rglob("*.md")}
    for label in ("Подробнее", "Отменить чтение", "Отменить всё"):
        app.click(card, label)
        assert FACT not in app.messages[-1].text
        assert all(p.read_bytes() == raw for p, raw in before.items())


def test_cancel_after_analysis_before_preview_publication(tmp_path: Path) -> None:
    model = Reader()
    app = Scenario(tmp_path, provider=model.provider)
    app.click(app.message("/ai", 1), "Включить предпросмотр")
    app.message(CASES["34"][0])
    download(app, illustrated)
    assert analyze(app)
    preview = app.messages[-1]
    assert "Сохранить конспект" in visible(preview)
    assert not list((tmp_path / "05 Конспекты").glob("*.md"))
    app.click(preview, "Отменить всё")
    app.restart()
    app.click(preview, "Отменить всё")
    app.click(preview, "Сохранить конспект")
    assert not analyze(app) and len(model.inputs) == 1
    assert not list((tmp_path / "05 Конспекты").glob("*.md"))
    assert not list((tmp_path / "02 Материалы").rglob("*.md"))
    assert app.read()["status"] == "cancelled"
    assert not app.tick("2026-10-06T11:00+03:00")
    assert "Резерв $0,00 · Остаток $14,98" in app.message("/budget", 7).text


def test_markdown_shared_attachment(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message(URL)
    download(app, illustrated)
    (source,) = tmp_path.rglob("*.md")
    (image,) = tmp_path.rglob("*.png")
    image.with_name("Другая.md").write_text(f'![фото](./{image.name} "подпись")')
    app.click(app.messages[-1], "Отменить")
    assert not source.exists() and image.read_bytes() == PNG


@pytest.mark.parametrize("operation", ["restore", "reading", "all"])
def test_resume_material_change(tmp_path: Path, operation: str) -> None:
    from tests.disk import fail_directory_sync

    app = Scenario(tmp_path)
    app.message(CASES["34"][0])
    download(app, illustrated)
    card = app.messages[-1]
    (source,) = (tmp_path / "02 Материалы").rglob("*.md")
    (image,) = tmp_path.rglob("*.png")
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    original = source.read_bytes()
    if operation == "restore":
        app.click(card, "Отменить всё")
        with fail_directory_sync(image.parent, OSError("disk")):
            app.click(app.messages[-1], "Восстановить")
    else:
        with fail_directory_sync(task.parent, OSError("disk")):
            app.click(
                card, "Отменить чтение" if operation == "reading" else "Отменить всё"
            )
    app.restart()
    assert read(task)["status"] == "cancelled"
    assert not app.tick("2026-10-06T11:00+03:00")
    if operation == "all":
        assert not source.exists() and not image.exists()
    else:
        assert source.read_bytes() == original and image.read_bytes() == PNG


def test_suggest_related_passages_without_linking(tmp_path: Path) -> None:
    reader = Reader()
    app = Scenario(tmp_path, provider=reader.provider)
    app.message(URL)
    download(
        app,
        lambda _: response(
            f"<article><p>{FACT}</p><p>{LIMIT}</p><p>Пакетная обработка экономит время.</p><p>Для архивов подойдёт пакетная обработка.</p></article>"
        ),
    )
    assert analyze(app)
    before = {p: p.read_bytes() for p in tmp_path.rglob("*.md")}
    app.click(app.messages[-1], "Подробнее")
    details = app.messages[-1].text
    assert "Возможная связь" in details and "пакетная обработка" in details
    assert "экономит время" in details and "Для архивов" in details
    assert (
        len(reader.inputs) == 1
        and {p: p.read_bytes() for p in tmp_path.rglob("*.md")} == before
    )
