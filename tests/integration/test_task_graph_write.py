from pathlib import Path

import psycopg
import pytest
from aiogram.methods import SendMessage

from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_search import record

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def press(app: Scenario, message: SendMessage, label: str) -> SendMessage:
    app.click(message, label)
    return app.messages[-1]


def settings(app: Scenario) -> SendMessage:
    return press(app, app.message("/settings", 200 + len(app.messages)), "Граф знаний")


def test_graph_mode_is_independent_and_requires_current_consent(tmp_path: Path) -> None:
    old = record(tmp_path / "Пример.md", "Старая заметка")
    before = old.read_bytes()
    app = Scenario(tmp_path)
    mode = settings(app)
    assert all(
        word in mode.text for word in ("Только чтение", "новых", "Например", "/review")
    )
    assert "Автоматически" in press(app, mode, "Автоматически").text
    app.restart()
    assert "Автоматически" in settings(app).text
    press(app, settings(app), "Только чтение")
    assert "устарело" in press(app, mode, "Автоматически").text
    assert "Только чтение" in settings(app).text and old.read_bytes() == before


def project_note(path: Path) -> Path:
    return record(
        path,
        "Турмалин. Проект Мастерская\n\n## Связи\nМой текст",
        "sb_projects: [Мастерская]\n",
    )


def enable(app: Scenario) -> None:
    press(app, settings(app), "Автоматически")


def test_only_new_unambiguous_mentions_are_recorded_once(tmp_path: Path) -> None:
    from tests.integration.test_task_article_plans import read
    from tests.integration.test_task_graph_navigation import step
    from tests.integration.test_task_search import search

    project = record(tmp_path / "Проекты/Эскиз.md", "# Мастерская", "type: project\n")
    old = project_note(tmp_path / "Архив.md")
    original = old.read_bytes()
    app = Scenario(tmp_path)
    assert old.read_bytes() == original
    enable(app)
    old = old.rename(tmp_path / "Переезд.md")
    old.write_text(
        old.read_text().replace("sb_projects:", "tags: [Красный]\nsb_projects:")
    )
    similar = record(
        tmp_path / "Рядом.md", "Турмалин. Проект Мастерская\n\n## Связи\nМой текст"
    )
    imported = project_note(tmp_path / "Ввоз.md")
    imported.write_text(
        imported.read_text().replace("sb_projects:", "source: import\nsb_projects:")
    )
    other = {p: p.read_bytes() for p in (old, similar, imported, project)}
    source = project_note(tmp_path / "Образец.md")
    source.write_bytes(b"\xef\xbb\xbf" + source.read_bytes().replace(b"\n", b"\r\n"))
    before = source.read_bytes()
    app.restart()
    added = source.read_bytes()
    assert added.startswith(before) and source.read_text().count("## Связи") == 2
    assert "упоминает [[Проекты/Эскиз]]" in source.read_text()
    assert all(
        t in source.read_text()
        for t in (str(read(project)["id"]), "auto", "sb_projects")
    )
    app.restart()
    assert source.read_bytes() == added and all(
        p.read_bytes() == v for p, v in other.items()
    )
    page = step(app, search(app, "/search Образец")[0], "🔗 Связанные материалы · 1")
    assert "упоминает" in page.text and "ссылка из" not in page.text
    why = step(app, step(app, page, "Мастерская"), "Почему связаны?")
    assert "автоматически" in why.text and "часть проекта" not in why.text
    old.write_text(old.read_text() + "\nНовый довод")
    app.restart()
    assert "[[Проекты/Эскиз]]" in old.read_text()
    pending = project_note(tmp_path / "Пауза.md")
    untouched = pending.read_bytes()
    press(app, settings(app), "Только чтение")
    app.restart()
    enable(app)
    app.restart()
    assert pending.read_bytes() == untouched


def manual(app: Scenario, first: str, second: str, link: str) -> SendMessage:
    from tests.integration.test_task_search import answer, search

    hit = search(app, "/search " + first)[0]
    prompt = press(app, hit, "Связать")
    app.feed(answer(app, prompt, second, 500 + len(app.messages)))
    types = press(app, app.messages[-1], second)
    return press(app, types, link)


