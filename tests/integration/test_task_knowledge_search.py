from pathlib import Path

import pytest

from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_knowledge import answer, choose, settings
from tests.integration.test_task_search import record

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def approve(app: Scenario, dictionary: str) -> None:
    choose(app, "Изменить", settings(app))
    answer(app, dictionary)
    choose(app, "Принять")


def test_synonym_expands_search_without_rewriting_old_tags(tmp_path: Path) -> None:
    original = record(tmp_path / "First.md", "Скрипт", "tags: Python\n")
    legacy = record(tmp_path / "Second.md", "Курс", "tags: [Питон]\n")
    before = [p.read_bytes() for p in (original, legacy)]
    app = Scenario(tmp_path)
    approve(app, "#Python = Питон = язык змеи, #FastAPI")
    app.restart()
    assert "#Python = Питон = язык змеи" in settings(app).text
    for term in ("Python", "ПИТОН", "язык   змеи"):
        found = app.message("/search " + term)
        assert "First" in found.text and "Second" in found.text
        assert "Python" in found.text and "Питон" in found.text
    assert [p.read_bytes() for p in (original, legacy)] == before
    path = record(tmp_path / "New.md", "Изучаю язык змеи")
    app.restart()
    assert 'tags: ["Python"]' in path.read_text()
    legacy.write_text(legacy.read_text().replace("[Питон]", "[]") + " Python")
    app.restart()
    assert "tags: []" in legacy.read_text()


def test_ambiguous_synonym_requires_a_choice_and_keeps_language_symbols(
    tmp_path: Path,
) -> None:
    for name, tag in (
        ("plus", "C++"),
        ("sharp", "C#"),
        ("plain", "C"),
        ("first", "Ruby"),
        ("second", "Gem"),
    ):
        record(tmp_path / f"{name}.md", "Код", f'tags: ["{tag}"]\n')
    app = Scenario(tmp_path)
    approve(app, "#C, #C++, #C#, #Ruby = Рубин, #Gem = Рубин")
    note = record(tmp_path / "conflict.md", "Рубин")
    app.restart()
    assert "tags:" not in note.read_text()
    assert "Несколько трактовок" in app.message("/review").text
    prompt = app.message("/search Рубин")
    assert (
        "Выберите" in prompt.text
        and "first" not in prompt.text
        and "second" not in prompt.text
    )
    result = choose(app, "Ruby")
    assert (
        "first" in result.text
        and "second" not in result.text
        and "conflict" not in result.text
    )
    private = app.message("/private Рубин")
    assert "Ruby" not in visible(private) and "Gem" not in visible(private)
    for term, name in (("C++", "plus"), ("C#", "sharp"), ("C", "plain")):
        found = app.message("/search " + term)
        assert "Найдена заметка" in found.text and name in found.text


def test_review_seven_grounded_mentions_and_restore_from_markdown(
    tmp_path: Path,
) -> None:
    from shutil import copytree

    import psycopg

    from tests.test_capture import DATABASE

    vault = tmp_path / "source"
    vault.mkdir()
    app = Scenario(vault)
    approve(app, "#Python")
    path = record(
        vault / "Guide.md",
        "Автор Алексей Иванов, компания «North Wind», "
        "язык C++, tool Playwright, проект «Рассвет», "
        "книга «Первая весна», город Тула.",
    )
    original = path.read_bytes()
    app.restart()
    assert path.read_bytes() == original
    expected = {
        "sb_organizations": ("Организация", "North Wind"),
        "sb_people": ("Человек", "Алексей Иванов"),
        "sb_places": ("Место", "Тула"),
        "sb_products": ("Продукт", "Playwright"),
        "sb_projects": ("Проект", "Рассвет"),
        "sb_technologies": ("Технология", "C++"),
        "sb_works": ("Произведение", "Первая весна"),
    }
    for field, (kind, name) in expected.items():
        group = app.message("/review")
        assert kind in group.text and name in group.text
        assert "Изменено 1" in choose(app, "Принять").text
        assert app.read()[field] == [name]
    assert "project_ids" not in app.read() and list(vault.rglob("*.md")) == [path]
    with psycopg.connect(DATABASE, autocommit=True) as db:
        db.execute("DROP DATABASE recovery")
        db.execute("CREATE DATABASE recovery")
    restored = Scenario(copytree(vault, tmp_path / "copy"))
    for kind, name in expected.values():
        result = restored.message("/search " + name)
        assert "Guide" in result.text
        choose(restored, "Фильтры")
        choose(restored, "Сущность")
        choose(restored, kind)
        assert "Guide" in choose(restored, name).text


