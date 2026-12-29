from pathlib import Path

import psycopg
import pytest
from aiogram.methods import SendMessage

from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_article_plans import read
from tests.integration.test_task_graph_write import enable, press, settings
from tests.integration.test_task_knowledge_search import approve
from tests.integration.test_task_search import record

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def test_review_project_description_keeps_its_identity(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    approve(app, "#Python")
    enable(app)
    project = record(
        tmp_path / "Эскиз.md",
        "Технология pgvector ускоряет поиск по каталогу Python.",
        "type: project\ntitle: Мастерская\n",
    )
    before = read(project)
    app.restart()
    group = app.message("/review")
    assert "Технология" in group.text and "pgvector" in group.text
    assert "Изменено 1" in press(app, group, "Принять").text
    app.restart()
    assert read(project) == before | {"sb_technologies": ["pgvector"]}
    assert list(tmp_path.rglob("*.md")) == [project]


def cards(vault: Path) -> list[Path]:
    return sorted((vault / "Сущности").rglob("*.md"))


@pytest.mark.parametrize(
    ("field", "name", "threshold", "group"),
    [
        ("sb_people", "Никита", 2, "Люди"),
        ("sb_organizations", "Старт", 3, "Организации"),
        ("sb_technologies", "pgvector", 3, "Технологии"),
        ("sb_products", "Сканер", 3, "Продукты"),
    ],
    ids=["person", "organization", "technology", "product"],
)
def test_substantive_threshold_and_visible_links(
    tmp_path: Path, field: str, name: str, threshold: int, group: str
) -> None:
    from tests.integration.test_task_graph_navigation import step
    from tests.integration.test_task_search import search

    app = Scenario(tmp_path)
    enable(app)
    props = f"{field}: [{name}]\n"
    record(
        tmp_path / "Список.md", f"Варианты для обсуждения: Планер, {name}, Шанс.", props
    )
    for i, verb in enumerate(("ускоряет", "улучшает", "упрощает")[:threshold]):
        assert not cards(tmp_path)
        record(tmp_path / f"Пример{i}.md", f"{name} {verb} подготовку заявки.", props)
        app.restart()
    (card,) = cards(tmp_path)
    assert read(card)["title"] == name
    assert group in card.parts
    for i in range(threshold):
        assert card.read_text().count(f"упоминается в [[Пример{i}]]") == 1
    page = step(app, search(app, "/search Пример0")[0], "🔗 Связанные материалы · 1")
    assert group in page.text and name in page.text
    assert name in step(app, page, name).text


def test_repeated_publication_is_one_vote_but_owner_argument_counts(
    tmp_path: Path,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from shutil import copy2, copytree

    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault)
    peer = Scenario(vault)
    enable(app)
    props = "sb_technologies: [pgvector]\n"
    url = "https://example.test/vector"
    source = record(
        vault / "Статья.md",
        "pgvector ускоряет поиск объектов.",
        props + f"type: article\nurl: {url}\n",
    )
    record(
        vault / "Версия.md",
        "Новая версия pgvector находит векторы быстрее.",
        props + f"type: article\nurl: {url}?utm_source=test\n",
    )
    record(vault / "Копия.md", "pgvector ускоряет поиск объектов.", props)
    record(
        vault / "Пересылка.md",
        f"## Публикация\n\nАвтор\n\nhttps://t.me/demo/1\n\npgvector ускоряет поиск, см. {url}",
        props + 'type: forward\nurl: https://t.me/demo/1\npublication_ids: ["100:1"]\n',
    )
    record(
        vault / "Повтор.md",
        "У pgvector вышла новая версия",
        props + 'type: forward\npublication_ids: ["100:1"]\n',
    )
    record(
        vault / "Поручение.md",
        "Прочитать про pgvector",
        props
        + f"type: task\nstatus: active\nsource_id: {read(source)['id']}\nsource_link: '[[Статья]]'\n",
    )
    other = record(vault / "Опыт.md", "Я выбрал pgvector для хранения индексов.", props)
    app.restart()
    assert not cards(vault)
    comment = record(
        vault / "Довод.md",
        "Я проверил pgvector на слабом сервере, память не растёт.",
        props + f"source_id: {read(source)['id']}\nsource_link: '[[Статья]]'\n",
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda worker: worker.restart(), [app, peer]))
    (card,) = cards(vault)
    assert read(card)["title"] == "pgvector"
    desktop = copytree(vault, tmp_path / "desktop")
    local = desktop / card.relative_to(vault)
    local.write_text(
        local.read_text().replace("## Мои заметки", "## Мои заметки\nМоя ручная правка")
    )
    copy2(local, card)
    other.unlink()
    comment.unlink()
    record(vault / "Тест.md", "pgvector проходит проверку", props)
    for _ in range(3):
        app.restart()
    assert cards(vault) == [card]
    assert "Моя ручная правка" in card.read_text() and "[[Тест]]" in card.read_text()


