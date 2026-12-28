import asyncio
from datetime import datetime
from pathlib import Path
from shutil import copytree
from unittest.mock import patch

import pytest
from aiogram.methods import SendMessage

from tests.integration.article_site import download, process, response
from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_article_plans import URL, read
from tests.integration.test_task_search import answer, record, search
from tests.integration.test_task_search_semantic import Topics

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def click(app: Scenario, message: SendMessage, label: str) -> list[SendMessage]:
    start = len(app.messages)
    app.click(message, label)
    return app.messages[start:]


def test_five_then_two_distinct_results_and_return(tmp_path: Path) -> None:
    for n in range(7):
        record(tmp_path / f"Sample{n}.md", "Кристалл\n\n## Цвет\n\nКристалл")
    app = Scenario(tmp_path)
    first = search(app, "/search кристалл")
    assert len(first) == 5
    second = click(app, first[-1], "Далее")
    assert len(second) == 2 and "Далее" not in visible(second[-1])
    assert {m.text.split()[0] for m in first + second} == {
        f"Sample{i}" for i in range(7)
    }
    (opened,) = click(app, second[0], "Открыть")
    assert "Кристалл" in opened.text
    back = click(app, opened, "К результатам")
    assert [m.text for m in back] == [m.text for m in second]
    previous = click(app, back[-1], "Назад")
    assert [m.text for m in previous] == [m.text for m in first]


def test_private_filters_include_local_days_and_reset_only_filters(
    tmp_path: Path,
) -> None:
    for name, created in [
        ("Earlier", "2026-10-03T20:59:59Z"),
        ("First", "2026-10-03T21:00:00Z"),
        ("Last", "2026-10-05T20:59:59Z"),
        ("Later", "2026-10-05T21:00:00Z"),
        ("Unknown", ""),
    ]:
        record(
            tmp_path / f"{name}.md",
            "Клубника",
            f"created: {created}\nprivate: true\ntags: [грядка]\n",
        )
    record(
        tmp_path / "Berry.md",
        "Клубника",
        "private: true\ntype: project\ntags: [грядка]\ncreated: 2026-10-04\n",
    )
    record(
        tmp_path / "Bush.md",
        "Клубника",
        "private: true\ntags: [лес]\ncreated: 2026-10-05\n",
    )
    record(
        tmp_path / "Hidden.md",
        "Клубника",
        "tags: [скрытый, грядка]\ncreated: 2026-10-05\n",
    )
    app = Scenario(tmp_path)
    first = search(app, "/private клубника")
    second = click(app, first[-1], "Далее")
    assert len(second) == 2
    (menu,) = click(app, second[-1], "Фильтры")
    (kinds,) = click(app, menu, "Тип")
    notes = click(app, kinds, "Заметка")
    assert len(notes) == 5 and "Назад" not in visible(notes[-1])
    (menu,) = click(app, notes[-1], "Фильтры")
    (tags,) = click(app, menu, "Тег")
    assert "скрытый" not in visible(tags)
    garden = click(app, tags, "грядка")
    assert len(garden) == 5 and "Далее" not in visible(garden[-1])
    (menu,) = click(app, garden[-1], "Фильтры")
    (prompt,) = click(app, menu, "Период")
    start = len(app.messages)
    app.feed(answer(app, prompt, "04.10.2026 – 05.10.2026", 71))
    selected = app.messages[start:]
    assert len(selected) == 2
    assert {m.text.split()[1] for m in selected} == {"First", "Last"}
    (opened,) = click(app, selected[-1], "Открыть")
    returned = click(app, opened, "К результатам")
    assert [m.text for m in returned] == [m.text for m in selected]
    (menu,) = click(app, returned[-1], "Фильтры")
    (kinds,) = click(app, menu, "Тип")
    (empty,) = click(app, kinds, "Статья")
    assert "Совпадений нет" in empty.text
    reset = click(app, empty, "Сбросить фильтры")
    assert [m.text for m in reset] == [m.text for m in first]
    assert len(list(tmp_path.glob("*.md"))) == 8


