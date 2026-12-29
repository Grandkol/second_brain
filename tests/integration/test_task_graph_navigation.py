from pathlib import Path
from shutil import copytree

import psycopg
import pytest
from aiogram import Bot
from aiogram.methods import EditMessageText, SendMessage

from tests.integration.article_site import download
from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_article_plans import (
    COMMENT,
    PAGE,
    URL,
    linked_plan,
    read,
)
from tests.integration.test_task_search import record, search
from tests.test_capture import OWNER

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def step(app: Scenario, message: SendMessage, label: str) -> SendMessage:
    start = len(app.messages)
    app.click(message, label)
    (edited,) = app.messages[start:]
    assert app.ids[id(edited)] == app.ids[id(message)]
    return edited


def test_open_explicit_link_in_place(tmp_path: Path) -> None:
    record(tmp_path / "Hub.md", "Сапфир [[Архив/Камень#Цвет|образец]]")
    record(tmp_path / "Архив/Камень.md", "# Камень\n\n## Цвет\n\nСиний")
    app = Scenario(tmp_path)
    (hit,) = search(app, "/search сапфир")
    page = step(app, hit, "🔗 Связанные материалы · 1")
    assert "Заметки" in page.text and "Камень · ссылается на" in page.text
    target = step(app, page, "Камень")
    assert "Синий" in target.text and "Почему связаны?" in visible(target)


def test_restore_directions_and_evidence_from_files(
    tmp_path: Path, database: psycopg.Connection[tuple[object, ...]]
) -> None:
    vault = tmp_path / "server"
    project = record(
        vault / "Проект.md", "# Мастерская\n\nТокарный станок", "type: project\n"
    )
    article = record(
        vault / "Обзор.md",
        "Сапфир [[Проект|оборудование]] и [[Проект|инструменты]]",
        f"type: article\ncreated: 2026-10-04\nurl: https://example.invalid/sapphire\ncomment: Моя пометка\nproject_ids: [{read(project)['id']}]\nprojects: ['[[Проект]]']\n",
    )
    record(
        vault / "Чтение.md",
        "Проверить обзор",
        f"type: task\nstatus: completed\nsource_id: {read(article)['id']}\nsource_link: '[[Обзор]]'\n",
    )
    desktop = copytree(vault, tmp_path / "desktop")
    for folder in (vault, desktop):
        if folder == desktop:
            database.execute("DROP DATABASE recovery")
            database.execute("CREATE DATABASE recovery")
        app = Scenario(folder)
        (hit,) = search(app, "/search сапфир")
        page = step(app, hit, "🔗 Связанные материалы · 2")
        assert "Проекты" in page.text and "часть проекта" in page.text
        assert "Задачи" in page.text and "выполнена" in page.text
        target = step(app, page, "Мастерская")
        why = step(app, target, "Почему связаны?")
        assert all(
            t in why.text
            for t in (
                "Обзор",
                "ссылается на",
                "часть проекта",
                "оборудование",
                "инструменты",
                "04.10.2026",
                "владелец",
            )
        )
        assert str(read(project)["id"]) not in why.text
        target = step(app, why, "Назад")
        reverse = step(app, target, "🔗 Связанные материалы · 1")
        assert "материал проекта" in reverse.text and "ссылка из" in reverse.text
        back = step(app, reverse, "Обзор")
        assert (
            "https://example.invalid/sapphire" in back.text
            and "Моя пометка" in back.text
        )
        assert "Сапфир" not in back.text and "конспект" not in visible(back).lower()
        task = step(
            app, step(app, back, "🔗 Связанные материалы · 2"), "Проверить обзор"
        )
        assert "Задача выполнена" in task.text
        assert (
            "задача по материалу" in step(app, task, "🔗 Связанные материалы · 1").text
        )
    for path in vault.rglob("*.md"):
        assert path.read_bytes() == (desktop / path.relative_to(vault)).read_bytes()


def test_page_groups_cycle_and_private_scope(tmp_path: Path) -> None:
    record(tmp_path / "Узел.md", "Кварц [[Узел]]", "private: true\n")
    for number in range(1, 8):
        record(
            tmp_path / f"Цель {number}.md",
            "[[Узел]]",
            f"created: 2026-10-0{number}\n"
            + ("private: true\n" if number == 2 else ""),
        )
    record(tmp_path / "Сам.md", "Изумруд [[Сам]]")
    app = Scenario(tmp_path)
    assert "Связанные материалы" not in visible(search(app, "/search изумруд")[0])
    private = step(app, search(app, "/private кварц")[0], "🔗 Связанные материалы · 1")
    assert (
        "🔒" in private.text
        and "Цель 2" in private.text
        and "Цель 3" not in private.text
    )
    first = step(app, search(app, "/search кварц")[0], "🔗 Связанные материалы · 7")
    assert (
        first.text.count("Цель ") == 5
        and "Цель 3" in first.text
        and "Цель 2" not in first.text
    )
    second = step(app, first, "Далее")
    assert (
        second.text.count("Цель ") == 2
        and "Цель 2" in second.text
        and "🔒" in second.text
    )
    target = step(app, second, "Цель 1")
    why = step(app, target, "Почему связаны?")
    assert "Цель 1" in why.text and "Узел" in why.text
    second_again = step(app, step(app, why, "Назад"), "Назад")
    assert second_again.text == second.text
    target = step(app, second_again, "Цель 2")
    cycle = step(app, step(app, target, "🔗 Связанные материалы · 1"), "Узел")
    assert "Кварц" in cycle.text and "Назад" not in visible(cycle)
    start = step(
        app, step(app, cycle, "🔗 Связанные материалы · 7"), "К исходной записи"
    )
    assert start.text == cycle.text


