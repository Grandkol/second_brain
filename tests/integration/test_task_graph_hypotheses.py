from pathlib import Path
from shutil import copy2, copytree

import psycopg
import pytest
from aiogram.methods import SendMessage

from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_chat import ChatWire
from tests.integration.test_task_graph_write import enable, press, queue
from tests.integration.test_task_search import record, search

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def hypotheses(app: Scenario) -> SendMessage:
    return press(app, queue(app), "Гипотезы")


def test_option_then_choice_is_a_local_hypothesis(tmp_path: Path) -> None:
    wire = ChatWire()
    app = Scenario(tmp_path, provider=wire.provider())
    enable(app)
    first = "2026-01-03 Для мастерской рассматривал SQLite."
    second = "2026-03-07 Для мастерской выбрал PostgreSQL."
    option = record(tmp_path / "Набросок.md", first, "created: 2026-04-04\n")
    choice = record(tmp_path / "Итог.md", second, "created: 2026-03-08\n")
    before = [p.read_bytes() for p in (option, choice)]
    cost = app.message("/budget", 20).text
    start = len(app.messages)
    app.restart()
    page = hypotheses(app)
    assert len(app.messages) == start + 3
    assert page.text.index(first) < page.text.index(second)
    assert all(
        t in page.text
        for t in (
            "Гипотеза",
            "Вариант",
            "Решение",
            "Набросок",
            "Итог",
            "Событие 03.01.2026",
            "Запись 04.04.2026",
            "Событие 07.03.2026",
            "Запись 08.03.2026",
        )
    )
    assert not any(
        t in visible(page).lower() for t in ("причин", "из-за", "противореч", "замен")
    )
    assert "Связанные материалы" not in visible(search(app, "/search Набросок")[0])
    assert [p.read_bytes() for p in (option, choice)] == before
    assert not wire.bodies and app.message("/budget", 21).text == cost


def neighbors(app: Scenario, name: str) -> SendMessage:
    from tests.integration.test_task_graph_navigation import step

    return step(app, search(app, "/search " + name)[0], "🔗 Связанные материалы · 1")


def test_only_explicit_replacement_points_to_the_earlier_decision(
    tmp_path: Path,
    database: psycopg.Connection[tuple[object, ...]],
) -> None:
    vault = tmp_path / "Vault"
    old = record(vault / "Эскиз.md", "2026-01-03 Для мастерской выбрал SQLite.")
    new = record(vault / "Переход.md", "2026-03-07 Для мастерской выбрал PostgreSQL.")
    original = old.read_bytes()
    app = Scenario(vault)
    assert "Нет гипотез" in hypotheses(app).text
    new.write_text(new.read_text().replace("выбрал", "заменил SQLite на"))
    page = hypotheses(app)
    assert "Переход → заменяет решение → Эскиз" in page.text
    assert "2026-03-07 Для мастерской заменил SQLite на PostgreSQL." in page.text
    assert "2026-01-03 Для мастерской выбрал SQLite." in page.text
    assert "сохранена" in press(app, page, "Принять").text
    assert new.read_text().count("заменяет решение [[Эскиз]]") == 1
    assert old.read_bytes() == original
    app.restart()
    assert "Нет гипотез" in hypotheses(app).text
    assert "заменяет решение" in neighbors(app, "Переход").text
    assert "решение заменено в" in neighbors(app, "Эскиз").text
    copy = copytree(vault, tmp_path / "Restored")
    database.execute("DROP DATABASE recovery")
    database.execute("CREATE DATABASE recovery")
    restored = Scenario(copy)
    assert "решение заменено в" in neighbors(restored, "Эскиз").text
    assert "Нет гипотез" in hypotheses(restored).text