def test_private_links_hide_ambiguous_names_and_stale_text(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    record(
        vault / "Hub.md",
        "Цветоводство\n\n[[Seed]] [[Plot]] [[Plant]]",
        "private: true\n",
    )
    record(vault / "Seed.md", "Семена", "private: true\n")
    record(vault / "A/Plot.md", "Луг", "private: true\n")
    record(vault / "B/Plot.md", "Сад", "private: true\n")
    record(vault / "Plant.md", "Выращивание", "")
    record(vault / "Other.md", "Цветоводство общая")
    app = Scenario(vault)
    (hub,) = search(app, "/private цветоводство")
    (article,) = click(app, hub, "Открыть")
    (seed,) = click(app, article, "Связанные заметки")
    assert "Seed" in seed.text and "🔒" in seed.text
    (target,) = click(app, seed, "Открыть")
    assert "Семена" in target.text
    source = vault / "Seed.md"
    source.write_text(source.read_text().replace("private: true", "private: false"))
    (stale,) = click(app, seed, "Открыть")
    assert "Семена" not in stale.text
    refreshed = click(app, stale, "Обновить")
    assert len(refreshed) == 1 and "общая" not in refreshed[0].text
    (current,) = click(app, refreshed[0], "Открыть")
    assert "Связанные заметки" not in visible(current)
    path = vault / "Hub.md"
    path.write_text(path.read_text().replace("Цветоводство", "Огород"))
    (stale,) = click(app, refreshed[0], "Открыть")
    assert "Цветоводство" not in stale.text and "Обновить" in visible(stale)


def test_updated_article_opens_task_and_survives_completion(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault)
    app.message(URL, 2)
    download(app, lambda _: response("<article>Старая статья</article>"))
    (article,) = vault.rglob("*.md")
    app.sent = app.now = datetime.fromisoformat("2026-10-06T18:00:00+03:00")
    app.message("Прочитать завтра", 10)
    (task,) = (vault / "Inbox").glob("*.md")
    app.message(URL, 11)
    assert asyncio.run(process(app))
    app.click(app.messages[-1], "Проверить обновление")
    download(app, lambda _: response("<article>Северное сияние</article>"))
    app.click(app.messages[-1], "Подтвердить обновление")
    app.restart()
    assert read(task)["source_id"] == read(article)["id"]
    desktop = copytree(vault, tmp_path / "desktop")
    hit = next(m for m in search(app, "/search сияние") if URL in m.text)
    assert URL in hit.text
    (material,) = click(app, hit, "Открыть")
    assert URL in material.text and "Северное сияние" in material.text
    (linked,) = click(app, material, "Открыть задачу")
    assert (
        URL in linked.text
        and "Прочитать" in linked.text
        and "07.10.2026" in linked.text
    )
    (back,) = click(app, linked, "К материалу")
    assert back.text == material.text
    for path in vault.rglob("*.md"):
        assert path.read_bytes() == (desktop / path.relative_to(vault)).read_bytes()
    app.click(app.open_task(app.message("/tasks", 16)), "Выполнено")
    assert read(task)["status"] == "completed"
    assert any(URL in m.text for m in search(app, "/search сияние"))


def test_choose_reminder_once_for_saved_article(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault)
    app.message(URL, 2)
    download(app, lambda _: response("<article>Этюд о пчёлах</article>"))
    (article,) = vault.rglob("*.md")
    desktop = copytree(vault, tmp_path / "desktop")
    app.restart()
    hit = next(m for m in search(app, "/search пчёлах") if URL in m.text)
    (first,) = click(app, hit, "Напомнить")
    assert "Когда напомнить" in first.text
    assert list(vault.rglob("*.md")) == [article]
    app.click(first, "Отмена")
    app.click(first, "Завтра в 10:00")
    assert list(vault.rglob("*.md")) == [article]
    (material,) = click(app, hit, "Открыть")
    (choose,) = click(app, material, "Напомнить")
    app.click(material, "Напомнить")
    assert "Когда напомнить" not in app.messages[-1].text
    assert list(vault.rglob("*.md")) == [article]
    app.click(choose, "Завтра в 18:00")
    app.click(choose, "Завтра в 18:00")
    app.click(choose, "Завтра в 10:00")
    (task,) = (vault / "04 Задачи").glob("*.md")
    assert read(task)["source_id"] == read(article)["id"]
    assert read(task)["due"] == "2026-10-07T18:00"
    assert article.read_bytes() == (desktop / article.relative_to(vault)).read_bytes()
    copytree(vault, desktop, dirs_exist_ok=True)
    assert task.read_bytes() == (desktop / task.relative_to(vault)).read_bytes()
    assert not app.tick("2026-10-07T17:59+03:00")
    (alarm,) = app.tick("2026-10-07T18:00+03:00", workers=2)
    assert not app.tick("2026-10-07T18:01+03:00")
    app.click(alarm, "Открыть задачу")
    assert URL in app.messages[-1].text


def test_private_reminder_rechecks_scope_at_custom_time(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/note Лесной орех", 40)
    (path,) = tmp_path.rglob("*.md")
    marker = path.parent / ".private"
    marker.touch()
    app.restart()
    note = search(app, "/private орех")[0]
    (choose,) = click(app, note, "Напомнить")
    (custom,) = click(app, choose, "Своё время")
    marker.unlink()
    app.feed(answer(app, custom, "завтра в 15:00", 41))
    stale = app.messages[-1]
    assert "орех" not in stale.text and "Обновить" in visible(stale)
    assert "орех" not in click(app, stale, "Обновить")[0].text
    assert list(tmp_path.rglob("*.md")) == [path]
    note = search(app, "/search орех")[0]
    (choose,) = click(app, note, "Напомнить")
    (custom,) = click(app, choose, "Своё время")
    app.feed(answer(app, custom, "завтра в 15:00", 42))
    review = app.messages[-1]
    assert list(tmp_path.rglob("*.md")) == [path]
    app.click(review, "Создать задачу")
    app.click(review, "Создать задачу")
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    assert read(task)["source_id"] == read(path)["id"]


def test_changed_private_page_offers_refresh_without_old_links(tmp_path: Path) -> None:
    for n in range(6):
        record(tmp_path / f"Note{n}.md", "Кристалл [[Quartz]]", "private: true\n")
    record(tmp_path / "Quartz.md", "Кварц", "private: true\n")
    record(tmp_path / "Other.md", "Кристалл открытый")
    app = Scenario(tmp_path)
    first = search(app, "/private кристалл")
    assert len(first) == 5
    (linked,) = click(app, first[-1], "Связанные заметки")
    assert "Quartz" in linked.text
    changed = tmp_path / (first[0].text.split()[1] + ".md")
    changed.write_text(changed.read_text().replace("private: true", "private: false"))
    (stale,) = click(app, first[-1], "Далее")
    assert "Обновить" in visible(stale) and "Кристалл" not in stale.text
    refreshed = click(app, stale, "Обновить")
    assert len(refreshed) == 5 and all(
        "🔒" in m.text and "открытый" not in m.text for m in refreshed
    )
    assert "Далее" not in visible(refreshed[-1])


def test_stale_filter_never_repeats_a_newly_public_tag(tmp_path: Path) -> None:
    note = record(tmp_path / "Petals.md", "Ромашка", "private: true\ntags: [полевые]\n")
    app = Scenario(tmp_path)
    (hit,) = search(app, "/private ромашка")
    (menu,) = click(app, hit, "Фильтры")
    (tags,) = click(app, menu, "Тег")
    (filtered,) = click(app, tags, "полевые")
    note.write_text(note.read_text().replace("private: true", "private: false"))
    (closed,) = click(app, filtered, "Фильтры")
    assert "полевые" not in visible(closed) and "Обновить" in visible(closed)


def test_semantic_navigation_keeps_scope_and_selected_tag(tmp_path: Path) -> None:
    for n in range(7):
        record(
            tmp_path / f"Drift{n}.md",
            f"Снова выпал снег {n}.\n\n## Январь\n\nСнег",
            "private: true\ntags: [погода]\n",
        )
    record(tmp_path / "Atlas.md", "Снег на карте", "private: true\ntags: [карта]\n")
    record(tmp_path / "Roads.md", "На дороге снег", "tags: [погода]\n")
    with patch("second_brain.embeddings.configured", return_value=Topics()):
        app = Scenario(tmp_path)
        found = search(app, "/private blizzard")
        assert len(found) == 5 and all("по смыслу" in m.text for m in found)
        (menu,) = click(app, found[-1], "Фильтры")
        (tags,) = click(app, menu, "Тег")
        first = click(app, tags, "погода")
        second = click(app, first[-1], "Далее")
        assert len(first) == 5 and len(second) == 2
        assert {m.text.split()[1] for m in first + second} == {
            f"Drift{i}" for i in range(7)
        }
        (opened,) = click(app, second[-1], "Открыть")
        assert "выпал снег" in opened.text and "🔒" in opened.text
        back = click(app, opened, "К результатам")
        assert [m.text for m in back] == [m.text for m in second]


def test_private_reminder_inherits_telegram_reply_source(tmp_path: Path) -> None:
    from tests.test_capture import incoming

    app = Scenario(tmp_path)
    parent = incoming(message_id=80, text="/note Берег", date=app.sent)
    app.feed(parent)
    (source,) = tmp_path.rglob("*.md")
    app.feed(
        incoming(
            message_id=81,
            text="/note Причал",
            date=app.sent,
            reply_to_message=parent.message,
        )
    )
    source.write_text(source.read_text().replace("---\n", "---\nprivate: true\n", 1))
    app.restart()
    (note,) = search(app, "/private причал")
    (choose,) = click(app, note, "Напомнить")
    app.click(choose, "Завтра в 10:00")
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    assert read(task)["private"] is True
    assert "🔒" in choose.text and "🔒" in app.messages[-1].text


def test_stop_private_page_and_relations_when_scope_changes(tmp_path: Path) -> None:
    from aiogram import Bot

    marker = tmp_path / ".private"
    marker.touch()
    record(tmp_path / "Hub.md", "Садоводство [[Seed]] [[Plot]]")
    record(tmp_path / "Seed.md", "Зелёные семена")
    record(tmp_path / "Plot.md", "Зелёные участки")
    app = Scenario(tmp_path)
    exchange = app.exchange

    async def revoke(bot: Bot, method: object, **kwargs: object) -> object:
        result = await exchange(bot, method, **kwargs)
        if isinstance(method, SendMessage):
            marker.unlink(missing_ok=True)
        return result

    with patch.object(app, "exchange", revoke):
        first, stale = search(app, "/private зелёные")
    assert "🔒" in first.text and "Обновить" in visible(stale)
    assert "Зелёные" not in stale.text
    marker.touch()
    (hub,) = search(app, "/private садоводство")
    with patch.object(app, "exchange", revoke):
        first, stale = click(app, hub, "Связанные заметки")
    assert "🔒" in first.text and "Обновить" in visible(stale)
    assert "Seed" not in stale.text and "Plot" not in stale.text


def test_long_search_address_and_rejected_send_preserve_alarm(tmp_path: Path) -> None:
    from aiogram import Bot
    from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter

    url = "https://example.invalid/path?content=" + "a" * 3920 + "&final=1"
    record(tmp_path / "Moon.md", "Сияние " * 120, f"type: article\nurl: {url}\n")
    app = Scenario(tmp_path)
    app.message("/task Завтра в 15:00 проверить трубы", 45)
    app.restart()
    hits = search(app, "/search сияние")
    assert url in "\n".join(h.text for h in hits)
    assert all(len(h.text.encode("utf-16-le")) <= 8192 for h in hits)
    opened = click(app, hits[-1], "Открыть")
    assert url in "\n".join(h.text for h in opened)
    assert all(len(h.text.encode("utf-16-le")) <= 8192 for h in opened)

    async def reject(bot: Bot, method: object, **kwargs: object) -> object:
        if isinstance(method, SendMessage):
            if "Сияние" in method.text:
                raise TelegramRetryAfter(method, "Too many requests", retry_after=1)
            raise TelegramBadRequest(method, "Rejected")
        return True

    with patch.object(app, "exchange", reject):
        assert not search(app, "/search сияние")
        assert not click(app, hits[-1], "Фильтры")
    assert "Совпадений нет" in app.message("/search ежевика", 52).text
    (alarm,) = app.tick("2026-10-06T15:00+03:00")
    assert "трубы" in alarm.text


def test_saved_day_wins_over_forward_date(tmp_path: Path) -> None:
    record(
        tmp_path / "Post.md",
        "Тюльпан",
        "type: forward\ncreated: 2026-10-03T20:59:59Z\nsaved_at: 2026-10-03T21:00:00Z\n",
    )
    app = Scenario(tmp_path)
    (post,) = search(app, "/search тюльпан")
    (menu,) = click(app, post, "Фильтры")
    (prompt,) = click(app, menu, "Период")
    app.feed(answer(app, prompt, "04.10.2026", 22))
    assert "04.10.2026" in app.messages[-1].text and "Тюльпан" in app.messages[-1].text


def test_invalid_task_and_custom_duplicate_hide_dependents(tmp_path: Path) -> None:
    task = record(tmp_path / "Plan.md", "Сено забрать", "type: task\nstatus: broken\n")
    hay = record(tmp_path / "Field.md", "Сено полевое")
    key = read(hay)["id"]
    copy = tmp_path / "Copy.md"
    copy.write_text(f"---\nid: {key}\ntype: custom\nprivate: true\n---\nСено спорное")
    record(tmp_path / "Barn.md", "Сено в сарае", f"source_id: {key}\n")
    record(tmp_path / "Good.md", "Сено сухое")
    app = Scenario(tmp_path)
    output = "\n".join(h.text for h in search(app, "/search сено"))
    assert "сухое" in output and "неполн" in output
    assert not any(
        word in output for word in ("спорное", "забрать", "полевое", "сарае")
    )
    copy.unlink()
    task.write_text(task.read_text().replace("broken", "active"))
    app.restart()
    assert len(search(app, "/search сено")) == 4


def test_creation_prompts_are_not_missing_sources(tmp_path: Path) -> None:
    from tests.test_capture import incoming

    app = Scenario(tmp_path)
    app.feed(answer(app, app.message("/note", 61), "Сапфир крупный", 62))
    app.feed(answer(app, app.message("/task", 63), "Сапфир купить", 64))
    app.restart()
    hits = search(app, "/search сапфир")
    assert len(hits) == 2 and all("Сапфир" in hit.text for hit in hits)
    parent = incoming(message_id=55, text="Неизвестный источник").message
    app.feed(
        incoming(
            message_id=65,
            text="/note Сапфир скрытый",
            date=app.sent,
            reply_to_message=parent,
        )
    )
    app.restart()
    output = "\n".join(h.text for h in search(app, "/search сапфир"))
    assert "скрытый" not in output and "неполн" in output


def test_project_links_survive_rename_and_code_examples_are_not_links(
    tmp_path: Path,
) -> None:
    project = record(tmp_path / "Projects/Garden.md", "Розы", "type: project\n")
    record(tmp_path / "Code.md", "Только пример", "private: true\n")
    record(
        tmp_path / "Article.md",
        "Весна\n\n~~~md\n[[Code]]\n~~~\n\n`[[Code]]` \\[[Code]]",
        f"private: true\ntype: article\nproject_ids: [{read(project)['id']}]\nprojects: ['[[Old]]']\n",
    )
    app = Scenario(tmp_path)
    (article,) = search(app, "/search весна")
    (linked,) = click(app, article, "Связанные заметки")
    assert "Garden" in linked.text
    (hit,) = search(app, "/search розы")
    (back,) = click(app, hit, "Связанные заметки")
    assert "Article" in back.text
    (private,) = search(app, "/private весна")
    assert "Связанные заметки" not in visible(private)


def test_author_comment_heading_needs_saved_boundary(tmp_path: Path) -> None:
    body = "## Мой комментарий\n\nАвторская фраза\n\n## Дальше\n\nВывод"
    record(tmp_path / "Raw.md", body, "type: article\n")
    record(
        tmp_path / "Old.md",
        body + "\n\n![[Summary]]\n\n## Мой комментарий\n\nЗаметка владельца",
        "type: article\nsummary_link: '[[Summary]]'\n",
    )
    record(
        tmp_path / "New.md",
        body + "\n\n## Мой комментарий\n\nЗаметка владельца",
        f"type: article\nsource_length: {len(body)}\n",
    )
    app = Scenario(tmp_path)
    for query in ("авторская", "вывод"):
        hits = search(app, "/search " + query)
        assert len(hits) == 3 and all("в тексте автора" in hit.text for hit in hits)
    comments = search(app, "/search владельца")
    assert len(comments) == 2 and all("в комментарии" in hit.text for hit in comments)


def test_attachment_keeps_caption_and_saved_properties(tmp_path: Path) -> None:
    record(tmp_path / "Field.md", "![[HiddenPhoto.jpg]]\nЛесной пейзаж")
    record(
        tmp_path / "Code.md",
        "Репозиторий",
        "type: article\nsource_kind: github\nrevision: oct12tag\n",
    )
    record(
        tmp_path / "Birds.md",
        "Кукушки",
        "type: article\nsource_kind: youtube\nduration: PT9M32S\n",
    )
    app = Scenario(tmp_path)
    for word in ("пейзаж", "oct12tag", "PT9M32S"):
        (hit,) = search(app, "/search " + word)
        assert word in hit.text
    assert "Совпадений нет" in app.message("/search HiddenPhoto.jpg").text