@pytest.mark.parametrize(
    "request_text",
    ["Прочитать книгу «Вектор»", "Пройти курс «Вектор»"],
    ids=["book", "course"],
)
def test_work_requires_explicit_interest(tmp_path: Path, request_text: str) -> None:
    app = Scenario(tmp_path)
    approve(app, "#Python")
    enable(app)
    for i in range(3):
        record(
            tmp_path / f"Обзор{i}.md",
            f"«Вектор» получил оценку {i}.",
            "sb_works: [Вектор]\n",
        )
    app.restart()
    assert not cards(tmp_path)
    app.message(f"/task {request_text} завтра в 12", 11)
    app.restart()
    review = app.message("/review")
    assert "Произведение" in review.text and "Вектор" in review.text
    press(app, review, "Принять")
    app.restart()
    (card,) = cards(tmp_path)
    assert read(card)["title"] == "Вектор"
    (task,) = (tmp_path / "Inbox").glob("*.md")
    assert str(read(task)["id"]) in card.read_text() and read(task)["sb_works"] == [
        "Вектор"
    ]


def review_cards(app: Scenario) -> SendMessage:
    return press(app, app.message("/review"), "Карточки")


@pytest.mark.parametrize(
    "field",
    [
        "sb_projects",
        "sb_people",
        "sb_organizations",
        "sb_products",
        "sb_technologies",
        "sb_works",
        "sb_places",
    ],
)
def test_explicit_creation_ban_and_undo(tmp_path: Path, field: str) -> None:
    app = Scenario(tmp_path)
    for i in range(3 if field in {"sb_projects", "sb_places"} else 1):
        record(
            tmp_path / f"Обзор{i}.md",
            f"Рассвет получил приз {i}.",
            f"{field}: [Рассвет]\n",
        )
    app.restart()
    assert not cards(tmp_path)
    preview = review_cards(app)
    assert "Рассвет" in preview.text
    press(app, preview, "Не создавать")
    enable(app)
    for i in range(3):
        record(
            tmp_path / f"Пример{i}.md",
            f"Рассвет открыл выставку {i}.",
            f"{field}: [Рассвет]\n",
        )
    app.restart()
    assert not cards(tmp_path)
    assert "Создать карточку" not in visible(review_cards(app))
    press(app, review_cards(app), "Снять запрет")
    press(app, settings(app), "Только чтение")
    preview = review_cards(app)
    press(app, preview, "Создать карточку")
    press(app, preview, "Создать карточку")
    app.restart()
    (card,) = cards(tmp_path)
    assert read(card)["title"] == "Рассвет"
    assert (read(card).get("type") == "project") == (field == "sb_projects")
    assert "отменено" in press(app, review_cards(app), "Отменить создание").text
    enable(app)
    record(tmp_path / "Финал.md", "Рассвет получил награду.", f"{field}: [Рассвет]\n")
    app.restart()
    assert not cards(tmp_path) and "Снять запрет" in visible(review_cards(app))


