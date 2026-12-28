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