def test_grounding_disambiguation_private_filters_and_undo(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    approve(app, "#Python")
    one = record(tmp_path / "One.md", "Автор Алексей Иванов")
    two = record(tmp_path / "Two.md", "Редактор Алексей Иванов")
    app.restart()
    group = app.message("/review")
    assert "Выбрано 2 из 2" in group.text and "скобках" in group.text
    choose(app, "Изменить")
    assert "упоминание" in answer(app, "Андрей Петров").text
    assert "sb_people" not in one.read_text() + two.read_text()
    for i, qualifier in enumerate(("Издательство", "Спорт")):
        app.message("/review")
        if not i:
            choose(app, "Исключить 2")
        choose(app, "Изменить")
        preview = answer(app, f"Алексей Иванов ({qualifier})", 101 + i)
        assert qualifier in preview.text and "словарь" not in visible(preview)
        result = choose(app, "Принять")
        assert "Изменено 1" in result.text
    assert "Спорт" not in one.read_text() and "Издательство" not in two.read_text()
    assert "Спорт" in app.message("/search Спорт").text
    assert "Отменено 1" in choose(app, "Отменить разметку", result).text
    assert "Совпадений нет" in app.message("/search Спорт").text
    result = app.message("/search Алексей")
    one.write_text(one.read_text().replace("id:", "private: true\nid:"))
    assert "устарел" in choose(app, "Фильтры", result).text
    one = one.rename(tmp_path / "Private.md")
    app.restart()
    result = app.message("/private Издательство")
    assert "Private" in result.text and "🔒" in result.text and "Two" not in result.text
    for scope in ("/search", "/private"):
        choose(app, "Фильтры", app.message(scope + " Алексей"))
        menu = choose(app, "Сущность")
        if scope == "/search":
            assert "Человек" not in visible(menu)
        else:
            assert "Издательство" in visible(choose(app, "Человек"))
    one.unlink()
    app.restart()
    assert "Совпадений нет" in app.message("/private Издательство").text


def test_parent_and_synonym_filter_one_page_of_links_and_notes(tmp_path: Path) -> None:
    url = "https://example.invalid/trees"
    record(
        tmp_path / "Site.md",
        "Сад",
        f"type: article\nurl: {url}\ncategories: [Наука/Ботаника]\ntags: ELM\nsb_products: [Elm]\n",
    )
    record(
        tmp_path / "Sketch.md",
        "Сад",
        "categories: [Наука/Полевые/Образцы]\ntags: [Дуб]\n",
    )
    for i in range(5):
        record(
            tmp_path / f"Other{i}.md", "Сад", "categories: [НаукаДома]\ntags: [Вяз]\n"
        )
    record(tmp_path / "Draft.md", "Сад", "type: summary\ncategories: [Наука]\n")
    app = Scenario(tmp_path)
    approve(app, "#Elm = Вяз, #Дуб")
    app.message("/task Сад завтра в 12", 8)
    before = len(app.messages)
    found = app.message("/search Сад")
    assert len(app.messages) == before + 1 and "5 результатов" in found.text
    choose(app, "Фильтры")
    choose(app, "Категория")
    selected = choose(app, "Наука")
    assert (
        "Sketch" in selected.text
        and url in selected.text
        and "2 результата" in selected.text
    )
    assert "Other" not in selected.text and "Draft" not in selected.text
    choose(app, "Фильтры")
    choose(app, "Тег")
    filtered = choose(app, "Вяз")
    assert "Найдена ссылка" in filtered.text and filtered.text.count(url) == 1
    assert "Читать" not in visible(filtered)
    direct = app.message("/search Наука")
    assert "Sketch" in direct.text and url in direct.text and "Other" not in direct.text


def test_review_offers_new_spelling_as_an_alias_of_an_approved_tag(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    approve(app, "#Machine Learning")
    assert "#Machine-Learning = Machine Learning" in settings(app).text
    note = record(tmp_path / "Old.md", "Семинар #ML")
    original = note.read_bytes()
    app.restart()
    group = app.message("/review")
    choose(app, "Изменить", group)
    preview = answer(app, "machine learning", 101)
    assert "Machine-Learning" in preview.text and "ML" in preview.text
    choose(app, "Добавить синоним", preview)
    assert note.read_bytes() == original
    assert "Machine-Learning = Machine Learning = ML" in settings(app).text
    later = record(tmp_path / "Later.md", "ML")
    app.restart()
    assert 'tags: ["Machine-Learning"]' in later.read_text()
    assert "Old" in app.message("/search Machine Learning").text
    private = record(tmp_path / "Private.md", "#Секрет", "private: true\n")
    app.restart()
    private_group = app.message("/review")
    if "🔒" not in private_group.text:
        private_group = choose(app, "Далее")
    choose(app, "Изменить", private_group)
    private_preview = answer(app, "ML", 102)
    assert "синоним" not in visible(private_preview) and "словарь" not in visible(
        private_preview
    )
    assert "Секрет" not in settings(app).text and "tags:" not in private.read_text()


def test_punctuation_survives_hashtags_and_identical_embeddings(tmp_path: Path) -> None:
    from unittest.mock import patch

    from tests.integration.test_task_search_semantic import Topics

    class SameVector(Topics):
        def encode(self, texts: list[str], *, query: bool) -> list[list[float]]:
            return [[1.0] + [0.0] * 383 for _ in texts]

    with patch("second_brain.embeddings.configured", return_value=SameVector()):
        app = Scenario(tmp_path)
        approve(app, "#Python")
        record(tmp_path / "One.md", "Сборка #C++")
        record(tmp_path / "Two.md", "Сборка #C#")
        record(tmp_path / "Three.md", "Сборка C")
        record(tmp_path / "Four.md", "Сборка .NET")
        record(tmp_path / "Five.md", "Сборка Net")
        app.restart()
        for term, name in (
            ("C++", "One"),
            ("C#", "Two"),
            ("C", "Three"),
            (".NET", "Four"),
            ("Net", "Five"),
        ):
            found = app.message("/search " + term)
            assert "Найдена заметка" in found.text and name in found.text
        assert "«C#»" in app.message("/review").text
        assert "«C++»" in choose(app, "Далее").text