def test_undo_automatic_card_checks_dependencies_and_manual_text(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    enable(app)
    for i in range(2):
        record(
            tmp_path / f"Обзор{i}.md",
            f"Автор Николай написал статью {i}.",
            "sb_people: [Николай]\n",
        )
    app.restart()
    (card,) = cards(tmp_path)
    before = card.read_bytes()
    incoming = record(tmp_path / "Чтение.md", f"См. [[{card.stem}]].")
    assert "сохранён" in press(app, review_cards(app), "Отменить создание").text
    assert card.read_bytes() == before
    incoming.unlink()
    assert "отменено" in press(app, review_cards(app), "Отменить создание").text
    assert not cards(tmp_path)
    press(app, review_cards(app), "Снять запрет")
    app.restart()
    (card,) = cards(tmp_path)
    card.write_text(card.read_text() + "Моя правка\n")
    assert "сохранён" in press(app, review_cards(app), "Отменить создание").text
    assert "Моя правка" in card.read_text()


def test_project_examples_alias_and_namesake_choice_survive_file_only_restore(
    tmp_path: Path, database: psycopg.Connection[tuple[object, ...]]
) -> None:
    from shutil import copytree

    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault)
    enable(app)
    examples = {}
    for project in ("мастерская", "друг"):
        path = record(vault / f"{project}.md", "План", "type: project\n")
        examples[project] = f"project_ids: [{read(path)['id']}]\n"
        for n in range(2):
            record(
                vault / f"{project}{n}.md",
                f"Алексей провёл занятие {n}.",
                examples[project] + f"sb_people: ['Алексей ({project})']\n",
            )
        app.restart()
    people = {read(p)["title"]: p for p in cards(vault)}
    workshop = people["Алексей (мастерская)"]
    friend = people["Алексей (друг)"]
    workshop.write_text(workshop.read_text().replace("aliases: []", "aliases: [Лёша]"))
    record(
        vault / "Беседа.md",
        "Алексей обсуждает смену.",
        examples["мастерская"] + "sb_people: [Алексей]\n",
    )
    record(
        vault / "Разговор.md",
        "Лёша проводит совещание.",
        examples["мастерская"] + "sb_people: [Лёша]\n",
    )
    record(vault / "Звонок.md", "Алексей позвонил вчера.", "sb_people: [Алексей]\n")
    before = len(app.messages)
    app.restart()
    assert len(app.messages) == before
    assert len(cards(vault)) == 2
    assert (
        "[[Беседа]]" in workshop.read_text() and "[[Разговор]]" in workshop.read_text()
    )
    assert "[[Беседа]]" not in friend.read_text()
    assert "[[Звонок]]" not in workshop.read_text() + friend.read_text()
    assert "Алексей" in app.message("/search позвонил").text
    choice = review_cards(app)
    assert all(
        text in visible(choice)
        for text in (
            "Звонок",
            "Алексей (друг)",
            "Алексей (мастерская)",
            "Другой человек",
            "Пропустить",
        )
    )
    press(app, choice, "Пропустить")
    assert "[[Звонок]]" not in workshop.read_text() + friend.read_text()
    press(app, review_cards(app), "Алексей (друг)")
    assert "[[Звонок]]" in friend.read_text()
    copy = copytree(vault, tmp_path / "desktop")
    database.execute("DROP DATABASE recovery")
    database.execute("CREATE DATABASE recovery")
    restored = Scenario(copy)
    from tests.integration.test_task_graph_navigation import step
    from tests.integration.test_task_search import search

    for term, qualifier in [("позвонил", "друг"), ("совещание", "мастерская")]:
        page = step(
            restored,
            search(restored, f"/search {term}")[0],
            "🔗 Связанные материалы · 1"
            if qualifier == "друг"
            else "🔗 Связанные материалы · 2",
        )
        assert f"Алексей ({qualifier})" in page.text
    assert "Другой человек" not in visible(review_cards(restored))


