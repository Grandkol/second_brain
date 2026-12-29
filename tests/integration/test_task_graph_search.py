from pathlib import Path

import pytest

from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_graph_navigation import step
from tests.integration.test_task_search import record, search

pytestmark = pytest.mark.usefixtures("database", "offline_ai")
URL = "https://example.invalid/guide"


def test_project_to_article_by_two_routes(tmp_path: Path) -> None:
    record(
        tmp_path / "Проект.md",
        "[[Бета]] [[Гамма]]",
        "type: project\ntitle: Мастерская\n",
    )
    for name in ("Бета", "Гамма"):
        record(
            tmp_path / f"{name}.md",
            "[[Обзор]] [[Проект]]",
            "sb_entity: sb_technologies\n",
        )
    record(
        tmp_path / "Обзор.md",
        "[[Глубже]]",
        f"type: article\nurl: {URL}\ncomment: Мой опыт\n",
    )
    record(tmp_path / "Глубже.md", "Третий шаг")
    app = Scenario(tmp_path)
    (page,) = search(app, "/search Мастерская")
    assert page.text.count(URL) == 1 and "Мой опыт" in page.text
    assert "Через технологию" in page.text and "Третий шаг" not in page.text
    assert (
        page.text.index("Мастерская") < page.text.index("Бета") < page.text.index(URL)
    )
    assert "Гамма" in page.text and "Далее" not in visible(page)
    path = step(app, page, "4. Путь")
    assert "Мастерская" in path.text and "Обзор" in path.text
    assert path.text.count("ссылается на") >= 2
    article = step(app, path, "Открыть материал")
    assert URL in article.text and "Мой опыт" in article.text
    page = step(app, article, "🔗 Связанные материалы · 3")
    assert "Третий шаг" in step(app, page, "Глубже").text


def test_select_project_before_applying_target_filters(tmp_path: Path) -> None:
    for area in ("Сад", "Город"):
        record(
            tmp_path / area / "План.md",
            f"[[{area}/Статья]]",
            "type: project\ntitle: Смета\n",
        )
        record(
            tmp_path / area / "Статья.md", area, f"type: article\nurl: {URL}/{area}\n"
        )
    app = Scenario(tmp_path)
    (pick,) = search(app, "/search проект Смета")
    assert "Выберите проект" in pick.text and URL not in pick.text
    app.click(pick, "Смета · Сад")
    page = app.messages[-1]
    assert f"{URL}/Сад" in page.text and "Город" not in page.text
    for button in ("Фильтры", "Тип", "Статья"):
        app.click(app.messages[-1], button)
    assert (
        "Найдена ссылка" in app.messages[-1].text
        and f"{URL}/Сад" in app.messages[-1].text
    )


def test_truncated_walk_can_continue_from_a_branch(tmp_path: Path) -> None:
    record(tmp_path / "Дерево.md", "[[Ветка]]", "type: project\n")
    record(tmp_path / "Ветка.md", "Листва")
    for number in range(101):
        record(tmp_path / f"Лист {number}.md", "[[Ветка]]")
    app = Scenario(tmp_path)
    (page,) = search(app, "/search дерево")
    assert "100" in page.text and "неполн" in page.text and "Далее" in visible(page)
    branch = step(app, step(app, page, "2. Путь"), "Открыть материал")
    assert "Через другие записи" in visible(branch)
    neighbors = step(app, branch, "Найти связанные")
    assert "Лист" in neighbors.text and "Далее" in visible(neighbors)
    root = step(app, neighbors, "К исходной записи")
    indirect = step(app, root, "Через другие записи")
    assert "Лист" in indirect.text and "Через Ветка" in indirect.text


def workshop(vault: Path) -> None:
    record(
        vault / "Цех.md",
        "Система учёта.\n\n[[База]]",
        "type: project\ntitle: Мастерская\n",
    )
    record(
        vault / "База.md",
        "[[Решение]] [[Обзор]]",
        "sb_entity: sb_technologies\ntitle: pgvector\n",
    )
    record(vault / "Решение.md", "Я выбрал PostgreSQL, потому что нужны транзакции.")
    record(vault / "Обзор.md", "Описание индекса.", f"type: article\nurl: {URL}\n")


