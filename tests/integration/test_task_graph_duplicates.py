from pathlib import Path

import pytest
from aiogram.methods import SendMessage

from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_graph_write import press
from tests.integration.test_task_search import record

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def duplicates(app: Scenario) -> SendMessage:
    return press(app, app.message("/review", 700 + len(app.messages)), "Дубликаты")


def test_groups_evidence_and_dismissal(tmp_path: Path) -> None:
    record(tmp_path / "А.md", "# Тема\n\nТекст опыта")
    record(tmp_path / "Б.md", "# Тема\r\n\r\nТекст опыта")
    record(tmp_path / "Шум.md", "# Тема\n\nСлучайная строка")
    record(tmp_path / "В.md", "Рецензия https://example.org/shared")
    other = record(tmp_path / "Г.md", "Вопрос https://example.org/shared")
    record(
        tmp_path / "Д.md",
        "Выбираю базу данных для хранения документов дома",
        "type: forward\n",
    )
    record(
        tmp_path / "Е.md",
        "Выбираю базу данных для хранения документов офиса",
        "type: forward\n",
    )
    saved = {p: p.read_bytes() for p in tmp_path.glob("*.md")}
    app = Scenario(tmp_path)
    page = duplicates(app)
    assert all(
        t in page.text for t in ("Точная копия", "Один источник", "Близкий смысл")
    )
    assert visible(page).count("Сравнить") == 3
    comparison = press(app, page, "Сравнить · В + Г")
    assert all(
        t in comparison.text for t in ("Рецензия", "Вопрос", "example.org/shared")
    )
    press(app, comparison, "Оставить оба")
    app.restart()
    assert "Один источник" not in duplicates(app).text
    assert all(p.read_bytes() == raw for p, raw in saved.items())
    other.write_text(other.read_text() + "  ")
    assert "Один источник" not in duplicates(app).text
    other.write_text(other.read_text() + "Второй вопрос")
    assert "Один источник" in duplicates(app).text


def preview(app: Scenario, name: str = "А") -> SendMessage:
    choice = press(app, press(app, duplicates(app), "Сравнить"), "Объединить")
    return press(app, choice, "Основная · " + name)


def notes(vault: Path) -> tuple[Path, Path, Path]:
    a = record(
        vault / "А.md", "Рецензия https://example.org/shared", "created: 2026-02-01\n"
    )
    b = record(
        vault / "Б.md",
        "Вопрос https://example.org/shared",
        "created: 2026-02-02\ntags: [бирюза]\n",
    )
    c = record(vault / "В.md", "Ссылка [[Б|опыт]] и `[[Б]]`")
    return a, b, c