def test_stale_selection_never_reveals_changed_material(tmp_path: Path) -> None:
    root = record(tmp_path / "Начало.md", "Шунгит [[Опыт]]")
    target = record(tmp_path / "Опыт.md", "Старая фраза")
    app = Scenario(tmp_path)
    hit = search(app, "/search шунгит")[0]
    page = step(app, hit, "🔗 Связанные материалы · 1")
    app.click(page, "Опыт", sender=OWNER + 1)
    app.click(page, "Опыт", group=True)
    assert app.messages[-1] == page
    app.message("/private_on", 40)
    app.click(page, "Опыт")
    assert "фраза" not in app.messages[-1].text
    app.message("/private_off", 41)
    page = step(app, search(app, "/search шунгит")[0], "🔗 Связанные материалы · 1")
    app.restart()
    target.write_text(target.read_text().replace("Старая", "Новая"))
    stale = step(app, page, "Опыт")
    assert "фраза" not in stale.text and "устарел" in stale.text
    page = step(app, stale, "Обновить")
    target.unlink()
    stale = step(app, page, "Опыт")
    empty = step(app, stale, "Обновить")
    assert "Связанных материалов больше нет" in empty.text
    assert "Связанные материалы" not in visible(step(app, empty, "К исходной записи"))
    assert "Шунгит [[Опыт]]" in root.read_text()