def test_manual_reverse_link_restored_from_markdown(
    tmp_path: Path, database: psycopg.Connection[tuple[object, ...]]
) -> None:
    from shutil import copytree

    from tests.integration.test_task_graph_navigation import step
    from tests.integration.test_task_search import search

    folder = tmp_path / "server"
    first = record(folder / "Амулет.md", "Гранат")
    second = record(folder / "Брошь.md", "Подвеска")
    before = second.read_bytes()
    app = Scenario(folder)
    preview = manual(app, "Гранат", "Брошь", "Используется в")
    assert "Брошь → использует → Амулет" in preview.text
    assert "сохранена" in press(app, preview, "Принять").text
    saved = first.read_bytes()
    assert "используется в [[Брошь]]" in first.read_text()
    assert second.read_bytes() == before
    press(app, preview, "Принять")
    assert first.read_bytes() == saved
    copy = copytree(folder, tmp_path / "copy")
    database.execute("DROP DATABASE recovery")
    database.execute("CREATE DATABASE recovery")
    restored = Scenario(copy)
    page = step(
        restored, search(restored, "/search Подвеска")[0], "🔗 Связанные материалы · 1"
    )
    assert "Амулет · использует" in page.text
    reverse = step(
        restored, step(restored, page, "Амулет"), "🔗 Связанные материалы · 1"
    )
    assert "Брошь · используется в" in reverse.text
    assert (
        "сверк" in settings(restored).text
        and "Только чтение" in settings(restored).text
    )
    assert "Автоматически" not in visible(settings(restored))


def queue(app: Scenario) -> SendMessage:
    return press(app, app.message("/review", 300 + len(app.messages)), "Связи")


def history(app: Scenario) -> SendMessage:
    return press(app, queue(app), "История")