def test_other_person_keeps_original_name_and_explicit_selection(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_knowledge import answer

    app = Scenario(tmp_path)
    for name in ("мастерская", "друг"):
        record(
            tmp_path / f"{name}.md",
            "",
            f"title: Алексей ({name})\nsb_entity: sb_people\naliases: [Лёша]\n",
        )
    note = record(
        tmp_path / "Встреча.md", "Лёша подтвердил время", "sb_people: [Лёша]\n"
    )
    before = note.read_bytes()
    prompt = press(app, review_cards(app), "Другой человек")
    app.message("/save_private", 95)
    protected = answer(app, "Алексей (закрыто)", 96, question=prompt)
    assert "🔒" in protected.text and not cards(tmp_path)
    press(app, review_cards(app), "Другой человек")
    result = answer(app, "Алексей (тренер)")
    assert "связано" in result.text
    app.restart()
    (new,) = cards(tmp_path)
    assert note.read_bytes() == before
    assert read(new)["title"] == "Алексей (тренер)" and read(new)["aliases"] == ["Лёша"]
    assert "[[Встреча]]" in new.read_text()
    assert "Другой человек" not in visible(review_cards(app))


def test_privacy_switch_before_publication_keeps_scopes_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import stat

    app = Scenario(tmp_path)
    enable(app)
    props = "sb_people: [Михаил]\n"
    record(tmp_path / "Урок.md", "Михаил проводит урок.", props)
    locked = record(tmp_path / "Клуб" / "Секрет.md", "Михаил проводит семинар.", props)
    marker = locked.parent / ".private"
    fsync = os.fsync

    def close_source(fd: int) -> None:
        fsync(fd)
        if stat.S_ISREG(os.fstat(fd).st_mode) and "Сущности" in os.readlink(
            f"/proc/self/fd/{fd}"
        ):
            marker.touch()

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", close_source)
        app.restart()
    assert marker.exists() and not cards(tmp_path)
    stale = review_cards(app)
    assert "источников — 1" in stale.text and "Секрет" not in stale.text
    record(tmp_path / "Клуб" / "Частное.md", "Михаил рассказывает сказку.", props)
    record(
        tmp_path / "Клуб" / "Скрытый.md", "Павел готовит карту.", "sb_people: [Павел]\n"
    )
    app.restart()
    (private,) = cards(tmp_path)
    assert read(private)["private"] is True and "Урок" not in private.read_text()
    assert "Павел" not in visible(review_cards(app)) and "Далее" not in visible(
        review_cards(app)
    )
    app.message("/private_on", 101)
    assert "устарело" in press(app, stale, "Создать карточку").text
    assert "🔒" in review_cards(app).text
    app.message("/private_off", 102)
    record(tmp_path / "Открыто.md", "Михаил согласовал время.", props)
    app.restart()
    (public,) = [p for p in cards(tmp_path) if p != private]
    assert "Секрет" not in public.read_text() and "Клуб" not in public.read_text()
    assert "источников — 2" in review_cards(app).text
    assert "Павел" not in visible(review_cards(app))


def test_selected_project_note_is_reused_and_never_undoable(tmp_path: Path) -> None:
    project = record(tmp_path / "Чертёж.md", "# Мастерская")
    original = project.read_bytes()
    record(
        tmp_path / "Заказ.md",
        "Основной заказ",
        f"project_ids: [{read(project)['id']}]\n",
    )
    app = Scenario(tmp_path)
    enable(app)
    mention = record(
        tmp_path / "Обзор.md",
        "Проект Мастерская участвует в выставке.",
        "sb_projects: [Мастерская]\n",
    )
    app.restart()
    assert "упоминает [[Чертёж]]" in mention.read_text()
    assert "project_ids" not in read(mention)
    assert project.read_bytes() == original and not cards(tmp_path)
    view = visible(review_cards(app))
    assert (
        "Мастерская" in view
        and "Создать карточку" not in view
        and "Отменить создание" not in view
    )


@pytest.mark.parametrize(
    "dictionary", ["#Python", "#Николай"], ids=["external", "local"]
)
def test_generated_card_never_starts_background_classification(
    tmp_path: Path, dictionary: str
) -> None:
    from tests.integration.test_task_knowledge_ai import Classifier

    wire = Classifier()
    app = Scenario(tmp_path, provider=wire.provider())
    approve(app, dictionary)
    app.message("/ai разметка вкл", 9)
    enable(app)
    for i in range(2):
        record(
            tmp_path / f"Пример{i}.md",
            f"Автор Николай Иван Сергеевич подготовил статью про обучение {i}.",
            "sb_people: [Николай Иван Сергеевич]\n",
        )
    app.restart()
    (card,) = cards(tmp_path)
    before = card.read_bytes()
    app.restart()
    assert not wire.requests and before == card.read_bytes()


def test_restored_unlinked_card_also_requires_owner_verification(
    tmp_path: Path,
) -> None:
    from shutil import copytree

    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault)
    record(vault / "План.md", "Поездка в Самару", "sb_places: [Самара]\n")
    press(app, review_cards(app), "Создать карточку")
    restored = Scenario(copytree(vault, tmp_path / "copy"))
    panel = settings(restored)
    assert "История сверена" in visible(panel)
    assert "Отменить создание" not in visible(review_cards(restored))


def test_short_lists_never_trigger_a_card(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    enable(app)
    props = "sb_technologies: [pgvector]\n"
    for i, body in enumerate(
        (
            "pgvector, PostGIS",
            "Redis и pgvector",
            "pgvector, SQLite",
            "pgvector или DuckDB",
        )
    ):
        record(tmp_path / f"Список{i}.md", body, props)
    for i, verb in enumerate(("ускоряет", "улучшает")):
        record(tmp_path / f"Опыт{i}.md", f"pgvector {verb} поиск", props)
    app.restart()
    assert not cards(tmp_path)
    record(tmp_path / "Выбор.md", "Используем pgvector", props)
    app.restart()
    assert len(cards(tmp_path)) == 1
