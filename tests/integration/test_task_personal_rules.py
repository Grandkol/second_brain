from pathlib import Path

import psycopg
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


def test_nearest_manual_examples_only_suggest_within_scope(tmp_path: Path) -> None:
    from unittest.mock import patch

    from tests.integration.test_task_search_semantic import Topics

    app = Scenario(tmp_path)
    choose(app, "Изменить", settings(app))
    answer(app, "Обучение, #Python = Питон")
    choose(app, "Принять")
    with patch("second_brain.embeddings.configured", return_value=Topics()):
        sources = [
            record(tmp_path / f"Source{i}.md", f"прогноз снега {i}") for i in range(3)
        ]
        auto = [
            record(tmp_path / f"Auto{i}.md", f"Python recorded clicks {i}")
            for i in range(3)
        ]
        app.restart()
        assert all("tags:" in path.read_text() for path in auto)
        for source in sources:
            mark(source)
            source.write_text(source.read_text().replace("id:", "tags: [Python]\nid:"))
        app.restart()
        auto_neighbor = record(tmp_path / "Session.md", "recorded clicks")
        closed = record(tmp_path / "Closed.md", "blizzard", "private: true\n")
        target = record(tmp_path / "Storm.md", "blizzard", "tags: [Питон]\n")
        app.restart()
        assert "tags:" not in auto_neighbor.read_text()
        assert (
            "categories:" not in target.read_text()
            and "categories:" not in closed.read_text()
        )
        suggested = app.message("/review")
        assert (
            "Похожие подтверждённые примеры" in suggested.text
            and "Обучение" in suggested.text
        )
        assert "Storm" in suggested.text and "Closed" not in suggested.text
        assert "отложено" in choose(app, "Далее", suggested).text
        suggested = app.message("/review", 6)
        original = sources[1].read_bytes()
        sources[1].write_text(sources[1].read_text().replace("[Обучение]", "[]"))
        assert "Предложений пока нет" in app.message("/review", 7).text
        sources[1].write_bytes(original)
        sources[0].write_text(
            sources[0].read_text().replace("id:", "private: true\nid:")
        )
        assert "устарело" in choose(app, "Принять", suggested).text
        assert "Предложений пока нет" in app.message("/review", 3).text
        assert "categories:" not in target.read_text()


def test_private_examples_never_vote_in_the_ordinary_scope(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from tests.test_capture import OWNER

    app = Scenario(tmp_path)
    enable(app)
    paths = examples(app, "СкрытыйМаркер", private=True)
    public = record(tmp_path / "Public.md", "СкрытыйМаркер")
    app.restart()
    group = app.message("/review")
    assert "🔒" in group.text and "СкрытыйМаркер" in group.text
    app.click(group, "Принять", group=True)
    app.click(group, "Принять", sender=OWNER + 1)
    assert app.messages[-1] == group
    fake = group.model_copy()
    app.ids[id(fake)] = app.ids[id(group)] + 1
    assert "устарело" in choose(app, "Принять", fake).text
    paths[0].write_text(paths[0].read_text().replace("private: true", "private: false"))
    assert "устарело" in choose(app, "Принять", group).text
    mark(public)
    app.restart()
    assert "Предложений пока нет" in app.message("/review", 3).text
    paths[0].write_text(paths[0].read_text().replace("private: false", "private: true"))
    choose(app, "Принять", app.message("/review", 4))
    ordinary = record(tmp_path / "Open.md", "СкрытыйМаркер")
    protected = record(tmp_path / "Protected.md", "СкрытыйМаркер", "private: true\n")
    app.restart()
    assert (
        "Обучение" in protected.read_text() and "Обучение" not in ordinary.read_text()
    )
    assert (
        "СкрытыйМаркер" not in caplog.text and "СкрытыйМаркер" not in settings(app).text
    )


def test_disagreement_on_a_condition_prevents_a_rule(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    enable(app)
    disputed = record(tmp_path / "Disagree.md", "Python")
    app.restart()
    mark(disputed, "Финансы")
    examples(app)
    assert "Предложений пока нет" in app.message("/review").text


def test_database_snapshot_restores_rules_and_manual_exclusions(
    tmp_path: Path, database: psycopg.Connection[tuple[object, ...]]
) -> None:
    from shutil import copytree

    primary = tmp_path / "source"
    primary.mkdir()
    app = Scenario(primary)
    choose(app, "Изменить", settings(app))
    answer(app, "Обучение, #Python = Питон, #FastAPI")
    choose(app, "Принять")
    examples(app)
    choose(app, "Принять", app.message("/review"))
    blocked = record(primary / "Blocked.md", "Python")
    app.restart()
    assert "Обучение" in blocked.read_text()
    blocked.write_text(
        blocked.read_text().replace('["Обучение"]', "[]").replace('["Python"]', "[]")
    )
    app.restart()
    choose(app, "Приостановить", settings(app))
    peer = copytree(primary, tmp_path / "restored")
    database.execute("ALTER DATABASE recovery RENAME TO saved_knowledge")
    database.execute("CREATE DATABASE recovery")
    try:
        clean = Scenario(peer)
        assert "Python" in clean.message("/search Обучение", 3).text
        untouched = record(peer / "During.md", "Python")
        before = untouched.read_bytes()
        clean.restart()
        assert untouched.read_bytes() == before
        assert "Выберите стартовый словарь" in settings(clean).text
    finally:
        database.execute("DROP DATABASE recovery")
        database.execute("CREATE DATABASE recovery TEMPLATE saved_knowledge")
        database.execute("DROP DATABASE saved_knowledge")
    restored = Scenario(peer)
    assert "Обучение" in choose(restored, "Правила", settings(restored)).text
    assert untouched.read_bytes() == before
    choose(restored, "Возобновить", settings(restored))
    exception = peer / "Blocked.md"
    exception.write_text(exception.read_text() + " ещё Питон")
    new = record(peer / "After.md", "Python")
    by_alias = record(peer / "Alias.md", "Питон")
    restored.restart()
    assert "Обучение" in new.read_text() and "Обучение" not in exception.read_text()
    assert 'tags: ["Python"]' in by_alias.read_text()
    assert "tags: []" in exception.read_text()
    assert untouched.read_bytes() == before


def test_access_change_while_staging_a_rule_stops_publication(tmp_path: Path) -> None:
    import os
    import stat
    from unittest.mock import patch

    app = Scenario(tmp_path)
    enable(app)
    sources = examples(app)
    choose(app, "Принять", app.message("/review"))
    folder = tmp_path / "examples"
    folder.mkdir()
    sources[0].rename(folder / sources[0].name)
    target = record(tmp_path / "Target.md", "Python")
    before = target.read_bytes()
    sync = os.fsync

    def close(fd: int) -> None:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            (folder / ".private").touch()
        sync(fd)

    with patch("os.fsync", close):
        app.restart()
    assert target.read_bytes() == before
    app.restart()
    assert "Обучение" not in target.read_text()
    card = choose(app, "Правила", settings(app))
    assert "Изменился доступ" in card.text and "Python" not in card.text