def test_conflict_requires_same_day_object_property_and_context(tmp_path: Path) -> None:
    record(tmp_path / "Эталон.md", "2026-03-07 Для мастерской основной порт API — 443.")
    record(
        tmp_path / "Прочее.md",
        """2026-03-08 Для мастерской основной порт API — 80.
2026-03-07 Для мастерской основной порт сайта — 80.
2026-03-07 Для цеха основной порт API — 80.
2026-03-07 Для мастерской резервный порт API — 80.
2026-03-07 Для мастерской основной порт API — 0443.
2026-02-31 Для мастерской основной порт API — 80.
Для мастерской основной порт API — 80.
```
2026-03-07 Для мастерской основной порт API — 80.
```""",
        "created: 2026-03-07\n",
    )
    record(
        tmp_path / "Проект.md",
        "2026-03-07 Для мастерской основной порт API — 80.",
        "projects: ['[[Другой]]']\n",
    )
    app = Scenario(tmp_path)
    assert "Нет гипотез" in hypotheses(app).text
    record(tmp_path / "Спор.md", "2026-03-07 Для мастерской основной порт API — 80.")
    page = hypotheses(app)
    assert "Возможное противоречие" in page.text
    assert "Эталон" in page.text and "Спор" in page.text
    assert "порт API — 443." in page.text and "порт API — 80." in page.text
    assert "истин" in press(app, page, "Принять").text
    assert "противоречит" in neighbors(app, "Эталон").text
    assert "противоречит" in neighbors(app, "Спор").text
    assert (
        sum(p.read_text().count("противоречит [[") for p in tmp_path.glob("*.md")) == 1
    )


def test_both_quotes_must_remain_available_until_confirmation(tmp_path: Path) -> None:
    vault = tmp_path / "Vault"
    first = record(
        vault / "Данные.md", "2026-03-07 Для мастерской API поддерживает TLS."
    )
    second = record(
        vault / "Журнал/Отчёт.md", "2026-03-07 Для мастерской API не поддерживает TLS."
    )
    app = Scenario(vault)
    page = hypotheses(app)
    assert "Возможное противоречие" in page.text and "не поддерживает TLS." in page.text
    before = [p.read_bytes() for p in (first, second)]
    marker = second.parent / ".private"
    marker.touch()
    assert "устарело" in press(app, page, "Принять").text
    assert "Нет гипотез" in hypotheses(app).text
    assert [p.read_bytes() for p in (first, second)] == before
    marker.unlink()
    page = hypotheses(app)
    first.unlink()
    assert "устарело" in press(app, page, "Принять").text
    assert "Нет гипотез" in hypotheses(app).text and second.read_bytes() == before[1]