def test_undo_and_observed_deletion_survive_restart_and_later_edits(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_graph_navigation import step
    from tests.integration.test_task_search import search

    folder = tmp_path / "server"
    record(folder / "Мастерская.md", "Верстак", "type: project\n")
    app = Scenario(folder)
    enable(app)
    path = project_note(folder / "Камни.md")
    path.write_text(path.read_text() + "\n[[Мастерская]]")
    before = path.read_bytes()
    app.restart()
    assert "упоминает" in path.read_text()
    undo = history(app)
    path.write_text(path.read_text().replace("Мой текст", "Новый текст"))
    press(app, undo, "Отменить")
    assert path.read_bytes() == before.replace("Мой".encode(), "Новый".encode())
    app.restart()
    page = step(app, search(app, "/search Камни")[0], "🔗 Связанные материалы · 1")
    assert "ссылается на" in page.text and "упоминает" not in page.text
    another = project_note(folder / "Сплав.md")
    app.restart()
    line = next(
        s for s in another.read_text().splitlines() if s.startswith("- упоминает")
    )
    offline = tmp_path / "Сплав.md"
    offline.write_text(
        another.read_text()
        .replace(line + "\n", "")
        .replace("Мой текст", "Правка владельца")
    )
    another.write_bytes(offline.read_bytes())
    app.restart()
    another.write_text(another.read_text() + "\nФинальная версия")
    path.write_text(path.read_text() + "\nФинальная версия")
    app.restart()
    assert (
        "упоминает" not in path.read_text() and "упоминает" not in another.read_text()
    )
    assert "Правка владельца" in another.read_text()
    assert "Связанные материалы" not in visible(search(app, "/search Сплав")[0])


def test_review_only_decides_displayed_pairs_and_versions(tmp_path: Path) -> None:
    record(tmp_path / "Мастерская.md", "Верстак", "type: project\n")
    files = [project_note(tmp_path / f"Проба{i}.md") for i in range(1, 7)]
    app = Scenario(tmp_path)
    page = queue(app)
    assert "Проба1" in page.text and "Проба5" in page.text and "Проба6" not in page.text
    first = press(app, page, "1 · Проба1")
    assert "Подтверждённое упоминание" in first.text and "Турмалин" in first.text
    press(app, first, "Отклонить")
    files[0].write_text(files[0].read_text() + "   ")
    assert "Проба1" not in queue(app).text
    choice = press(app, queue(app), "1 · Проба2")
    preview = press(app, press(app, choice, "Исправить"), "Зависит от")
    press(app, preview, "Принять")
    assert "зависит от [[Мастерская]]" in files[1].read_text()
    next_one = press(app, queue(app), "1 · Проба3")
    press(app, next_one, "Принять")
    assert "упоминает [[Мастерская]]" in files[2].read_text()
    remaining = queue(app)
    files[4].write_text(files[4].read_text() + "\nДополнение")
    extra = project_note(tmp_path / "Ещё.md")
    result = press(app, remaining, "Принять группу")
    assert "2" in result.text and "устарел" in result.text
    assert [
        "[[Мастерская]]" in p.read_text() for p in (files[3], files[4], files[5], extra)
    ] == [True, False, True, False]
    press(app, queue(app), "Отклонить группу")
    app.restart()
    assert "нет предложений" in queue(app).text.lower()
    assert "упоминает" not in files[1].read_text()


def test_recover_atomic_write_and_keep_conflicting_offline_edit(tmp_path: Path) -> None:
    from tests.disk import fail_directory_sync
    from tests.integration.test_task_search import search

    folder = tmp_path / "server"
    record(folder / "Мастерская.md", "Верстак", "type: project\n")
    record(folder / "Завод.md", "Производство", "type: project\n")
    app = Scenario(folder)
    enable(app)
    path = project_note(folder / "Кварц.md")
    with fail_directory_sync(folder, OSError()):
        app.restart()
    exact = path.read_bytes()
    assert "упоминает [[Мастерская]]" in path.read_text()
    app.restart()
    undo = history(app)
    assert "Кварц" in undo.text and path.read_bytes() == exact
    copy = tmp_path / "Кварц.md"
    copy.write_text(path.read_text().replace("[[Мастерская]]", "[[Завод]]"))
    path.write_bytes(copy.read_bytes())
    conflict = press(app, undo, "Отменить")
    assert "изменена" in conflict.text
    app.restart()
    assert path.read_bytes() == copy.read_bytes()
    assert "Связанные материалы" not in visible(search(app, "/search Кварц")[0])
    path.write_text(path.read_text().replace("<!-- sb:relations -->", ""))
    app.restart()
    assert "Связанные материалы" not in visible(search(app, "/search Кварц")[0])
    path.write_text(copy.read_text().replace("[[Завод]]", "[[Нет файла]]"))
    app.restart()
    assert "Связанные материалы" not in visible(search(app, "/search Кварц")[0])
    assert "разбор" in queue(app).text.lower()
    assert "Завод" not in search(app, "/search Кварц")[0].text
    path.write_text(
        path.read_text().split("<!-- sb:relations -->")[0] + "\nНовая редакция"
    )
    app.restart()
    assert "[[" not in path.read_text()


def test_path_repair_requires_preview_and_safe_current_carrier(tmp_path: Path) -> None:
    from tests.integration.test_task_graph_navigation import step
    from tests.integration.test_task_search import search

    folder = tmp_path / "server"
    project = record(folder / "Мастерская.md", "Верстак", "type: project\n")
    app = Scenario(folder)
    enable(app)
    path = project_note(folder / "Агат.md")
    app.restart()
    original = path.read_bytes()
    project.rename(folder / "Цех.md")
    app.restart()
    page = step(app, search(app, "/search Агат")[0], "🔗 Связанные материалы · 1")
    assert "Цех" in page.text and original == path.read_bytes()
    fix = queue(app)
    assert "Мастерская" in fix.text and "Цех" in fix.text
    moved = path.rename(tmp_path / "Вне.md")
    path.symlink_to(moved)
    press(app, fix, "Исправить путь")
    assert moved.read_bytes() == original and path.is_symlink()
    path.unlink()
    moved.rename(path)
    path.chmod(0o400)
    press(app, queue(app), "Исправить путь")
    assert path.read_bytes() == original
    path.chmod(0o600)
    press(app, queue(app), "Исправить путь")
    # The address checksum changes with the link.
    assert path.read_bytes().rsplit(b" auto ", 1)[0] == original.rsplit(b" auto ", 1)[
        0
    ].replace("Мастерская]]".encode(), "Цех]]".encode())
    press(app, history(app), "Отменить")
    assert "[[" not in path.read_text()
    app.restart()
    assert "[[" not in path.read_text()


def test_link_from_opened_note_and_graph_card_rechecks_private_mode(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_graph_navigation import step
    from tests.integration.test_task_search import answer

    app = Scenario(tmp_path)
    record(tmp_path / "Лента.md", "Отделка")
    closed = record(tmp_path / "Закрыто.md", "Чертёж", "private: true\n")
    receipt = app.message("/note Рулон [[Лента]]")
    opened = press(app, receipt, "Открыть заметку")
    prompt = press(app, opened, "Связать")
    app.feed(answer(app, prompt, "Закрыто", 320))
    assert "Совпадений нет" in app.messages[-1].text
    page = step(app, opened, "🔗 Связанные материалы · 1")
    card = step(app, page, "Лента")
    assert "Связать" in visible(card)
    app.message("/private_on", 421)
    assert "устарело" in press(app, card, "Связать").text
    assert not closed.read_text().endswith("-->")


def test_restored_deletion_and_interrupted_third_version_stay_excluded(
    tmp_path: Path,
) -> None:
    from shutil import copytree

    from tests.disk import fail_directory_sync

    folder = tmp_path / "server"
    record(folder / "Мастерская.md", "Верстак", "type: project\n")
    app = Scenario(folder)
    enable(app)
    path = project_note(folder / "Агат.md")
    with fail_directory_sync(folder, OSError()):
        app.restart()
    assert "упоминает" in path.read_text()
    desktop = copytree(folder, tmp_path / "copy")
    other = Scenario(desktop)
    press(other, settings(other), "История сверена")
    enable(other)
    for client, p in ((app, path), (other, desktop / path.name)):
        p.write_text(p.read_text().split("<!-- sb:relations -->")[0] + "\nОфлайн")
        client.restart()
        assert "упоминает" not in p.read_text()
        assert "Агат → упоминает" not in queue(client).text


def test_two_articles_need_explicit_note_carrier_and_keep_both_originals(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_graph_navigation import step
    from tests.integration.test_task_search import answer, search

    first = record(
        tmp_path / "Опыт.md",
        "Редкий берилл",
        "type: article\nurl: https://example.invalid/a\n",
    )
    second = record(
        tmp_path / "Анализ.md",
        "Доказательство",
        "type: article\nurl: https://example.invalid/b\n",
    )
    host = record(tmp_path / "Встреча.md", "Моё заключение")
    originals = {p: p.read_bytes() for p in (first, second)}
    app = Scenario(tmp_path)
    prompt = manual(app, "берилл", "Анализ", "Продолжает")
    assert "отдельной заметки" in prompt.text
    app.feed(answer(app, prompt, "Встреча", 620))
    preview = press(app, app.messages[-1], "Встреча")
    assert "Опыт → продолжает → Анализ" in preview.text and "Встреча" in preview.text
    press(app, preview, "Принять")
    assert "[[Опыт]] продолжает [[Анализ]]" in host.read_text()
    assert all(p.read_bytes() == raw for p, raw in originals.items())
    app.restart()
    page = step(app, search(app, "/search берилл")[0], "🔗 Связанные материалы · 1")
    assert "Анализ · продолжает" in page.text
    assert "Связанные материалы" not in visible(search(app, "/search заключение")[0])
    host.write_text(host.read_text().replace("id:", "private: true\nid:"))
    app.restart()
    assert "Связанные материалы" not in visible(search(app, "/search берилл")[0])


def test_new_source_cannot_authorize_old_carrier(tmp_path: Path) -> None:
    card = record(tmp_path / "Проект.md", "План", "type: project\nsource: import\n")
    before = card.read_bytes()
    app = Scenario(tmp_path)
    enable(app)
    record(tmp_path / "Статья.md", "Работа", "type: article\nsb_projects: [Проект]\n")
    app.restart()
    assert card.read_bytes() == before
    press(app, press(app, queue(app), "1 · Статья"), "Принять")
    assert "[[Статья]]" in card.read_text()


def test_group_approval_keeps_all_links_on_same_card(tmp_path: Path) -> None:
    card = record(tmp_path / "Проект.md", "План", "type: project\n")
    for title in ("А", "Б"):
        record(
            tmp_path / f"{title}.md", "Работа", "type: article\nsb_projects: [Проект]\n"
        )
    app = Scenario(tmp_path)
    page = queue(app)
    assert "Сохранено связей — 2" in press(app, page, "Принять группу").text
    assert all(card.read_text().count(f"[[{name}]]") == 1 for name in ("А", "Б"))