def test_ask_separates_reason_from_discovery_path(tmp_path: Path) -> None:
    from tests.integration.test_task_chat import ChatWire

    workshop(tmp_path)
    wire = ChatWire()
    app = Scenario(tmp_path, provider=wire.provider())
    question = "/ask Почему я выбрал PostgreSQL для проекта Мастерская?"
    local = app.message(question, 1)
    assert "Я выбрал PostgreSQL, потому что нужны транзакции." in local.text
    assert "Через технологию pgvector" in local.text and "ответа нет" not in local.text
    assert [e.url for e in local.entities or [] if e.url] == [URL] and not wire.bodies
    app.click(local, "Решение")
    assert "нужны транзакции" in app.messages[-1].text
    decision_only = app.message("/ask Что я выбрал для проекта Мастерская?", 11)
    assert (
        "Я выбрал PostgreSQL" in decision_only.text
        and "ответа нет" not in decision_only.text
    )
    app.message("/ai чат вкл", 2)
    app.message("/new", 3)
    app.message("/ask Мастерская", 4)
    assert "Описание индекса" in str(wire.payload())
    assert "нужны транзакции" in str(wire.payload())
    assert "Через" not in str(wire.payload())
    decision = tmp_path / "Решение.md"
    decision.write_text(
        decision.read_text().replace(", потому что нужны транзакции", "")
    )
    app.restart()
    wire.reply = {"answer": "Статья объясняет выбор."}
    answer = app.message(question, 5)
    assert (
        "Недостаточно оснований" in answer.text
        and "Статья объясняет" not in answer.text
    )
    assert "Я выбрал PostgreSQL." in answer.text