def test_preview_confirmation_and_history(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    a, b, c = notes(vault)
    saved = {p: p.read_bytes() for p in (a, b, c)}
    app = Scenario(vault)
    plan = preview(app)
    assert all(
        t in plan.text
        for t in (
            "Рецензия",
            "Вопрос",
            "бирюза",
            "2026-02-01",
            "2026-02-02",
            "В.md",
            "[[А|опыт]]",
            "90 дней",
        )
    )
    press(app, plan, "Отмена")
    assert "устарело" in press(app, plan, "Подтвердить объединение").text
    assert all(p.read_bytes() == raw for p, raw in saved.items())
    plan = preview(app)
    result = press(app, plan, "Подтвердить объединение")
    assert "Объединено" in result.text
    assert not b.exists() and "Рецензия" in a.read_text() and "Вопрос" in a.read_text()
    assert c.read_text().endswith("Ссылка [[А|опыт]] и `[[Б]]`")
    app.restart()
    found = app.message("/search Вопрос", 12)
    assert "Найдена заметка" in found.text and "А · 01.02.2026" in found.text
    assert "Объединено" in press(app, plan, "Подтвердить объединение").text
    undo = press(app, duplicates(app), "История")
    assert "А.md" in undo.text
    assert "Оригиналы восстановлены" in press(app, undo, "Отменить").text
    assert all(p.read_bytes() == raw for p, raw in saved.items())


def test_stale_preview_and_unavailable_targets(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    a, b, c = notes(vault)
    app = Scenario(vault)
    saved = {p: p.read_bytes() for p in (a, b, c)}
    for changed in ("Ссылка [[Б|обновлено]]", "Ссылка [[Б]]\n\nТекст"):
        plan = preview(app)
        c.write_text(c.read_text().split("Ссылка")[0] + changed)
        assert "новый предпросмотр" in press(app, plan, "Подтвердить объединение").text
        assert changed in c.read_text()
    c.write_bytes(saved[c])
    plan = preview(app)
    copy = vault / "Копия.md"
    copy.write_bytes(saved[b])
    assert "конфликт UUID" in press(app, plan, "Подтвердить объединение").text
    copy.unlink()
    c.write_text(c.read_text().replace("id:", "private: true\nid:"))
    assert "приватности" in preview(app).text
    c.write_bytes(saved[c])
    assert all(p.read_bytes() == raw for p, raw in saved.items())


def test_undo_keeps_unrelated_edits_and_rejects_collisions(tmp_path: Path) -> None:
    from datetime import timedelta

    vault = tmp_path / "server"
    a, b, c = notes(vault)
    app = Scenario(vault)
    saved = {p: p.read_bytes() for p in (a, b, c)}
    merged = press(app, preview(app), "Подтвердить объединение")
    assert "04.01.2027" in merged.text
    original = a.read_text()
    a.write_text(original.replace("Вопрос", "Уточнение"))
    conflict = press(app, merged, "Отменить")
    assert all(x in conflict.text for x in ("Вопрос", "Уточнение", "измен"))
    assert "Уточнение" in a.read_text() and not b.exists()
    a.write_text(original + "\n\nОставить")
    b.write_text("Занято")
    assert "занят" in press(app, merged, "Отменить").text and b.read_text() == "Занято"
    b.unlink()
    dep = record(vault / "Другой.md", "Позже [[А]]")
    assert "зависим" in press(app, merged, "Отменить").text
    dep.unlink()
    c.write_text(c.read_text() + "\n\nОтдельное")
    app.now += timedelta(days=90, seconds=-1)
    assert "восстановлены" in press(app, merged, "Отменить").text
    assert (
        a.read_bytes() == saved[a] + "\n\nОставить".encode()
        and b.read_bytes() == saved[b]
    )
    assert c.read_bytes() == saved[c] + "\n\nОтдельное".encode()


def test_expiry_and_damaged_archive_never_replace_files(tmp_path: Path) -> None:
    from datetime import timedelta

    vault = tmp_path / "server"
    a, b, c = notes(vault)
    app = Scenario(vault)
    result = press(app, preview(app), "Подтвердить объединение")
    installed = (a.read_bytes(), c.read_bytes())
    (archive,) = (tmp_path / ".second-brain-merges").iterdir()
    archive.write_bytes(b"damaged")
    assert "Архив повреждён" in press(app, result, "Отменить").text
    app.now += timedelta(days=90)
    assert "90 дней" in press(app, result, "Отменить").text
    assert (a.read_bytes(), c.read_bytes()) == installed and not b.exists()


def test_article_task_keeps_its_url_and_one_schedule(tmp_path: Path) -> None:
    import asyncio

    from tests.integration.article_site import download, process, response
    from tests.integration.test_task_article_plans import linked_plan, read
    from tests.integration.test_task_matches import COPY

    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault)
    app.sent = app.now
    first = "http://example.test/a?utm_source=first"
    second = "http://example.test/a?utm_source=second"
    app.message("/settings вечером 20:00", 1)
    choice = linked_plan(
        app,
        second
        + "\nМоя мысль — такой подход пригодится для проекта\nПрочитать завтра вечером",
    )
    assert "Сохранить статью и задачу" in visible(choice)
    app.click(choice, "Сохранить статью и задачу")
    download(app, lambda _: response("<article><h1>Вторая</h1>Первый довод</article>"))
    app.message(first, 4)
    assert asyncio.run(process(app))
    app.click(app.messages[-1], COPY)
    download(app, lambda _: response("<article><h1>Главная</h1>Второй довод</article>"))
    (task,) = (vault / "04 Задачи").glob("*.md")
    articles = {read(p)["url"]: p for p in (vault / "02 Материалы/Статьи").glob("*.md")}
    a, b = articles[first], articles[second]
    orig_id = read(task)["source_id"]
    plan = preview(app, "Главная")
    page = plan
    report = page.text
    while "Дальше" in visible(page):
        page = press(app, page, "Дальше")
        report += page.text
    assert all(x in report for x in ("Моя мысль", first, second, task.name)), report
    merged = press(app, plan, "Подтвердить объединение")
    assert "Объединено" in merged.text
    assert read(a)["url"] == first and read(task)["source_id"] == read(a)["id"]
    assert a.stem in str(read(task)["source_link"]) and not b.exists()
    app.restart()
    from datetime import timedelta

    app.now += timedelta(days=1)
    card = app.open_task(app.message("/tasks", 7))
    assert second in card.text and first not in card.text
    app.reschedule(card, "На завтра")
    due = read(task)["due"]
    assert due == "2026-10-08T20:00"
    assert "восстановлены" in press(app, merged, "Отменить").text
    assert read(task)["due"] == due and read(task)["source_id"] == orig_id
    app.restart()
    assert len(app.tick(str(due) + "+03:00", workers=2)) == 1
    assert not app.tick(str(due) + "+03:00")


def test_repeated_alternate_url_finds_merged_article_and_updates_primary(
    tmp_path: Path,
) -> None:
    import asyncio

    from tests.integration.article_site import download, process, response
    from tests.integration.test_task_article_plans import read
    from tests.integration.test_task_matches import COPY
    from tests.integration.test_task_versions import CHECK, SAVE

    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault)
    first = "http://example.test/a"
    second = "http://example.test/b"
    same = response("<article><h1>Планета</h1>Уникальная запись</article>")
    app.message(first)
    download(app, lambda _: same)
    (a,) = vault.rglob("*.md")
    app.message(second, 3)
    download(app, lambda _: same)
    app.click(app.messages[-1], COPY)
    download(app, lambda _: same)
    (b,) = set(vault.rglob("*.md")) - {a}
    b.write_text(b.read_text() + "\n\n## Мой комментарий\n\nВажный фрагмент")
    # Equivalent pages have equal headings. Select by unambiguous Vault path.
    choice = press(app, press(app, duplicates(app), "Сравнить"), "Объединить")
    plan = press(app, choice, "Основная · " + str(a.relative_to(vault)))
    assert "Объединено" in press(app, plan, "Подтвердить объединение").text
    app.message(second, 5)
    assert asyncio.run(process(app))
    assert first in app.messages[-1].text and second in app.messages[-1].text
    app.message(first, 6)
    assert asyncio.run(process(app))
    app.click(app.messages[-1], CHECK)
    download(app, lambda _: response("<article><h1>Земля</h1>Обновление</article>"))
    app.click(app.messages[-1], SAVE)
    assert read(a)["version"] == 2 and read(a)["url"] == first
    assert "Важный фрагмент" in a.read_text() and "Обновление" in a.read_text()