def test_article_with_reading_task_updates_receipt_without_sending(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    app.click(linked_plan(app), "Сохранить статью и задачу")
    download(app, lambda _: PAGE)
    receipt = app.messages[-1]
    count = len(app.messages)
    originals = {p: p.read_bytes() for p in tmp_path.rglob("*.md")}
    app.restart()
    assert len(app.messages) == count + 1 and app.edits[-1] == app.ids[id(receipt)]
    saved = app.messages[-1]
    assert receipt.text == saved.text and "Открыть задачу" in visible(saved)
    page = step(app, saved, "🔗 Связанные материалы · 1")
    task = step(app, page, "Прочитать статью")
    assert URL in task.text and "Выполнено" in visible(task)
    source = step(app, task, "К исходной записи")
    assert (
        URL in source.text
        and COMMENT in source.text
        and "Завтра позвонить" not in source.text
    )
    assert "конспект" not in visible(source).lower()
    assert all(p.read_bytes() == raw for p, raw in originals.items())
    task = app.open_task(app.message("/tasks", 27))
    listing = step(app, task, "🔗 Связанные материалы · 1")
    assert "задача по материалу" in listing.text
    assert "Выполнено" in visible(step(app, listing, "К исходной записи"))


def test_uneditable_confirmation_is_silent_and_reopening_rechecks_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record(tmp_path / "План.md", "Запасной проект")
    app = Scenario(tmp_path)
    saved = app.message("/note Поездка [[План]]")
    before = len(app.messages)
    calls = []
    normal = app.exchange

    async def unavailable(bot: Bot, method: object, **kwargs: object) -> object:
        if isinstance(method, EditMessageText):
            calls.append(method.message_id)
            raise OSError
        return await normal(bot, method, **kwargs)

    with monkeypatch.context() as blocked:
        blocked.setattr(app, "exchange", unavailable)
        app.restart()
        app.restart()
    assert len(app.messages) == before and calls == [app.ids[id(saved)]]
    app.click(saved, "Открыть заметку")
    reopened = app.messages[-1]
    page = step(app, reopened, "🔗 Связанные материалы · 1")
    assert "Запасной проект" in step(app, page, "План").text
    source = step(app, app.messages[-1], "К исходной записи")
    assert "Поездка" in source.text and "Напомнить" in visible(source)
    (note,) = list((tmp_path / "Inbox").rglob("*.md"))
    note.write_text(note.read_text().replace("[[План]]", ""))
    app.click(saved, "Открыть заметку")
    assert "Связанные материалы" not in visible(app.messages[-1])


def test_conflict_aliases_and_renamed_target_never_follow_a_replacement(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "server"
    root = record(
        vault / "Сырьё.md",
        "Кремень [[Лаборатория/Данные#Проба|замер]] [[Версия]] [[Брак]] [[Другой]] [[Дубль]]\n"
        "~~~md\n[[Код]]\n~~~\n`[[Код]]` \\[[Код]] ![[Код]]\n    [[Код]]",
    )
    record(vault / "A/Дубль.md", "Первая")
    record(vault / "B/Дубль.md", "Вторая")
    record(vault / "Код.md", "Пример")
    record(vault / "09 Архив/Версии/Версия.md", "Неактивна")
    record(vault / ".trash/Другой.md", "Удалён")
    record(vault / ".stversions/Брак.md", "История")
    target = record(vault / "Лаборатория/Данные.md", "## Проба\n\nЖёлтый")
    original = root.read_bytes()
    app = Scenario(vault)

    def lookup() -> SendMessage:
        return search(app, "/search кремень")[0]

    page = step(app, lookup(), "🔗 Связанные материалы · 1")
    assert "Данные" in page.text
    moved = target.rename(vault / "Наблюдения.md")
    stale = step(app, page, "Данные")
    assert "Жёлтый" not in stale.text
    app.restart()
    assert "Наблюдения" in step(app, lookup(), "🔗 Связанные материалы · 1").text
    record(target, "Подмена")
    app.restart()
    assert "Связанные материалы" not in visible(lookup())
    target.unlink()
    for name in ("Два.md", "Наблюдения.sync-conflict-20260101-010000-TEST.md"):
        other = vault / name
        other.write_bytes(moved.read_bytes())
        app.restart()
        assert "Связанные материалы" not in visible(lookup())
        other.unlink()
        app.restart()
        assert "Наблюдения" in step(app, lookup(), "🔗 Связанные материалы · 1").text
    assert root.read_bytes() == original


def test_namesakes_open_distinct_sections_with_matching_aliases(tmp_path: Path) -> None:
    record(
        tmp_path / "Опыты.md",
        "Слюда [[Сад/План#Состав|Грядка]] [[Город/План#Состав|Крыша]]",
    )
    record(tmp_path / "Сад/План.md", "Введение " * 450 + "\n\n## Состав\n\nПочва")
    record(tmp_path / "Город/План.md", "## Состав\n\nЧерепица")
    app = Scenario(tmp_path)
    page = step(app, search(app, "/search слюда")[0], "🔗 Связанные материалы · 2")
    first = step(app, page, "План · Грядка")
    assert "Почва" in first.text and "Черепица" not in first.text
    second = step(app, step(app, first, "Назад"), "План · Крыша")
    assert "Черепица" in second.text and "Почва" not in second.text


def test_task_receipt_and_independent_remaining_evidence(tmp_path: Path) -> None:
    project = record(tmp_path / "Проект.md", "Черчение", "type: project\n")
    app = Scenario(tmp_path)
    saved = app.message("/task Проверить [[Проект]]")
    app.restart()
    assert app.ids[id(app.messages[-1])] == app.ids[id(saved)]
    page = step(app, app.messages[-1], "🔗 Связанные материалы · 1")
    assert "ссылается на" in page.text
    (task,) = list((tmp_path / "Inbox").rglob("*.md"))
    task.write_text(
        task.read_text()
        .replace("[[Проект]]", "схему")
        .replace("type: task", f"type: task\nproject_ids: [{read(project)['id']}]")
    )
    stale = step(app, page, "Проект")
    assert "устарел" in stale.text
    updated = step(app, stale, "Обновить")
    assert "часть проекта" in updated.text and "ссылается на" not in updated.text


def test_selected_project_without_type_survives_move(tmp_path: Path) -> None:
    import asyncio

    from tests.integration.article_site import process
    from tests.integration.test_task_forwards import CHANNEL
    from tests.test_capture import incoming

    project = record(tmp_path / "03 Проекты" / "Сад.md", "# Мой сад\n\nТеплица")
    app = Scenario(tmp_path)
    app.feed(incoming(text="Рассада", forward_origin=CHANNEL))
    assert asyncio.run(process(app))
    app.click(app.messages[-1], "Связать с проектом")
    app.click(app.messages[-1], "Сад")
    app.restart()
    project.rename(tmp_path / "Весна.md")
    hit = search(app, "/search рассада")[0]
    page = step(app, hit, "🔗 Связанные материалы · 1")
    assert "Проекты" in page.text and "Мой сад · часть проекта" in page.text
    target = step(app, page, "Мой сад")
    assert "Теплица" in target.text
    assert "материал проекта" in step(app, target, "🔗 Связанные материалы · 1").text


def test_unresolved_edge_rechecks_new_and_competing_paths(tmp_path: Path) -> None:
    carrier = record(tmp_path / "Корень.md", "Рубин [[Вставка]]")
    before = carrier.read_bytes()
    app = Scenario(tmp_path)

    def lookup() -> SendMessage:
        return search(app, "/search Рубин")[0]

    assert "Связанные материалы" not in visible(lookup())
    record(tmp_path / "Цех/Вставка.md", "Шлифовка")
    assert "Связанные материалы · 1" in visible(lookup())
    app.restart()
    rival = record(tmp_path / "Дом/Вставка.md", "Сборка")
    assert "Связанные материалы" not in visible(lookup())
    app.restart()
    rival.unlink()
    assert "Связанные материалы · 1" in visible(lookup())
    assert carrier.read_bytes() == before