def test_private_bridge_never_changes_external_context(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from shutil import copytree

    from tests.integration.test_task_article_plans import read
    from tests.integration.test_task_chat import ChatWire

    vault = tmp_path / "server"
    workshop(vault)
    desktop = copytree(vault, tmp_path / "desktop")
    record(vault / "Цель.md", "Скрытый путь к анализу.")
    wire = ChatWire()
    app = Scenario(vault, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    app.message("/ask Мастерская", 2)
    before = wire.payload()
    assert "нужны транзакции" in str(before)
    private = desktop / "Личное"
    bridge = record(
        private / "МАРКЕР.md",
        "Совпадение [[Цель]]",
        "sb_entity: sb_people\ntitle: ПСЕВДОНИМ\n",
    )
    (private / ".private").touch()
    record(
        desktop / "Копия.md",
        "Мастерская ЗАКРЫТЫЙ",
        f"source_id: {read(bridge)['id']}\n",
    )
    project = desktop / "Цех.md"
    project.write_text(
        project.read_text()
        .replace("type: project", "type: project\nsb_people: [ПСЕВДОНИМ]")
        .replace("учёта.", "учёта. [[МАРКЕР|ПСЕВДОНИМ]]")
    )
    copytree(desktop, vault, dirs_exist_ok=True)
    app.restart()
    app.message("/new", 3)
    app.message("/ask Мастерская", 4)
    assert len(wire.bodies) == 2 and before == wire.payload()
    assert "🔒" in app.message("/search Мастерская", 5).text
    app.message("/temporary", 6)
    app.message("/ask Мастерская", 7)
    assert len(wire.bodies) == 3 and wire.payload() == before
    assert not any(
        name in str(wire.bodies) + caplog.text
        for name in ("МАРКЕР", "ПСЕВДОНИМ", "ЗАКРЫТЫЙ", "Скрытый путь")
    )


def test_note_graph_visibility_and_forgotten_bridge(tmp_path: Path) -> None:
    from tests.integration.test_task_chat import ChatWire

    record(tmp_path / "План.md", "Система учёта. [[Проход]] [[Ночник]]")
    record(tmp_path / "Проход.md", "Переход для комнаты. [[Кабель]]")
    record(tmp_path / "Кабель.md", "Сечение провода.")
    record(tmp_path / "Ночник.md", "Секретная лампа [[Свет]]", "private: true\n")
    record(tmp_path / "Свет.md", "Ветка через лампу.")
    wire = ChatWire()
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    reply = app.message("/ask План", 2)
    assert "Сечение провода" in reply.text and "Сечение провода" in str(wire.payload())
    assert "🔒" in reply.text and "Ветка через лампу" in reply.text
    assert "ламп" not in str(wire.payload()) and "Ночник" not in str(wire.payload())
    app.click(app.message("Забудь всё про комнату", 3), "Исключить выбранные")
    app.message("/new", 4)
    reply = app.message("/ask План", 5)
    assert len(wire.bodies) == 2 and "провода" not in reply.text + str(wire.payload())
    assert "Сечение провода" in app.message("/search План", 6).text


def test_recheck_edges_before_approval_and_revoked_intermediary_before_display(
    tmp_path: Path,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from tests.integration.test_task_chat import Slow

    workshop(tmp_path)
    other = tmp_path / "Другая"
    other.mkdir()
    wire = Slow()
    wire.release.set()
    app = Scenario(tmp_path, provider=wire.provider("0.11"))
    app.message("/ai чат вкл", 1)
    approval = app.message("/ask Мастерская", 2)
    assert "$0,11" in approval.text and not wire.bodies
    duplicate = record(other / "База.md", "Другая цель")
    app.click(approval, "Продолжить")
    assert not wire.bodies and "обнов" in app.messages[-1].text.lower()
    duplicate.unlink()
    app.provider = wire.provider()
    app.restart()
    wire.started.clear()
    wire.release.clear()
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(app.message, "/ask Посоветуй для проекта Мастерская", 3)
        try:
            assert wire.started.wait(5)
            bridge = tmp_path / "База.md"
            bridge.write_text(
                bridge.read_text().replace("sb_entity:", "private: true\nsb_entity:")
            )
        finally:
            wire.release.set()
        late = job.result()
    assert "обнов" in late.text.lower() and "рассеянный" not in late.text
    assert "Потрачено $0,10" in app.message("/budget", 4).text


def test_disabled_graph_keeps_direct_navigation_index_warning_and_reminders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.integration.test_task_graph_write import enable

    app = Scenario(tmp_path)
    enable(app)
    monkeypatch.setenv("GRAPH_ENABLED", "0")
    workshop(tmp_path)
    unchanged = record(
        tmp_path / "Черновик.md", "Система учёта.", "sb_projects: [Мастерская]\n"
    )
    original = unchanged.read_bytes()
    app.restart()
    app.sent = app.now
    app.message("/task Проветрить завтра в 09:00", 91)
    record(tmp_path / "Позднее.md", "Поздняя вставка")
    result = app.message("/search Система", 92)
    assert "не завершён" in result.text and "Система учёта" in result.text
    result = app.message("/search Мастерская", 93)
    assert (
        URL not in result.text
        and "Путь" not in visible(result)
        and "Связать" not in visible(result)
    )
    assert "🔗 Связанные материалы" not in visible(result)
    assert "нужны транзакции" not in app.message("/ask Мастерская", 94).text
    record(tmp_path / "Гид.md", "Инструкция [[Обзор]]")
    app.restart()
    hit = app.message("/search Инструкция", 95)
    app.click(hit, "Связанные заметки")
    assert URL in app.messages[-1].text
    assert unchanged.read_bytes() == original
    assert (
        sum("Проветрить" in m.text for m in app.tick("2026-10-07T09:00:00+03:00")) == 1
    )


def test_exact_address_and_repository_win_over_graph_paths(tmp_path: Path) -> None:
    record(
        tmp_path / "Точно.md",
        "Руководство",
        f"type: article\nsource_kind: github\nurl: {URL}\n",
    )
    record(tmp_path / "Идея.md", "[[Образец]]", "title: guide\ntype: project\n")
    record(tmp_path / "Образец.md", "[[Косвенная]]")
    record(tmp_path / "Косвенная.md", "Второй переход.")
    app = Scenario(tmp_path)
    for query in (URL, "guide"):
        (reply,) = search(app, "/search " + query)
        assert reply.text.index("Точно") < reply.text.index("Косвенная")
        assert "1. 🔗 Точно" in reply.text


def test_closed_mention_requires_review_and_cannot_reenter_prompt(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_chat import ChatWire
    from tests.integration.test_task_graph_write import enable, queue

    wire = ChatWire()
    app = Scenario(tmp_path, provider=wire.provider())
    enable(app)
    target = record(
        tmp_path / "Метка.md", "Описание темы.", "type: project\ntitle: ОНИКС\n"
    )
    note = record(
        tmp_path / "Камни.md", "Кварц и проект ОНИКС.", "sb_projects: [ОНИКС]\n"
    )
    record(tmp_path / "Цвет.md", "Кварц бывает розовым.")
    app.restart()
    original = note.read_bytes()
    assert "упоминает" in note.read_text()
    app.restart()
    app.message("/ai чат вкл", 1)
    app.message("/ask Кварц", 2)
    assert "ОНИКС" in str(wire.payload())
    target.write_text(
        target.read_text().replace("type: project", "type: project\nprivate: true")
    )
    app.restart()
    app.message("/ask Кварц", 3)
    assert (
        len(wire.bodies) == 2
        and "розовым" in str(wire.payload())
        and "ОНИКС" not in str(wire.payload())
    )
    review = queue(app)
    assert (
        "свер" in review.text.lower()
        and "Камни" in review.text
        and "ОНИКС" not in review.text
    )
    assert note.read_bytes() == original


def test_private_graph_excludes_public_hop_tasks_and_common_tags(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_article_plans import read

    closed = "private: true\ntags: [общее]\n"
    record(
        tmp_path / "Тайник.md", "[[Версия]] [[Публичная]]", closed + "type: project\n"
    )
    article = record(
        tmp_path / "Версия.md",
        "Текст статьи",
        closed + f"type: article\nurl: {URL}\ncomment: Моя оценка\n",
    )
    record(
        tmp_path / "Действие.md",
        "Прочитать материал",
        f"type: task\nstatus: active\nsource_id: {read(article)['id']}\nsource_link: '[[Версия]]'\n",
    )
    record(tmp_path / "Шум.md", "Другая запись", closed)
    record(tmp_path / "Публичная.md", "[[Издалека]]")
    record(tmp_path / "Издалека.md", "Лишний переход", closed)
    app = Scenario(tmp_path)
    (page,) = search(app, "/private Тайник")
    assert (
        "2 результата" in page.text and URL in page.text and "Моя оценка" in page.text
    )
    assert all(
        t not in page.text
        for t in ("Другая запись", "Лишний переход", "Прочитать материал")
    )
    app.click(page, "2. Задача")
    assert "Прочитать материал" in app.messages[-1].text
    assert "Лишний переход" in app.message("/search Тайник", 1).text
    assert "🔒 Через Публичная" in app.message("/ask Тайник", 2).text


def test_ask_respects_project_choice_and_confirmed_cost(tmp_path: Path) -> None:
    from tests.integration.test_task_chat import ChatWire

    for area in ("Лес", "Пруд"):
        record(
            tmp_path / f"{area}.md", f"[[{area}Опыт]]", "type: project\ntitle: Поход\n"
        )
        record(tmp_path / f"{area}Опыт.md", f"Маршрут {area}.")
    wire = ChatWire()
    app = Scenario(tmp_path, provider=wire.provider("15"))
    app.message("/ai чат вкл", 1)
    pick = app.message("/ask Поход", 2)
    assert "Выберите проект" in pick.text and not wire.bodies
    app.click(pick, "Проект 1")
    selected = app.messages[-1].text
    assert selected.count("Маршрут") == 1 and not wire.bodies
    workshop(tmp_path)
    app.restart()
    quote = app.message("/ask Мастерская", 3)
    assert "$15,00" in quote.text and not wire.bodies
    app.click(quote, "Продолжить")
    assert len(wire.bodies) == 1
    exhausted = app.message("/ask Мастерская", 4)
    assert (
        "Недостаточно" in exhausted.text
        and "транзакции" in exhausted.text
        and len(wire.bodies) == 1
    )


def test_private_text_matches_cannot_consume_public_graph_slots(tmp_path: Path) -> None:
    from tests.integration.test_task_chat import ChatWire

    record(tmp_path / "Побег.md", "Саженец. [[Земля]]")
    record(tmp_path / "Земля.md", "Глубина посадки.")
    wire = ChatWire()
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    app.message("/ask Побег", 2)
    before = wire.payload()
    assert "Глубина" in str(before)
    for i in range(12):
        record(tmp_path / f"Скрытый{i}.md", "Побег " * 10, "private: true\n")
    app.restart()
    app.message("/new", 3)
    app.message("/ask Побег", 4)
    assert len(wire.bodies) == 2 and before == wire.payload()


def test_unconfirmed_comparison_stays_out_of_graph_and_model(tmp_path: Path) -> None:
    from tests.integration.test_task_chat import ChatWire

    record(tmp_path / "Мастерская.md", "[[Записки]] [[Черновики]]", "type: project\n")
    record(tmp_path / "Записки.md", "[[Выбор]]")
    record(tmp_path / "Черновики.md", "[[Идея]]")
    record(tmp_path / "Идея.md", "2026-01-03 Для мастерской рассматривал SQLite.")
    record(tmp_path / "Выбор.md", "2026-03-07 Для мастерской выбрал PostgreSQL.")
    wire = ChatWire()
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    first = app.message("/ask Идея", 2)
    assert "PostgreSQL" not in first.text + str(wire.payload())
    result = app.message("/ask Мастерская", 3)
    assert "Гипотеза" in result.text and "/review" in result.text
    assert "Гипотеза" not in str(wire.payload())
    assert "SQLite" in result.text and "PostgreSQL" in result.text


def test_unresolved_plain_mention_and_wiki_alias_cannot_rank_other_text(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_chat import ChatWire

    record(tmp_path / "Чтение.md", "План занятия.")
    record(tmp_path / "Побочное.md", "Лишний текст. [[Скрыто|План]]")
    record(
        tmp_path / "Автор.md", "План согласовал ИНКОГНИТО.", "sb_people: [ИНКОГНИТО]\n"
    )
    record(
        tmp_path / "Скрыто.md",
        "Закрытая карточка.",
        "sb_entity: sb_people\ntitle: ИНКОГНИТО\nprivate: true\n",
    )
    wire = ChatWire()
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    app.message("/ask План", 2)
    assert [s["text"] for s in wire.payload()["sources"]] == ["План занятия."]


def test_disabled_graph_keeps_recovery_for_an_interrupted_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.disk import fail_directory_sync
    from tests.integration.test_task_graph_duplicates import notes, preview
    from tests.integration.test_task_graph_write import press

    vault = tmp_path / "server"
    a, b, _ = notes(vault)
    app = Scenario(vault)
    plan = preview(app)
    with fail_directory_sync(vault, OSError()):
        stopped = press(app, plan, "Подтвердить объединение")
    assert "приостановлена" in stopped.text
    monkeypatch.setenv("GRAPH_ENABLED", "0")
    app.restart()
    review = app.message("/review", 1200)
    assert "Дубликаты" not in visible(review)
    history = press(app, review, "История объединений")
    restored = press(app, history, "Продолжить")
    assert "Объединено" in restored.text and not b.exists()
    assert a.read_text().count("## Объединение") == 1


def test_chat_uses_graph_passages_after_capture_headings(tmp_path: Path) -> None:
    import asyncio

    from tests.integration.article_site import process
    from tests.integration.test_task_chat import ChatWire
    from tests.integration.test_task_forwards import CHANNEL
    from tests.test_capture import incoming

    wire = ChatWire()
    app = Scenario(tmp_path, provider=wire.provider())
    post = "В каталоге появился индекс деталей."
    app.feed(incoming(text=post, forward_origin=CHANNEL, message_id=1))
    assert asyncio.run(process(app))
    (forward,) = tmp_path.rglob("*.md")
    article = "Поиск работает по размерам."
    record(
        tmp_path / "Обзор.md",
        f"# Обзор\n\n## Описание\n\n{article} [[Скрыто|ЗАКРЫТЫЙ]]",
        f"type: article\nurl: {URL}\n",
    )
    record(tmp_path / "Скрыто.md", "Чужая ссылка", "private: true\n")
    record(
        tmp_path / "Технология.md",
        "## Мои заметки\n\n[[Обзор]]",
        "sb_entity: sb_technologies\n",
    )
    record(
        tmp_path / "Стенд.md",
        f"Детали. [[Технология]] [[{forward.relative_to(tmp_path).with_suffix('')}]]",
        "type: project\n",
    )
    app.restart()
    app.message("/ai чат вкл", 2)
    result = app.message("/ask Стенд", 3)
    assert URL in [e.url for e in result.entities or []]
    texts = {s["text"] for s in wire.payload()["sources"] if s["author"] == "источник"}
    assert texts == {article, post}
    assert "ЗАКРЫТЫЙ" not in str(wire.bodies) and "## Мои заметки" not in str(
        wire.bodies
    )


def test_long_link_cannot_rank_or_disclose_private_target(tmp_path: Path) -> None:
    from tests.integration.test_task_chat import ChatWire

    record(tmp_path / "Private Location/КВАРЦ.md", "Недоступно", "private: true\n")
    record(
        tmp_path / "Открытый.md",
        "ok " * 394 + "[[Private Location/КВАРЦ|" + "word " * 110 + "]]",
    )
    wire = ChatWire()
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    app.message("/ask Посоветуй Location", 2)
    assert wire.payload()["sources"] == [] and "КВАРЦ" not in str(wire.bodies)