def test_forward_attachment_must_be_verified_and_restorable(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    a = record(
        vault / "Папка/А.md",
        "Выбираю базу данных для хранения документов дома",
        "type: forward\ncomment: Мой\n",
    )
    b = record(
        vault / "Б.md",
        "Выбираю базу данных для хранения документов офиса\n\n![[Снимок.png]]\n![Фото](Копия.jpg)",
        "type: forward\ncomment: Второй\n",
    )
    app = Scenario(vault)
    saved = {p: p.read_bytes() for p in (a, b)}
    # Use a common post id even if file names reduce word overlap.
    for p in (a, b):
        p.write_text(
            p.read_text().replace("type:", "publication_ids: ['100:42']\ntype:")
        )
        saved[p] = p.read_bytes()
    picture = vault / "Снимок.png"
    other = vault / "Копия.jpg"
    picture.write_bytes(b"synthetic-image")
    assert "вложен" in preview(app).text
    other.write_bytes(b"synthetic-copy")
    plan = preview(app)
    assert "Снимок.png" in plan.text and "Копия.jpg" in plan.text
    picture.write_bytes(b"edited")
    assert "новый предпросмотр" in press(app, plan, "Подтвердить объединение").text
    assert all(p.read_bytes() == raw for p, raw in saved.items())
    picture.write_bytes(b"synthetic-image")
    merged = press(app, preview(app), "Подтвердить объединение")
    assert "Объединено" in merged.text
    assert (
        "Снимок.png" in a.read_text()
        and "../" in a.read_text()
        and "Второй" in a.read_text()
    )
    picture.unlink()
    assert "восстановлены" in press(app, merged, "Отменить").text
    assert all(p.read_bytes() == raw for p, raw in saved.items())
    assert (
        picture.read_bytes() == b"synthetic-image"
        and other.read_bytes() == b"synthetic-copy"
    )


def test_card_merge_rewrites_managed_links_and_projects(tmp_path: Path) -> None:
    from shutil import copytree

    from tests.integration.test_task_article_plans import read
    from tests.integration.test_task_graph_navigation import step
    from tests.integration.test_task_graph_write import manual
    from tests.integration.test_task_search import search

    vault = tmp_path / "server"
    a = record(vault / "Мастерская.md", "Мебель", "type: project\naliases: [Студия]\n")
    b = record(vault / "Цех.md", "Корпуса", "type: project\naliases: [Сборка]\n")
    first = record(vault / "Шпон.md", "Фанера")
    second = record(
        vault / "План.md",
        "Расчёты",
        f'project_ids: ["{read(b)["id"]}"]\nprojects: ["[[Цех]]"]\n',
    )
    app = Scenario(vault)
    press(app, manual(app, "Фанера", "Цех", "Использует"), "Принять")
    press(app, manual(app, "Корпуса", "Шпон", "Зависит от"), "Принять")
    saved = {p: p.read_bytes() for p in (a, b, first, second)}
    select = press(app, duplicates(app), "Выбрать пару")
    compare = press(app, press(app, select, "Мастерская"), "Цех")
    plan = press(app, press(app, compare, "Объединить"), "Основная · Мастерская")
    merged = press(app, plan, "Подтвердить объединение")
    assert "Объединено" in merged.text
    assert read(a)["aliases"] == ["Студия", "Сборка", "Цех"]
    assert "зависит от [[Шпон]]" in a.read_text()
    assert "использует [[Мастерская]]" in first.read_text()
    assert read(second)["project_ids"] == [read(a)["id"]]
    restored = Scenario(copytree(vault, tmp_path / "copy"))
    page = step(
        restored, search(restored, "/search Фанера")[0], "🔗 Связанные материалы · 1"
    )
    assert "Мастерская" in page.text and "использует" in page.text
    app.restart()
    assert "восстановлены" in press(app, merged, "Отменить").text
    assert all(p.read_bytes() == raw for p, raw in saved.items())


@pytest.mark.parametrize(
    "target", ["А", "Б", "В"], ids=["primary", "secondary", "incoming"]
)
def test_restart_after_each_visible_replacement(tmp_path: Path, target: str) -> None:
    from tests.disk import fail_directory_sync

    vault = tmp_path / "server"
    a, b, c = notes(vault)
    for p in (a, b, c):
        (vault / p.stem).mkdir()
        p.rename(vault / p.stem / p.name)
    a, b, c = (vault / p.stem / p.name for p in (a, b, c))
    saved = {p: p.read_bytes() for p in (a, b, c)}
    app = Scenario(vault)
    plan = preview(app)
    with fail_directory_sync(vault / target, OSError()):
        interrupted = press(app, plan, "Подтвердить объединение")
    assert "приостановлена" in interrupted.text and "Объединено" not in interrupted.text
    app.restart()
    history = press(app, duplicates(app), "История")
    result = press(app, history, "Продолжить")
    assert "Объединено" in result.text
    assert (
        a.read_text().count("## Объединение") == 1
        and "[[А/А|опыт]]" in c.read_text()
        and not b.exists()
    )
    assert "Объединено" in press(app, plan, "Подтвердить объединение").text
    with fail_directory_sync(vault / target, OSError()):
        stopped = press(app, result, "Отменить")
    assert "приостановлена" in stopped.text
    app.restart()
    assert "восстановлены" in press(app, result, "Отменить").text
    assert all(p.read_bytes() == raw for p, raw in saved.items())


def test_interrupted_merge_never_overwrites_a_third_version(tmp_path: Path) -> None:
    from tests.disk import fail_directory_sync

    vault = tmp_path / "server"
    a, b, c = notes(vault)
    app = Scenario(vault)
    plan = preview(app)
    with fail_directory_sync(vault, OSError()):
        press(app, plan, "Подтвердить объединение")
    installed = a.read_text()
    assert "Объединение" in installed
    a.write_text(installed + "\nПравка")
    app.restart()
    stopped = press(app, plan, "Подтвердить объединение")
    assert "приостановлена" in stopped.text and a.read_text().endswith("Правка")
    assert b.exists() and "[[Б|опыт]]" in c.read_text()
    assert "Вернуть оригиналы" in visible(stopped)
    assert "восстановлены" in press(app, stopped, "Вернуть оригиналы").text
    assert "Объединение" not in a.read_text() and a.read_text().endswith("Правка")
    assert "восстановлены" in press(app, plan, "Подтвердить объединение").text


def test_archive_requires_a_private_absolute_path_outside_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "server"
    a, b, c = notes(vault)
    saved = {p: p.read_bytes() for p in (a, b, c)}
    app = Scenario(vault)
    plan = preview(app)
    assert "04.01.2027" in plan.text
    shortcut = tmp_path / "alias"
    shortcut.symlink_to(vault)
    for folder in (
        vault / "copies",
        shortcut / "copies",
        Path("relative"),
        tmp_path / "other" / ".." / "server" / "copies",
    ):
        monkeypatch.setenv("GRAPH_ARCHIVE_DIR", str(folder))
        assert "архив" in press(app, plan, "Подтвердить объединение").text
        assert (
            all(p.read_bytes() == raw for p, raw in saved.items())
            and not (vault / "copies").exists()
        )
    storage = tmp_path / "safe"
    monkeypatch.setenv("GRAPH_ARCHIVE_DIR", str(storage))
    merged = press(app, plan, "Подтвердить объединение")
    assert storage.stat().st_mode & 0o077 == 0
    app.restart()
    assert "восстановлены" in press(app, merged, "Отменить").text


def test_unindexed_references_and_reused_identity_prevent_merge(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    a, b, c = notes(vault)
    saved = {p: p.read_bytes() for p in (a, b, c)}
    app = Scenario(vault)
    plan = preview(app)
    hidden = record(vault / "Черновики/Копия.md", "Ссылка [[Б]]")
    assert "ссылк" in press(app, plan, "Подтвердить объединение").text
    hidden.write_bytes(saved[b])
    assert "UUID" in press(app, plan, "Подтвердить объединение").text
    assert all(p.read_bytes() == raw for p, raw in saved.items())


def test_preserve_project_membership_and_refuse_changed_owner_sources(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_article_plans import read

    vault = tmp_path / "server"
    a, b, c = notes(vault)
    project = record(vault / "Проект.md", "Расчёты", "type: project\n")
    b.write_text(
        b.read_text().replace(
            "tags:",
            f'projects: ["[[Проект]]"]\nproject_ids: ["{read(project)["id"]}"]\ntags:',
        )
    )
    app = Scenario(vault)
    old = b.read_bytes()
    plan = preview(app)
    project.rename(vault / "Другое.md")
    assert "ссылк" in press(app, plan, "Подтвердить объединение").text
    (vault / "Другое.md").rename(project)
    result = press(app, preview(app), "Подтвердить объединение")
    assert "Объединено" in result.text
    assert read(a)["project_ids"] == [read(project)["id"]] and read(a)["projects"] == [
        "[[Проект]]"
    ]
    assert c.read_text().endswith("Ссылка [[А|опыт]] и `[[Б]]`")
    press(app, result, "Отменить")
    assert b.read_bytes() == old and "project_ids" not in read(a)


def test_undo_rechecks_original_folder_access_and_changed_incoming_paths(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "server"
    a, b, c = notes(vault)
    folder = vault / "Копии"
    folder.mkdir()
    b = b.rename(folder / b.name)
    app = Scenario(vault)
    plan = preview(app)
    merged = press(app, plan, "Подтвердить объединение")
    installed = (a.read_bytes(), c.read_bytes())
    marker = folder / ".private"
    marker.touch()
    assert "приватност" in press(app, merged, "Отменить").text
    assert not b.exists() and installed == (a.read_bytes(), c.read_bytes())
    marker.unlink()
    assert "восстановлены" in press(app, merged, "Отменить").text
    assert b.exists()


def test_changed_secondary_relation_is_never_silently_removed(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    a, b, c = notes(vault)
    b.write_text(
        b.read_text()
        + "\n\n<!-- sb:relations -->\n## Связи\nМоя запись без закрывающего маркера"
    )
    app = Scenario(vault)
    assert "блок" in preview(app).text
    assert (
        "Моя запись" in b.read_text()
        and "Рецензия" in a.read_text()
        and "[[Б|опыт]]" in c.read_text()
    )


def test_merge_preserves_explicit_privacy(tmp_path: Path) -> None:
    from tests.integration.test_task_article_plans import read

    vault = tmp_path / "server"
    a, b, _ = notes(vault)
    (vault / ".private").touch()
    b.write_text(b.read_text().replace("id:", "private: true\nid:"))
    app = Scenario(vault)
    app.message("/private_on", 10)
    result = press(app, preview(app), "Подтвердить объединение")
    assert "Объединено" in result.text
    assert read(a).get("private") is True
    assert "восстановлены" in press(app, result, "Отменить").text
    assert "private" not in read(a) and read(b)["private"] is True


def test_forgotten_origin_survives_nested_merges(tmp_path: Path) -> None:
    from tests.integration.test_task_chat import ChatWire

    vault = tmp_path / "server"
    record(vault / "А.md", "Рецензия https://example.org/shared")
    record(
        vault / "Б.md", "Для мастерской я выбрал PostgreSQL. https://example.org/shared"
    )
    wire = ChatWire()
    app = Scenario(vault, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    press(app, app.message("Забудь всё про мастерскую", 2), "Исключить выбранные")
    question = "/ask Посоветуй решение для мастерской"
    app.message(question, 3)
    baseline = wire.payload()
    app.message("/new", 4)
    assert "Объединено" in press(app, preview(app), "Подтвердить объединение").text
    record(vault / "В.md", "Описание https://example.org/shared")
    assert "Объединено" in press(app, preview(app, "В"), "Подтвердить объединение").text
    app.restart()
    assert "PostgreSQL" in app.message("/search мастерской", 5).text
    app.message(question, 6)
    assert len(wire.bodies) == 2 and wire.payload() == baseline
    assert "PostgreSQL" not in str(wire.bodies)


@pytest.mark.parametrize(
    "extra", ["", "\n\n```sql\nSELECT 1"], ids=["plain", "open_fence"]
)
def test_merge_keeps_article_authorship(tmp_path: Path, extra: str) -> None:
    from tests.integration.test_task_chat import ChatWire

    vault = tmp_path / "server"
    for name, body in (
        ("А", "Введение"),
        ("Б", "## Мой комментарий\n\nВыбрал SQLite потому что интересно."),
    ):
        record(
            vault / f"{name}.md",
            body
            + "\n\n## Мой комментарий\n\n"
            + ("Отзыв" + extra if name == "А" else "Рекомендация"),
            f"type: article\nurl: https://example.org/shared\nsource_length: {len(body)}\n",
        )
    wire = ChatWire()
    app = Scenario(vault, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    assert "Объединено" in press(app, preview(app), "Подтвердить объединение").text
    app.restart()
    app.message("/ask Посоветуй альтернативу SQLite", 2)
    assert [
        s["author"] for s in wire.payload()["sources"] if "SQLite" in s["text"]
    ] == ["источник"]
    assert "SQLite" not in app.message("/search SQLite", 3).text
    assert "Рекомендация" in app.message("/search Рекомендация", 4).text


def test_restart_after_task_sync_adopts_installed_file(tmp_path: Path) -> None:
    from tests.disk import fail_directory_sync

    vault = tmp_path / "server"
    notes(vault)
    app = Scenario(vault)
    app.message("/task Проверить [[Б]]", 1)
    (task,) = (vault / "Inbox").rglob("*.md")
    original = task.read_bytes()
    plan = preview(app)
    with fail_directory_sync(task.parent, OSError()):
        interrupted = press(app, plan, "Подтвердить объединение")
    assert "приостановлена" in interrupted.text and "[[А]]" in task.read_text()
    app.restart()
    app.tick("2026-10-06T15:00:00+03:00")
    app.tick("2026-10-06T15:01:00+03:00")
    result = press(app, press(app, duplicates(app), "История"), "Продолжить")
    assert "Объединено" in result.text
    assert "восстановлены" in press(app, result, "Отменить").text
    assert task.read_bytes() == original


def test_merge_redirects_embeds_and_markdown_paths(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    _, _, c = notes(vault)
    incoming = record(
        vault / "Папка/Обзор.md",
        '[пример](../Б.md#Детали "Название") ![[Б#Схема]] `![[Б]]`',
    )
    before = incoming.read_bytes()
    app = Scenario(vault)
    plan = preview(app)
    assert "Обзор.md" in plan.text
    result = press(app, plan, "Подтвердить объединение")
    assert "Объединено" in result.text
    assert incoming.read_text().endswith(
        '[пример](../А.md#Детали "Название") ![[А#Схема]] `![[Б]]`'
    )
    assert "[[А|опыт]]" in c.read_text()
    extra = record(vault / "Ещё.md", "[другое](А.md)")
    assert "зависим" in press(app, result, "Отменить").text
    extra.unlink()
    assert "восстановлены" in press(app, result, "Отменить").text
    assert incoming.read_bytes() == before


def test_merge_honors_previous_binding(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    a, b, c = notes(vault)
    app = Scenario(vault)
    original = c.read_bytes()
    moved = b.rename(vault / "Новое.md")
    record(b, "Подмена")
    app.restart()
    assert "Проверьте ссылку" in preview(app).text
    assert a.exists() and moved.exists() and b.exists() and c.read_bytes() == original
    b.unlink()
    app.restart()
    assert "Проверьте ссылку" in preview(app).text
    c.write_text(c.read_text().replace("[[Б|", "[[Новое|"))
    corrected = c.read_bytes()
    result = press(app, preview(app), "Подтвердить объединение")
    assert "Объединено" in result.text
    assert c.read_text().endswith("Ссылка [[А|опыт]] и `[[Б]]`")
    assert (
        "восстановлены" in press(app, result, "Отменить").text
        and c.read_bytes() == corrected
    )


def test_identity_conflicts_have_separate_paths(tmp_path: Path) -> None:
    a = record(tmp_path / "Проекты/Один.md", "Схема")
    b = record(tmp_path / "Архивы/Другой.md", "Иной")
    b.write_bytes(a.read_bytes())
    app = Scenario(tmp_path)
    page = duplicates(app)
    assert "Конфликт UUID" in page.text and "Сравнить" not in visible(page)
    assert all(str(p.relative_to(tmp_path)) in page.text for p in (a, b))
    assert "Конфликт UUID" in app.message("/search Схема", 14).text
    marker = b.parent / ".private"
    marker.touch()
    assert "Другой.md" not in duplicates(app).text
    app.message("/private_on", 15)
    assert "Другой.md" in duplicates(app).text
    b.unlink()
    assert "Конфликт UUID" not in duplicates(app).text


def test_merge_redirects_markdown_parentheses_and_title(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    record(vault / "А.md", "Рецензия https://example.org/shared")
    record(vault / "Б (2).md", "Вопрос https://example.org/shared")
    raw = '[пример](Б%20(2).md) [ещё](Б%20(2).md "описание")'
    incoming = record(vault / "Обзор.md", raw)
    before = incoming.read_bytes()
    app = Scenario(vault)
    result = press(app, preview(app), "Подтвердить объединение")
    assert "Объединено" in result.text
    assert incoming.read_text().endswith('[пример](А.md) [ещё](А.md "описание")')
    assert "восстановлены" in press(app, result, "Отменить").text
    assert incoming.read_bytes() == before
