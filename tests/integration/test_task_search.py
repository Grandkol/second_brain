import asyncio
import logging
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from shutil import copytree
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import psycopg
import pytest
from aiogram.methods import SendMessage
from aiogram.types import InlineKeyboardMarkup, LinkPreviewOptions, Update, User

from second_brain.ai import Model, Provider
from tests.integration.article_site import process
from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_ai import Wire
from tests.integration.test_task_albums import part, photo
from tests.integration.test_task_forwards import HIDDEN
from tests.test_capture import OWNER, incoming

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def record(path: Path, text: str, fields: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nid: {uuid4()}\n{fields}---\n{text}")
    return path


def answer(app: Scenario, prompt: SendMessage, text: str, number: int) -> Update:
    reply = incoming(
        message_id=app.ids[id(prompt)],
        text=prompt.text,
        **{"from": {"id": app.bot.id, "is_bot": True, "first_name": "Demo"}},
    ).message
    return incoming(message_id=number, text=text, reply_to_message=reply, date=app.sent)


def test_menu_and_command_find_the_same_note(tmp_path: Path) -> None:
    note = record(tmp_path / "Field.md", "# Поле\n\n## Опыт\n\nЗолотистый клевер.")
    app = Scenario(tmp_path)
    found = app.message("/search клевер")
    assert "Поле" in found.text and "Золотистый клевер." in found.text
    assert "Опыт" in found.text and "Найдена заметка" in found.text
    me = User(id=app.bot.id, is_bot=True, first_name="Demo")
    with patch.object(app.bot, "me", AsyncMock(return_value=me)):
        menu = app.message("/menu", 3)
    app.click(menu, "Поиск")
    prompt = app.messages[-1]
    assert "ответ" in prompt.text.lower()
    app.feed(answer(app, prompt, "клевер", 4))
    assert app.messages[-1].text == found.text
    assert list(tmp_path.rglob("*.md")) == [note]


def test_search_reply_never_becomes_a_capture(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/save_private", 10)
    prompt = app.message("/private", 11)
    assert "🔒" in prompt.text
    query = "Завтра в 12:00 прочитать https://example.invalid/page"
    empty = answer(app, prompt, "  ", 12)
    app.feed(empty)
    app.click(app.messages[-1], "Отмена")
    app.feed(answer(app, prompt, query, 13))
    assert "заново" in app.messages[-1].text
    update = answer(app, app.message("/search", 14), query, 15)
    app.feed(update)
    assert "Совпадений нет" in app.messages[-1].text
    app.feed(update)
    old = answer(app, app.message("/search", 16), "/task " + query, 17)
    app.now += timedelta(hours=2)
    app.feed(old)
    assert "заново" in app.messages[-1].text
    app.restart()
    app.feed(old)
    assert "заново" in app.messages[-1].text
    app.message("/search " + query, 18)
    assert not list(tmp_path.rglob("*.md"))
    app.message("/search", 19)
    app.message("Идея для статьи", 20)
    assert app.read()["private"] is True
    assert not app.tick("2026-10-06T09:00Z")
    app.message("/private_on", 21)
    app.message("/search " + query, 22)
    assert "🔒" in app.message("/note образец", 23).text


def search(app: Scenario, query: str) -> list[SendMessage]:
    start = len(app.messages)
    app.message(query, 200 + start)
    return app.messages[start:]


def test_exact_address_repository_and_bookmark_comment(tmp_path: Path) -> None:
    url = "https://example.invalid/research?a=x&b=3"
    repo = "https://github.com/demo/optical-scans"
    record(tmp_path / "Blog.md", ("optical-scans " + url + "\n") * 7)
    record(
        tmp_path / "Project.md",
        "Сканирование",
        f"type: article\nsource_kind: github\ntitle: demo/optical-scans\nurl: {repo}\n",
    )
    record(tmp_path / "Mirror.md", "Лишнее", f"type: article\nurl: {url}0\n")
    record(
        tmp_path / "Book.md",
        "Недоступно.\n\n## Мой комментарий\n\nСравнить линзы",
        f"type: bookmark\nurl: {url}\ncreated: 2026-10-04T20:01:00Z\n",
    )
    before = {p: p.read_bytes() for p in tmp_path.glob("*.md")}
    app = Scenario(tmp_path)
    exact = search(app, "/search " + url)[0].text
    assert exact.split("\n\n")[1].endswith(url) and "Book" in exact.split("\n\n")[1]
    assert repo in search(app, "/search optical-scans")[0].text
    assert url in search(app, "/search research?a=x")[0].text
    (bookmark,) = search(app, "/search сравнить линзы")
    assert url in bookmark.text and "04.10.2026" in bookmark.text
    assert "💬 Сравнить линзы" in bookmark.text and "Недоступно" not in bookmark.text
    assert (
        isinstance(bookmark.link_preview_options, LinkPreviewOptions)
        and bookmark.link_preview_options.is_disabled
    )
    assert {p: p.read_bytes() for p in tmp_path.glob("*.md")} == before


def test_open_matching_section_with_duplicate_headings_and_code(tmp_path: Path) -> None:
    url = "https://example.invalid/sandbox"
    source = record(
        tmp_path / "Doc.md",
        "# Опыты\n\n## Данные\n\nНеверная секция\n\n"
        + "Пример. " * 1000
        + "\n\n## Данные\n\n|Тип|Размер|\n|---|---|\n|Лист|капилляр|\n\n```python\n# example\nif root < 5 and root > 1:\n    print('ботаника & рост')\n```\n\n## Итог\n\nСледующая секция",
        f"type: note\nurl: {url}\n",
    )
    record(
        tmp_path / "Old.md",
        "Старый вывод",
        f"type: summary\nsource_id: {source.read_text().splitlines()[1][4:]}\nversion: 1\n",
    )
    app = Scenario(tmp_path)
    for query in ("капилляр", "ботаника"):
        (hit,) = search(app, "/search " + query)
        assert "Данные" in hit.text
        assert query in hit.text
        app.click(hit, "Читать")
        opened = app.messages[-1]
        assert "|Тип|Размер|" in opened.text and "|Лист|капилляр|" in opened.text
        assert (
            "if root < 5 and root > 1:" in opened.text
            and "ботаника & рост" in opened.text
        )
        assert (
            "Неверная секция" not in opened.text
            and "Следующая секция" not in opened.text
        )
        assert opened.parse_mode is None
        assert (
            isinstance(opened.link_preview_options, LinkPreviewOptions)
            and opened.link_preview_options.is_disabled
        )
    (summary,) = search(app, "/search старый вывод")
    assert "Совпадений нет" in summary.text and "Старый вывод" not in summary.text


def test_current_access_before_limit_and_before_opening(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    source = record(vault / "Sources" / "Parent.md", "Материал", "type: article\n")
    identifier = source.read_text().splitlines()[1][4:]
    child = record(vault / "Child.md", "Радуга дочерняя", f"source_id: {identifier}\n")
    record(vault / "Direct.md", "Радуга закрытая", "private: true\n")
    for n in range(6):
        record(vault / f"Ordinary{n}.md", "Радуга " * 10)
    marker = source.parent / ".private"
    marker.touch()
    app = Scenario(vault)
    assert "5 результатов" in search(app, "/search радуга")[0].text
    assert "🔒" in app.message("/search дочерняя").text
    hits = search(app, "/private радуга")
    (hit,) = hits
    assert hit.text.count("🔒") == 2
    index = next(
        i for i, block in enumerate(hit.text.split("\n\n")) if "дочерняя" in block
    )
    label = f"{index}. Читать"
    count = len(app.messages)
    app.click(hit, label, sender=OWNER + 1)
    app.click(hit, label, group=True)
    assert len(app.messages) == count
    assert isinstance(hit.reply_markup, InlineKeyboardMarkup)
    button = hit.reply_markup.inline_keyboard[index - 1][0]
    assert (
        button.callback_data
        and identifier not in button.callback_data
        and "Радуга" not in button.callback_data
    )
    forged = hit.model_copy(deep=True)
    app.ids[id(forged)] = app.ids[id(hit)]
    assert isinstance(forged.reply_markup, InlineKeyboardMarkup)
    forged.reply_markup.inline_keyboard[index - 1][0].callback_data = (
        "search:" + uuid4().hex
    )
    app.click(forged, label)
    assert "дочерняя" not in app.messages[-1].text
    app.click(hit, label)
    assert "дочерняя" in app.messages[-1].text and "🔒" in app.messages[-1].text
    marker.unlink()
    app.click(hit, label)
    assert "дочерняя" not in app.messages[-1].text
    assert "дочерняя" not in app.message("/private дочерняя").text
    public = app.message("/search дочерняя")
    source.write_text(source.read_text().replace("type: article", "private: true"))
    app.click(public, "Читать")
    assert "дочерняя" not in app.messages[-1].text
    child.write_text(
        child.read_text().replace("source_id:", "private: unclear\nsource_id:")
    )
    app.click(hit, label)
    assert "дочерняя" not in app.messages[-1].text
    assert "дочерняя" not in app.message("/search дочерняя").text


def test_exclusions_and_incomplete_search(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    note = record(vault / "Live.md", "Тетрадь стрекоза")
    copytree(vault, tmp_path / "desktop")
    for folder in (
        ".trash",
        ".obsidian",
        "09 Архив/Версии",
        "Сводки",
        "Черновики",
        "logs",
        "chats",
    ):
        record(vault / folder / "Hidden.md", "Тетрадь скрытая")
    (vault / ".stversions").mkdir()
    (vault / ".stversions" / "Live.md").write_bytes(note.read_bytes())
    (vault / "Link.md").symlink_to(
        record(tmp_path / "Outside.md", "Тетрадь посторонняя")
    )
    app = Scenario(vault)
    assert "Совпадений нет" in app.message("/search пробирка").text
    duplicate = vault / "Nest" / ".stversions" / "Live.md"
    duplicate.parent.mkdir(parents=True)
    duplicate.write_bytes((tmp_path / "desktop" / "Live.md").read_bytes())
    record(vault / "Healthy.md", "Тетрадь учебная")
    record(vault / "Conflict.sync-conflict-1.md", "Тетрадь конфликт")
    (vault / "Broken.md").write_bytes(b"---\nid: \xff")
    app.restart()
    output = "\n".join(h.text for h in search(app, "/search тетрадь"))
    assert "учебная" in output and "неполн" in output
    assert not any(
        word in output for word in ("конфликт", "посторонняя", "скрытая", "стрекоза")
    )
    vault.rename(tmp_path / "offline")
    assert "обход" in app.message("/search тетрадь").text.lower()


def test_forwards_album_and_saved_transcript(tmp_path: Path) -> None:
    record(
        tmp_path / "Voice.md",
        "Звуковой образец\n\n![[Audio/file.ogg]]",
        "tags: [аудиотека]\n",
    )
    app = Scenario(tmp_path)
    for i, post in enumerate(("/search лесная чаща", "/private морская гладь"), 10):
        app.feed(incoming(message_id=i, text=post, forward_origin=HIDDEN))
        assert asyncio.run(process(app))
    app.feed(part(18, "sky", "Розовое небо"))
    app.feed(part(19, "sky", "Ясное небо"))
    app.now += timedelta(seconds=5)
    with patch.object(app.bot, "download", side_effect=photo):
        assert asyncio.run(process(app))
    app.restart()
    (hidden,) = search(app, "/search морская")
    assert "морская гладь" in hidden.text and "https://" not in hidden.text
    (album,) = search(app, "/search небо")
    assert "https://t.me/cosmos/318" in album.text
    assert "Ясное небо" in app.message("/search ясное").text
    assert "Звуковой образец" in app.message("/search звуковой").text
    assert "аудиотека" in app.message("/search аудиотека").text


def test_budget_and_unavailable_database(
    tmp_path: Path,
    database: psycopg.Connection[tuple[object, ...]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    record(
        tmp_path / "Private.md",
        "Sapphiremarker Cobaltmarker",
        "type: article\nprivate: true\nurl: https://example.invalid/page-marker\n",
    )
    wire = Wire()
    app = Scenario(
        tmp_path,
        provider=Provider(
            (Model("quick", "Fast", fixed=Decimal("0.03")),), transport=wire
        ),
    )
    before = app.message("/budget", 4).text
    query = "/search Sapphiremarker"
    result = app.message(query, 5)
    assert (
        "page-marker" in result.text
        and "Cobaltmarker" not in result.text
        and "Читать" not in visible(result)
    )
    assert before == app.message("/budget", 6).text
    app.message("/budget 0", 7)
    zero = app.message("/budget", 8).text
    assert "Остаток $0,00" in zero
    assert app.message(query, 9).text == result.text
    assert app.message("/budget", 10).text == zero
    app.click(result, "Фильтры")
    app.click(app.messages[-1], "Период")
    period = app.messages[-1]
    database.execute("ALTER DATABASE recovery ALLOW_CONNECTIONS false")
    try:
        assert "недоступен" in app.message(query, 11).text
        app.click(result, "Фильтры")
        assert "недоступен" in app.messages[-1].text
        app.feed(answer(app, period, "01.13.2026", 12))
        assert "недоступен" in app.messages[-1].text
    finally:
        database.execute("ALTER DATABASE recovery ALLOW_CONNECTIONS true")
    assert not wire.bodies
    assert not any(
        key in caplog.text for key in ("Sapphiremarker", "Cobaltmarker", "page-marker")
    )


def test_short_query_ignores_incidental_url_substrings_and_standalone_tasks(
    tmp_path: Path,
) -> None:
    record(
        tmp_path / "Mail.md",
        "Почта",
        "type: article\nurl: https://mail.example.invalid/inbox\n",
    )
    record(
        tmp_path / "AI.md",
        "Модель",
        "type: article\nurl: https://example.invalid/ai/demo\n",
    )
    record(tmp_path / "Work.md", "AI task-marker", "type: task\nstatus: active\n")
    app = Scenario(tmp_path)
    (hit,) = search(app, "/search ai")
    assert "/ai/demo" in hit.text
    assert "mail.example" not in hit.text and "task-marker" not in hit.text
    assert "mail.example" in app.message("/search mail.example", 202).text


def test_five_long_notes_use_one_message_and_keep_link_destinations(
    tmp_path: Path,
) -> None:
    urls = []
    for i in range(5):
        url = f"https://example.invalid/{i}?q=" + "a" * 300 + "&last=1"
        urls.append(url)
        record(
            tmp_path / f"Long{i}.md",
            "## " + "🌙" * 120 + "\n\nЛуна " + "🚀" * 480,
            f"title: '{i} <b> & " + "💡" * 200 + f"'\nurl: {url}\n",
        )
    app = Scenario(tmp_path)
    (hit,) = search(app, "/search луна")
    assert hit.parse_mode is None and hit.text.count("<b> &") == 5
    assert len(hit.text.encode("utf-16-le")) <= 8192 and hit.entities
    assert {e.url for e in hit.entities if e.type == "text_link"} == set(urls)
    for entity in hit.entities:
        text = entity.extract_from(hit.text)
        if entity.url:
            assert text.endswith("…") and entity.url.startswith(text[:-1])