def test_rejection_uses_facts_but_owner_prohibition_survives_new_facts(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "Vault"
    record(vault / "Один.md", "2026-03-07 Для мастерской основной порт API — 443.")
    second = record(
        vault / "Два.md", "2026-03-07 Для мастерской основной порт API — 80."
    )
    app = Scenario(vault)
    page = hypotheses(app)
    assert "Отклонено" in press(app, page, "Отклонить").text
    assert "устарело" in press(app, page, "Принять").text
    app.restart()
    assert "Нет гипотез" in hypotheses(app).text
    peer = copytree(vault, tmp_path / "Desktop") / second.name
    peer.write_text(
        peer.read_text().replace("порт API — 80", "порт  **API** —  80")
        + "\nКомментарий."
    )
    second = second.rename(vault / "Три.md")
    copy2(peer, second)
    app.restart()
    assert "Нет гипотез" in hypotheses(app).text
    peer.write_text(peer.read_text().replace("80.", "8080."))
    copy2(peer, second)
    revised = hypotheses(app)
    assert "8080" in revised.text and "Изменилось" in revised.text
    assert "запрещено" in press(app, revised, "Не предлагать").text
    second.write_text(second.read_text().replace("8080.", "8000."))
    app.restart()
    assert "Нет гипотез" in hypotheses(app).text


def disagreement(
    vault: Path, day: int, context: str = "мастерской", fields: str = ""
) -> None:
    for label, verb in (("Идея", "поддерживает"), ("Ответ", "не поддерживает")):
        record(
            vault / f"{label}{day}.md",
            f"2026-03-{day:02d} Для {context} Лёша {verb} проект.",
            fields,
        )


def correct(app: Scenario, page: SendMessage) -> SendMessage:
    return press(app, press(app, page, "Исправить"), "Разные контексты")


def test_two_independent_corrections_offer_a_scoped_optional_rule(
    tmp_path: Path,
) -> None:
    disagreement(tmp_path, 1)
    app = Scenario(tmp_path)
    assert "разные контексты" in correct(app, hypotheses(app)).text
    disagreement(tmp_path, 2)
    disagreement(tmp_path, 3, "библиотеки")
    top = hypotheses(app)
    assert "библиотеки" in top.text
    moved = press(app, top, "Далее")
    assert "мастерской" in moved.text and "ниже" in moved.text
    assert "Принять правило" not in visible(moved)
    correct(app, moved)
    disagreement(tmp_path, 4)
    disagreement(tmp_path / "Закрыто", 5, fields="private: true\n")
    rule = hypotheses(app)
    assert all(
        t in visible(rule)
        for t in (
            "Принять правило",
            "Отклонить правило",
            "мастерской",
            "лёша",
            "Идея1",
            "Ответ1",
            "Идея2",
            "Ответ2",
        )
    )
    assert "библиотеки" in rule.text and "Идея4" in press(app, rule, "Далее").text
    assert "включено" in press(app, rule, "Принять правило").text
    app.restart()
    scoped = hypotheses(app)
    assert "библиотеки" in scoped.text and "Далее" not in visible(scoped)
    app.message("/private_on", 809)
    closed = hypotheses(app)
    assert "Идея5" in closed.text and "🔒" in closed.text
    assert "правило" not in visible(closed) and "ниже" not in closed.text
    app.message("/private_off", 810)
    assert "отключено" in press(app, hypotheses(app), "Отключить правило").text
    assert "Идея4" in press(app, hypotheses(app), "Далее").text
    assert "устарело" in press(app, rule, "Принять правило").text


def test_saved_dates_only_describe_notes_and_cannot_establish_a_replacement(
    tmp_path: Path,
) -> None:
    record(
        tmp_path / "Пример.md",
        "Для мастерской рассматривал SQLite.",
        "created: 2026-03-01\n",
    )
    record(
        tmp_path / "Выбор.md", "Для мастерской выбрал SQLite.", "created: 2026-03-02\n"
    )
    record(
        tmp_path / "Изменение.md",
        "Для мастерской заменил SQLite на PostgreSQL.",
        "created: 2026-03-03\n",
    )
    app = Scenario(tmp_path)
    page = hypotheses(app)
    assert "Запись 01.03.2026" in page.text and "Запись 02.03.2026" in page.text
    assert (
        "Событие" not in page.text
        and "замен" not in page.text
        and "Далее" not in visible(page)
    )


def test_namesakes_in_other_projects_do_not_supply_examples_or_conflicts(
    tmp_path: Path,
) -> None:
    for label, verb, project in (
        ("Идея", "поддерживает", "Атлас"),
        ("Ответ", "не поддерживает", "Глобус"),
    ):
        record(
            tmp_path / f"{label}.md",
            f"2026-03-01 Для мастерской Лёша {verb} проект.",
            f"sb_projects: [{project}]\n",
        )
    app = Scenario(tmp_path)
    assert "Нет гипотез" in hypotheses(app).text
    record(tmp_path / "Атлас.md", "Склад", "type: project\n")
    record(tmp_path / "Глобус.md", "Архив", "type: project\n")
    disagreement(tmp_path, 2, fields="projects: ['[[Атлас]]']\n")
    correct(app, hypotheses(app))
    disagreement(tmp_path, 3, fields="projects: ['[[Глобус]]']\n")
    other = hypotheses(app)
    assert "ниже" not in other.text
    correct(app, other)
    assert "Принять правило" not in visible(hypotheses(app))
    disagreement(tmp_path, 4, fields="projects: ['[[Атлас]]']\n")
    correct(app, hypotheses(app))
    rule = hypotheses(app)
    assert "Атлас" in rule.text and "Глобус" not in rule.text
    assert "отклонено" in press(app, rule, "Отклонить правило").text
    app.restart()
    assert "Принять правило" not in visible(hypotheses(app))


def test_copies_of_a_publication_cannot_activate_a_rule(tmp_path: Path) -> None:
    for day in (1, 2):
        disagreement(tmp_path, day)
        path = tmp_path / f"Идея{day}.md"
        path.write_text(
            path.read_text().replace("id:", "publication_ids: ['post-101']\nid:")
        )
    app = Scenario(tmp_path)
    correct(app, hypotheses(app))
    correct(app, hypotheses(app))
    assert "Принять правило" not in visible(hypotheses(app))
    disagreement(tmp_path, 3)
    correct(app, hypotheses(app))
    suggestion = hypotheses(app)
    assert "Принять правило" in visible(suggestion)
    (tmp_path / "Ответ3.md").unlink()
    assert "устарело" in press(app, suggestion, "Принять правило").text
    assert "Принять правило" not in visible(hypotheses(app))
