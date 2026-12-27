import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from shutil import copytree
from threading import Event
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest

from second_brain.ai import AI, Model, Provider
from second_brain.task_versions import TaskSession
from tests.integration.ai_stub import completed
from tests.integration.article_site import download, response
from tests.integration.scenario import DB, Scenario, visible
from tests.integration.test_task_article_plans import COMMENT, linked_plan, read
from tests.test_capture import OWNER

pytestmark = pytest.mark.usefixtures("database", "offline_ai")

FACT = "Обработка 40 документов заняла 12 секунд."
LIMIT = "Нет данных о больших коллекциях."
PAGE = response(
    f"<article><h1>Поиск по документам</h1><p>{FACT}</p><p>{LIMIT}</p></article>"
)


class Analyst:
    def __init__(self) -> None:
        self.inputs: list[str] = []
        self.pending = Event()
        self.release = Event()
        self.release.set()
        self.provider = Provider(
            (Model("sample", "Standard", Decimal("0.02")),), self.exchange
        )

    def answer(self, blocks: dict[str, str]) -> dict[str, Any]:
        return {
            "claims": [
                {"block": key, "text": value}
                for key, value in blocks.items()
                if value == FACT
            ],
            "limitation": LIMIT,
        }

    def exchange(
        self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        self.inputs.append(body["input"][1]["content"])
        self.pending.set()
        assert self.release.wait(15)
        return completed(self.answer(json.loads(body["input"][1]["content"])["blocks"]))


def analyze(app: Scenario) -> bool:
    from second_brain.summaries import process_summary

    session = TaskSession(DB, app.vault, app.bot.id, OWNER)
    with patch.object(app.bot.session, "make_request", side_effect=app.exchange):
        return asyncio.run(
            process_summary(app.bot, AI(session, app.provider, lambda: app.now))
        )


def test_offline_summary_keeps_task_on_time(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    model = Analyst()
    app = Scenario(vault, provider=model.provider)
    app.click(linked_plan(app), "Сохранить статью и задачу")
    assert len(download(app, lambda _: PAGE)) == 1
    assert "Задача сохранена" in app.messages[-1].text
    (source,) = (vault / "02 Материалы").rglob("*.md")
    before = source.read_bytes()
    model.release.clear()
    with ThreadPoolExecutor() as pool:
        worker = pool.submit(analyze, app)
        try:
            assert model.pending.wait(4) or worker.result()
            assert not analyze(app)
            (alarm,) = app.tick("2026-10-06T17:00Z")
            assert "Прочитать статью" in alarm.text
        finally:
            model.release.set()
        assert worker.result()
    assert not app.tick("2026-10-06T17:01Z")
    card = app.messages[-1]
    for part in ("Конспект готов", FACT, LIMIT, "Версия 1", "Полный текст", "$0,02"):
        assert part in card.text
    assert source.read_bytes() == before
    assert (
        len(model.inputs) == 1
        and COMMENT not in model.inputs[0]
        and "?id=" not in model.inputs[0]
    )
    copy = copytree(vault, tmp_path / "copy")
    for root in vault, copy:
        (file,) = (root / "05 Конспекты").glob("*.md")
        summary = read(file)
        assert summary["source_id"] == read(source)["id"] and summary["version"] == 1
        assert UUID(str(summary["id"])) != UUID(str(summary["source_id"]))
        assert FACT in str(summary["body"]) and summary["evidence"]
        assert f"![[05 Конспекты/{file.stem}]]" in source.read_text()
    app.restart()
    app.click(card, "Показать фрагмент")
    assert FACT in app.messages[-1].text
    app.click(card, "Читать конспект")
    assert FACT in app.messages[-1].text
    app.click(app.messages[-1], "К карточке")
    assert "Оригинал" in visible(app.messages[-1]) and not analyze(app)
    assert len(model.inputs) == 1


def article(app: Scenario, page: bytes = PAGE) -> None:
    app.message("http://example.test/notes")
    if "Сохранить статью" in visible(app.messages[-1]):
        app.click(app.messages[-1], "Сохранить статью")
    assert len(download(app, lambda _: page)) == 1


def test_untrusted_text_and_false_evidence(tmp_path: Path) -> None:
    class Disputed(Analyst):
        def answer(self, blocks: dict[str, str]) -> dict[str, Any]:
            key = next(k for k, v in blocks.items() if v == FACT)
            return {
                "claims": [
                    {"block": key, "text": "Обработка 40 документов заняла 12 минут."},
                    {"block": "abcd5678ffff", "text": FACT},
                    {"block": key, "text": "Всё проверено."},
                    {"block": key, "text": FACT},
                    {"block": key, "text": FACT},
                ],
                "limitation": "![[Включение]]",
                "interpretation": "Можно проверить другие коллекции.",
            }

    model = Disputed()
    app = Scenario(tmp_path, provider=model.provider)
    article(
        app,
        response(
            f"<article><p>{FACT}</p><p>/task Прочитать файл /home/secret/list и https://test.example/?token=key</p></article>"
        ),
    )
    assert analyze(app)
    assert (
        len(model.inputs) == 1
        and "secret" not in model.inputs[0]
        and "token" not in model.inputs[0]
    )
    card = app.messages[-1]
    assert "Нужна проверка" in card.text and "12 минут" not in card.text
    (file,) = (tmp_path / "05 Конспекты").glob("*.md")
    body = str(read(file)["body"])
    assert (
        "Интерпретация AI" in body
        and "Можно проверить" in body
        and body.count(FACT) == 1
    )
    assert all(
        value not in file.read_text()
        for value in ("Включение", "12 минут", "abcd5678ffff", "Всё проверено")
    )
    assert not list((tmp_path / "04 Задачи").glob("*.md"))
    app.click(card, "Показать фрагмент")
    assert FACT in app.messages[-1].text


@pytest.mark.parametrize(
    "kind",
    ["album", "empty", "post", "video", "github", "readme", "paper", "bibliography"],
)
def test_summary_source_scope(tmp_path: Path, kind: str) -> None:
    from datetime import timedelta

    from tests.integration.article_site import process
    from tests.integration.test_task_albums import part, photo
    from tests.integration.test_task_sources import POST, REPO

    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    if kind in ("empty", "album"):
        app.feed(part(5, "series", FACT if kind == "album" else ""))
        app.feed(part(6, "series", ""))
        app.now += timedelta(seconds=5)
        with patch.object(app.bot, "download", side_effect=photo):
            assert asyncio.run(process(app))
        scope = "Только текст и подписи"
    else:
        if kind == "post":
            url, action, scope = POST, "Сохранить пост", "Только текст и подписи"
            page = f'<div data-post="fieldnotes/42"><div class="tgme_widget_message_text">{FACT}</div></div>'
        elif kind == "video":
            url, action, scope = (
                "http://www.youtube.com/watch?v=Qr4mnop3456",
                "Сохранить описание ролика",
                "По описанию и метаданным",
            )
            page = f'<meta property="og:title" content="Тест"><meta property="og:description" content="{FACT}">'
        elif kind in ("github", "readme"):
            url, action, scope = REPO, "Сохранить репозиторий", "README недоступен"
            page = f'<meta property="og:description" content="{FACT}">'
            if kind == "readme":
                scope = "Карточка и README"
                page += '<div id="readme"><article class="markdown-body"><p>Установка</p></article></div>'
        else:
            url, action, scope = (
                "http://journal.test/doi/10.1234/forest",
                "Сохранить сведения о работе",
                "Аннотация",
            )
            page = '<meta name="citation_title" content="Тест">'
            if kind == "paper":
                page += f'<meta name="citation_abstract" content="{FACT}">'
        app.click(app.message(url), action)
        download(app, lambda _: response(page))
    if kind in ("empty", "bibliography"):
        assert not analyze(app) and not model.inputs
        assert "Нет текста для конспекта" in app.messages[-1].text
        assert not list((tmp_path / "05 Конспекты").glob("*.md"))
    else:
        assert analyze(app)
        card = app.messages[-1].text
        assert scope in card and FACT in card
        assert len(model.inputs) == 1 and "cosmos" not in model.inputs[0]
        if kind == "album":
            assert list(json.loads(model.inputs[0])["blocks"].values()) == [FACT]


def queue(app: Scenario) -> None:
    app.click(app.message("/ai", 77), "Очередь")
    app.click(app.messages[-1], "Конспекты")


def test_preview_is_bound_to_source_and_live_access(tmp_path: Path) -> None:
    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    app.click(app.message("/ai", 1), "Включить предпросмотр")
    app.restart()
    article(app)
    assert analyze(app)
    preview = app.messages[-1]
    assert "Сохранить конспект" in visible(preview)
    assert not list((tmp_path / "05 Конспекты").glob("*.md"))
    (source,) = tmp_path.rglob("*.md")
    renamed = source.rename(tmp_path / "Moved.md")
    app.click(preview, "Сохранить конспект")
    assert "изменил" in app.messages[-1].text
    queue(app)
    app.click(app.messages[-1], "Открыть конспект 1")
    current = app.messages[-1]
    app.click(current, "Сохранить конспект")
    (file,) = (tmp_path / "05 Конспекты").glob("*.md")
    before = file.read_bytes()
    app.click(current, "Сохранить конспект")
    assert before == file.read_bytes() and len(model.inputs) == 1
    renamed.write_text(renamed.read_text().replace("private: false", "private: true"))
    app.click(current, "Читать конспект")
    assert FACT not in app.messages[-1].text
    queue(app)
    assert "Открыть конспект" not in visible(app.messages[-1])


@pytest.mark.parametrize("failure", ["taken", "sync", "notification"])
def test_finish_locally_without_spending_again(tmp_path: Path, failure: str) -> None:
    from tests.disk import fail_directory_sync

    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    article(app)
    target = tmp_path / "05 Конспекты"
    target.mkdir()
    path = target / f"{app.read()['id']}-v1.md"
    if failure == "notification":
        with patch.object(app, "exchange", side_effect=OSError), pytest.raises(OSError):
            analyze(app)
    else:
        if failure == "taken":
            path.write_text("Ручной файл")
            assert analyze(app)
            assert path.read_text() == "Ручной файл"
            path.rename(tmp_path / "Other.md")
        else:
            with fail_directory_sync(target, OSError()):
                assert analyze(app)
        recovery = app.messages[-1]
        assert "Завершить запись" in visible(recovery)
        app.restart()
        app.click(recovery, "Завершить запись")
    app.restart()
    queue(app)
    app.click(app.messages[-1], "Открыть конспект 1")
    assert FACT in app.messages[-1].text and FACT in path.read_text()
    assert len(model.inputs) == 1 and not analyze(app)


def test_long_material_resumes_coverage_without_repaying(tmp_path: Path) -> None:
    class Chapters(Analyst):
        def answer(self, blocks: dict[str, str]) -> dict[str, Any]:
            return {
                "claims": [
                    {"block": key, "text": value.split(" Введение")[0]}
                    for key, value in blocks.items()
                ]
            }

    model = Chapters()
    app = Scenario(tmp_path, provider=model.provider)
    app.message("/budget 0,03", 1)
    paragraphs = "".join(
        f"<p>Часть {i} описывает проект. Введение {'слово ' * 95}</p>"
        for i in range(12)
    )
    article(app, response(f"<article>{paragraphs}</article>"))
    assert analyze(app)
    assert len(model.inputs) == 1 and "Часть 11" not in model.inputs[0]
    app.restart()
    assert analyze(app)
    paused = app.messages[-1]
    assert (
        "Недостаточно средств" in paused.text
        and "Пропущены" in paused.text
        and "1 из 2" in paused.text
    )
    assert not list((tmp_path / "05 Конспекты").glob("*.md"))
    app.message("/budget 1", 5)
    app.click(paused, "Продолжить конспект")
    assert analyze(app) and not analyze(app)
    assert len(model.inputs) == 2 and "Часть 0" not in model.inputs[1]
    (file,) = (tmp_path / "05 Конспекты").glob("*.md")
    body = str(read(file)["body"])
    assert (
        "2 из 2" in body and body.count("Часть 0") == 1 and body.count("Часть 11") == 1
    )
    assert "$0,04" in app.messages[-1].text
    app.click(app.messages[-1], "Читать конспект")
    app.click(app.messages[-1], "Далее")
    app.click(app.messages[-1], "К карточке")
    assert "Конспект готов" in app.messages[-1].text


@pytest.mark.parametrize("quiet", [True, False])
def test_report_counts_live_reservations_in_one_period(
    tmp_path: Path, quiet: bool
) -> None:
    from datetime import timedelta

    from tests.integration.article_site import process
    from tests.integration.test_task_bulk import menu
    from tests.integration.test_task_forwards import HIDDEN
    from tests.test_capture import incoming

    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    if quiet:
        app.message("/quiet 00:31", 1)
    else:
        app.click(menu(app), "Начать сбор")
    end = app.messages[-1]
    for i, extra in enumerate(("Первый", "Второй", "Закрытый"), 10):
        if i == 12:
            app.message("/save_private", 8)
        app.feed(
            incoming(text=f"{FACT}\n\n{extra}", message_id=i, forward_origin=HIDDEN)
        )
        assert asyncio.run(process(app))
    assert analyze(app)
    model.pending.clear()
    model.release.clear()
    with ThreadPoolExecutor() as pool:
        worker = pool.submit(analyze, app)
        try:
            assert model.pending.wait(4)
            if quiet:
                app.now += timedelta(minutes=1)
                app.restart()
            else:
                app.click(end, "Завершить сбор")
            public, private = app.messages[-2:]
            assert (
                "2 материала" in public.text
                and "1 материал" in private.text
                and "🔒" in private.text
            )
            assert "Готово — 1 · Ожидают — 1" in public.text
            assert "Расходы на AI — $0,02 · Резерв — $0,02" in public.text
            assert "$0,02" not in private.text
        finally:
            model.release.set()
        assert worker.result()
    app.restart()
    assert app.messages[-1] is private
    assert not analyze(app) and all("Закрытый" not in data for data in model.inputs)
    assert not any("Конспект готов" in m.text for m in app.messages)
    app.click(public, "Открыть материалы")
    details = app.messages[-1]
    assert "Готово — 2 · Ожидают — 0" in details.text and "$0,04" in details.text
    app.click(details, "1. Конспект")
    assert FACT in app.messages[-1].text


def test_archive_is_opt_in_and_direct_analysis_precedes_paused_work(
    tmp_path: Path,
) -> None:
    from tests.integration.article_site import process
    from tests.integration.test_task_forwards import HIDDEN
    from tests.test_capture import incoming

    model = Analyst()
    app = Scenario(tmp_path)
    article(app)
    saved = app.messages[-1]
    app.provider = model.provider
    app.restart()
    assert not analyze(app)
    app.click(app.message("/ai", 4), "Пауза фоновой обработки")
    app.feed(
        incoming(
            text=f"{FACT}\n\nНовая публикация", message_id=5, forward_origin=HIDDEN
        )
    )
    assert asyncio.run(process(app)) and not analyze(app)
    app.restart()
    app.click(saved, "Конспект")
    app.click(app.messages[-1], "Создать конспект")
    assert analyze(app) and "Новая публикация" not in model.inputs[0]
    assert not analyze(app)
    app.click(app.message("/ai", 6), "Возобновить фон")
    assert (
        analyze(app)
        and len(model.inputs) == 2
        and "Новая публикация" in model.inputs[1]
    )
    app.click(saved, "Конспект")
    assert FACT in app.messages[-1].text
    assert not analyze(app)


def test_replaced_edition_cannot_publish_late_result(tmp_path: Path) -> None:
    from tests.integration.test_task_versions import CHECK, SAVE

    class Editions(Analyst):
        def answer(self, blocks: dict[str, str]) -> dict[str, Any]:
            return {"claims": [{"block": k, "text": v} for k, v in blocks.items()]}

    model = Editions()
    app = Scenario(tmp_path, provider=model.provider)
    article(app)
    saved = app.messages[-1]
    model.release.clear()
    with ThreadPoolExecutor() as pool:
        worker = pool.submit(analyze, app)
        try:
            assert model.pending.wait(4)
            app.click(saved, CHECK)
            download(
                app,
                lambda _: response(
                    "<article><p>Обработка 40 документов заняла 9 секунд.</p></article>"
                ),
            )
            app.click(app.messages[-1], SAVE)
        finally:
            model.release.set()
        assert worker.result()
    assert not list((tmp_path / "05 Конспекты").glob("*.md"))
    assert analyze(app)
    (summary,) = (tmp_path / "05 Конспекты").glob("*.md")
    assert (
        summary.stem.endswith("-v2")
        and "9 секунд" in summary.read_text()
        and "12 секунд" not in summary.read_text()
    )
    assert len(model.inputs) == 2 and not analyze(app)


@pytest.mark.parametrize("stage", ["waiting", "partial", "preview", "folder", "denied"])
def test_revocation_prevents_delivery_and_resume(tmp_path: Path, stage: str) -> None:
    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    app.click(app.message("/ai", 1), "Включить предпросмотр")
    if stage == "partial":
        article(
            app, response(f"<article><p>{FACT}</p><p>{'пример ' * 600}</p></article>")
        )
        assert analyze(app)
    else:
        article(app)
    if stage == "preview":
        assert analyze(app)
        card = app.messages[-1]
    if stage == "folder":
        (tmp_path / "05 Конспекты").mkdir()
        (tmp_path / "05 Конспекты/.private").touch()
    elif stage == "denied":
        model.release.clear()
        with ThreadPoolExecutor() as pool:
            worker = pool.submit(analyze, app)
            try:
                assert model.pending.wait(4)
                (source,) = tmp_path.rglob("*.md")
                (source.parent / ".private").touch()
            finally:
                model.release.set()
            assert worker.result()
        assert "$0,02" in app.message("/budget", 4).text
    else:
        app.message("/private_on", 5)
        app.message("/private_off", 6)
    app.restart()
    if stage == "preview":
        app.click(card, "Сохранить конспект")
        assert FACT not in app.messages[-1].text
    analyze(app)
    assert len(model.inputs) == int(stage in ("partial", "preview", "denied"))
    assert not list((tmp_path / "05 Конспекты").glob("*.md"))


def test_bookmark_has_no_charge_until_content_then_match_stays_local(
    tmp_path: Path,
) -> None:
    from tests.integration.article_site import process

    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    article(app, response(status=503))
    bookmark = app.messages[-1]
    assert "Нет текста для конспекта" in bookmark.text
    assert not analyze(app) and not model.inputs
    app.click(bookmark, "Попробовать снова")
    download(app, lambda _: PAGE)
    assert analyze(app)
    url = "http://example.test/notes"
    app.message(url)
    app.message(url, 6)
    assert asyncio.run(process(app))
    app.click(app.messages[-1], "Открыть материал")
    assert not analyze(app) and len(model.inputs) == 1
    assert len(list((tmp_path / "05 Конспекты").glob("*.md"))) == 1


def test_unverified_answer_links_to_original_without_creating_file(
    tmp_path: Path,
) -> None:
    class Invalid(Analyst):
        def answer(self, blocks: dict[str, str]) -> dict[str, Any]:
            return {
                "claims": [
                    {"block": next(iter(blocks)), "text": "40 документов за 12 минут."}
                ]
            }

    model = Invalid()
    app = Scenario(tmp_path, provider=model.provider)
    article(app)
    assert analyze(app)
    card = app.messages[-1]
    assert "Нужна проверка" in card.text and "12 минут" not in card.text
    assert not list((tmp_path / "05 Конспекты").glob("*.md"))
    app.click(card, "Оригинал")
    assert FACT in app.messages[-1].text
    assert len(model.inputs) == 1 and not analyze(app)


def test_moved_summary_in_private_folder_blocks_saved_buttons(tmp_path: Path) -> None:
    model = Analyst()
    app = Scenario(tmp_path, provider=model.provider)
    article(app)
    assert analyze(app)
    card = app.messages[-1]
    (summary,) = (tmp_path / "05 Конспекты").glob("*.md")
    closed = tmp_path / "Закрыто"
    closed.mkdir()
    (closed / ".private").touch()
    summary.rename(closed / "Moved.md")
    app.click(card, "Показать фрагмент")
    assert FACT not in app.messages[-1].text
    queue(app)
    assert "Открыть конспект" not in visible(app.messages[-1])
