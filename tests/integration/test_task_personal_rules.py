from pathlib import Path

import pytest

from tests.integration.scenario import Scenario
from tests.integration.test_task_knowledge import answer, choose, enable, settings
from tests.integration.test_task_search import record

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def mark(path: Path, category: str = "Обучение") -> None:
    path.write_text(path.read_text().replace("id:", f"categories: [{category}]\nid:"))


def test_three_independent_corrections_propose_one_rule(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    enable(app)
    first = record(tmp_path / "Занятие.md", "Списки Python")
    second = record(tmp_path / "Семинар.md", "Python для новичков")
    app.message("/note Python для анализа", 7)
    app.restart()
    choose(app, "Изменить")
    answer(app, "Обучение, #Python")
    saved = app.messages[-1]
    choose(app, "Сохранить разметку")
    choose(app, "Сохранить разметку", saved)
    mark(first)
    app.restart()
    app.restart()
    assert "Предложений пока нет" in app.message("/review", 8).text
    mark(second)
    app.restart()
    rule = app.message("/review", 9)
    assert "Правило" in rule.text and "Обычные" in rule.text
    assert "Python" in rule.text and "добавить категорию «Обучение»" in rule.text
    assert "Семинар" in rule.text and "Занятие" in rule.text
    assert "отложено" in choose(app, "Далее").text
    (digest,) = app.tick("2026-10-06T07:00Z")
    assert "Предложения · 1" in digest.text


def examples(
    app: Scenario, term: str = "Python", *, private: bool = False
) -> list[Path]:
    paths = [
        record(
            app.vault / f"{term}{i}{private}.md",
            f"{term} {i}",
            "private: true\n" if private else "",
        )
        for i in range(3)
    ]
    app.restart()
    for path in paths:
        mark(path)
    app.restart()
    return paths


def test_confirmed_rule_respects_history_exceptions_and_current_access(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    enable(app)
    sources = examples(app)
    old = record(tmp_path / "Before.md", "Python")
    app.restart()
    before = old.read_bytes()
    assert "Обучение" not in old.read_text()
    rule = app.message("/review")
    assert "Принято" in choose(app, "Принять", rule).text
    assert "устарело" in choose(app, "Принять", rule).text
    current = record(tmp_path / "After.md", "Python")
    closed = record(tmp_path / "Closed.md", "Python", "private: true\n")
    app.restart()
    assert "Обучение" in current.read_text() and "Обучение" not in closed.read_text()
    assert "Предложений пока нет" in app.message("/review", 3).text
    current.write_text(
        current.read_text().replace('["Обучение"]', "[]") + "\nЕщё про Python"
    )
    app.restart()
    assert "Обучение" not in current.read_text() and old.read_bytes() == before
    sources[0].write_text(sources[0].read_text().replace("id:", "private: true\nid:"))
    later = record(tmp_path / "Later.md", "Python")
    app.restart()
    assert "Обучение" not in later.read_text()


def test_batch_is_one_vote_and_undo_withdraws_it(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    enable(app)
    for count, size in enumerate((4, 1, 1, 1, 1)):
        for n in range(size):
            record(tmp_path / f"Group{count}-{n}.md", "Возможно, Python?")
        app.restart()
        view = app.message("/review", 10 + count)
        assert f"Выбрано {size} из {size}" in view.text
        choose(app, "Изменить")
        answer(app, "#FastAPI", 200 + count)
        applied = choose(app, "Принять")
        assert f"Изменено {size}" in applied.text
        if count == 1:
            choose(app, "Отменить разметку", applied)
        if count < 3:
            assert "Предложений пока нет" in app.message("/review", 20 + count).text
        else:
            rule = app.message("/review", 20 + count)
            assert "Правило" in rule.text and "добавить тег «FastAPI»" in rule.text
            choose(app, "Отклонить")
            app.restart()
            assert "Предложений пока нет" in app.message("/review", 30 + count).text


def test_edit_disable_delete_and_conflicting_rules_leave_history_alone(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    enable(app)
    examples(app)
    choose(app, "Принять", app.message("/review"))
    examples(app, "Django")
    choose(app, "Принять", app.message("/review", 3))
    card = choose(app, "Правила", settings(app))
    if "Django" not in card.text:
        card = choose(app, "Следующее правило", card)
    assert "Django" in card.text and "Обучение" in card.text
    choose(app, "Изменить", card)
    preview = answer(app, "Python → Идеи")
    assert "Идеи" in preview.text and "Python" in preview.text
    old = record(tmp_path / "Draft.md", "Django")
    app.restart()
    assert "Обучение" in old.read_text()
    before = old.read_bytes()
    active = choose(app, "Сохранить правило", preview)
    assert "Идеи" in active.text
    assert "устарело" in choose(app, "Отключить", card).text
    disputed = record(tmp_path / "Disputed.md", "Python")
    app.restart()
    assert "categories:" not in disputed.read_text()
    assert "Конфликт правил" in app.message("/review", 4).text
    disabled = choose(app, "Отключить", active)
    new = record(tmp_path / "New.md", "Python")
    app.restart()
    assert "Обучение" in new.read_text() and "Идеи" not in new.read_text()
    choose(app, "Удалить", disabled)
    choose(app, "Подтвердить удаление")
    app.restart()
    remaining = choose(app, "Правила", settings(app))
    assert "Обучение" in remaining.text and "Идеи" not in remaining.text
    assert old.read_bytes() == before and "categories:" not in disputed.read_text()
