"""Stage 7, AC-23. One workshop from capture to two independent recoveries."""

import asyncio
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from shutil import copy2, copytree
from threading import Event
from unittest.mock import patch

import psycopg
import pytest

from tests.integration.article_site import download, process, response
from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_article_plans import linked_plan, read
from tests.integration.test_task_chat import ChatWire
from tests.integration.test_task_forwards import CHANNEL
from tests.integration.test_task_graph_cards import cards
from tests.integration.test_task_graph_duplicates import duplicates
from tests.integration.test_task_graph_hypotheses import hypotheses
from tests.integration.test_task_graph_navigation import step
from tests.integration.test_task_graph_write import enable, history, press, settings
from tests.integration.test_task_knowledge_search import approve
from tests.integration.test_task_search import record, search
from tests.integration.test_task_search_semantic import Topics
from tests.test_capture import incoming

pytestmark = pytest.mark.usefixtures("database", "offline_ai")

URL = "http://example.test/vector"
COMMENT = "Моя мысль — сверить индексы"


def test_workshop_graph_and_recovery(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    database: psycopg.Connection[tuple[object, ...]],
) -> None:
    monkeypatch.setattr("second_brain.embeddings.configured", lambda _: Topics())
    vault = tmp_path / "server" / "Vault"
    vault.mkdir(parents=True)
    wire = ChatWire()
    app = Scenario(vault, provider=wire.provider())
    app.sent = app.now
    enable(app)
    approve(app, "#Python")
    plan = linked_plan(app, f"{URL}\n{COMMENT}\nПрочитать завтра вечером")
    app.click(plan, "Сохранить статью и задачу")
    html = "<article><h1>Индекс каталога</h1><p>Технология pgvector ускоряет поиск по каталогу.</p></article>"
    assert len(download(app, lambda _: response(html))) == 1
    receipt = app.messages[-1]
    assert "Статья сохранена" in receipt.text and "Задача сохранена" in receipt.text
    (article,) = (vault / "02 Материалы/Статьи").glob("*.md")
    (task,) = (vault / "04 Задачи").glob("*.md")
    assert read(article)["url"] == URL
    assert read(task)["source_id"] == read(article)["id"]
    assert read(task)["source_link"] == f"[[02 Материалы/Статьи/{article.stem}]]"
    forwarded = incoming(
        text=f"Технология pgvector ускоряет поиск по каталогу. {URL}",
        message_id=3,
        date=app.sent,
        forward_origin=CHANNEL,
    )
    app.feed(forwarded)
    assert asyncio.run(process(app))
    app.feed(forwarded)
    assert not asyncio.run(process(app))
    (copy,) = (vault / "02 Материалы/Telegram").glob("*.md")
    assert URL in copy.read_text()

    project = record(
        vault / "Проекты/Мастерская.md",
        "Сборка каталога.",
        "type: project\ntitle: Мастерская\n",
    )
    app.message(
        "/note Технология pgvector у меня заработала после настройки индекса.", 4
    )
    (note,) = (vault / "Inbox").glob("*.md")
    app.restart()
    group = app.message("/review", 5)
    assert "pgvector" in group.text, visible(group)
    press(app, group, "Принять")
    app.restart()
    for path in (article, copy, note):
        assert read(path)["sb_technologies"] == ["pgvector"]
    assert not cards(vault)

    project.write_text(
        project.read_text() + "\nТехнология pgvector упрощает подбор деталей."
    )
    app.restart()
    group = app.message("/review", 6)
    assert "pgvector" in group.text and not cards(vault)
    press(app, group, "Принять")
    app.restart()
    assert read(project)["sb_technologies"] == ["pgvector"]
    (card,) = cards(vault)
    assert read(card)["title"] == "pgvector"
    for path in (article, copy, note, project):
        assert f"[[{path.relative_to(vault).with_suffix('')}]]" in card.read_text(), (
            card.read_text()
        )
    receipt = next(
        m for m in reversed(app.messages) if app.ids[id(m)] == app.ids[id(receipt)]
    )
    # The receipt pre-dates the approved mentions. Refresh its original view.
    page = step(app, receipt, "🔗 Связанные материалы · 1")
    assert "устарел" in page.text
    page = step(app, page, "Обновить")
    assert "pgvector · упоминает" in page.text and "Мастерская" not in page.text
    technology = step(app, page, "pgvector")
    why = step(app, technology, "Почему связаны?")
    assert "Индекс каталога → упоминает → pgvector" in why.text
    technology = step(app, why, "Назад")
    related = step(app, technology, "🔗 Связанные материалы · 4")
    assert "Мастерская · упоминается в" in related.text
    workshop = step(app, related, "Мастерская")
    assert "🔗 Связанные материалы · 1" in visible(workshop)
    why = step(app, workshop, "Почему связаны?")
    assert "Мастерская → упоминает → pgvector" in why.text
    start = step(app, why, "К исходной записи")
    assert URL in start.text and COMMENT in start.text
    page = step(app, start, "🔗 Связанные материалы · 2")
    reading = step(app, page, "Прочитать статью")
    assert URL in reading.text and "Выполнено" in visible(reading)

    first = "2026-01-03 Для мастерской рассматривал SQLite."
    second = "2026-03-07 Для мастерской выбрал PostgreSQL."
    record(vault / "Вариант.md", first)
    record(vault / "Выбор.md", second)
    app.restart()
    comparison = hypotheses(app)
    assert comparison.text.index(first) < comparison.text.index(second)
    assert all(
        t in comparison.text
        for t in ("Гипотеза", "Вариант", "Решение", "03.01.2026", "07.03.2026")
    )
    assert "противореч" not in comparison.text.lower()
    press(app, comparison, "Отклонить")
    assert "Нет гипотез" in hypotheses(app).text
    assert "мастерск" not in article.read_text().lower()
    find_article(app)
    assert not wire.bodies
    check_chat_scope(app, wire)

    desktop = copytree(vault, tmp_path / "desktop" / "Vault")
    local = desktop / card.relative_to(vault)
    original = card.read_bytes()
    removed = next(
        s for s in local.read_text().splitlines() if "упоминается в [[Inbox/" in s
    )
    local.write_text(
        local.read_text().replace(removed + "\n", "") + "\nУточнение владельца.\n"
    )
    assert card.read_bytes() == original
    conflict = card.with_suffix(".sync-conflict-20261006-093000-DESKTOP.md")
    copy2(card, conflict)
    copy2(local, card)
    app.restart()
    assert conflict.read_bytes() == original and card.read_bytes() == local.read_bytes()
    conflict.unlink()
    app.restart()
    note.write_text(note.read_text() + "\nПовторная проверка индекса.\n")
    app.restart()
    assert card.read_bytes() == local.read_bytes() and removed not in card.read_text()
    assert read(note)["sb_technologies"] == ["pgvector"]

    assert "Потрачено $0,20" in app.message("/budget", 20).text
    merge_log = merge_and_undo(app)
    reminder_during_scan(app, card, task)
    budget = app.message("/budget", 21).text
    assert "Потрачено $0,20" in budget and len(wire.bodies) == 2
    card_id = str(read(card)["id"])
    verify_graph(app, card_id)
    change = history(app)
    assert "Монтаж" in change.text and "Отменить" in visible(change)
    original_files = files(vault)
    clean_path = copytree(vault, tmp_path / "clean" / "Vault")
    database.execute("ALTER DATABASE recovery RENAME TO saved_graph")
    database.execute("CREATE DATABASE recovery")
    try:
        clean = Scenario(clean_path, provider=wire.provider())
        clean.now = clean.sent = app.now
        verify_graph(clean, card_id)
        mode = settings(clean)
        assert "Только чтение" in mode.text and "История сверена" in visible(mode)
        assert "нет доступных изменений" in history(clean).text
        assert (
            "Оригиналы восстановлены"
            not in press(clean, duplicates(clean), "История").text
        )
        assert first in hypotheses(clean).text
        assert files(clean_path) == original_files
    finally:
        database.execute("DROP DATABASE recovery")
        database.execute("CREATE DATABASE recovery TEMPLATE saved_graph")
        database.execute("DROP DATABASE saved_graph")

    app.restart()
    verify_graph(app, card_id)
    assert files(vault) == original_files
    assert "Автоматически" in settings(app).text
    assert visible(history(app)) == visible(change)
    assert press(app, duplicates(app), "История").text == merge_log
    assert "Нет гипотез" in hypotheses(app).text
    note.write_text(note.read_text() + "\nНастроил второй индекс.\n")
    app.restart()
    assert removed not in card.read_text() and read(note)["sb_technologies"] == [
        "pgvector"
    ]
    assert app.message("/budget", 22).text == budget and len(wire.bodies) == 2
    assert all(
        t not in str(wire.bodies) + caplog.text
        for t in ("Образец", "Микрометр", "ВИНТОРЕЗНАЯ", "КАЛИБРОВКА")
    )


def files(vault: Path) -> dict[Path, bytes]:
    return {p.relative_to(vault): p.read_bytes() for p in vault.rglob("*.md")}


def verify_graph(app: Scenario, card_id: str) -> None:
    (card,) = cards(app.vault)
    assert str(read(card)["id"]) == card_id and read(card)["title"] == "pgvector"
    links = [
        line for line in card.read_text().splitlines() if "упоминается в [[" in line
    ]
    assert len(links) == 4
    for line in links:
        path = line.split("[[", 1)[1].split("]]", 1)[0]
        assert str(read(app.vault / f"{path}.md")["id"]) in line

    (article,) = search(app, "/search сверить индексы")
    assert URL in article.text, visible(article)
    page = step(app, article, "🔗 Связанные материалы · 2")
    assert (
        "Прочитать статью · поручение по материалу" in page.text
        and "pgvector · упоминает" in page.text
    )
    task = step(app, page, "Прочитать статью")
    source = step(app, task, "🔗 Связанные материалы · 1")
    assert "Индекс каталога · задача по материалу" in source.text
    article = step(app, source, "Индекс каталога")
    page = step(app, article, "🔗 Связанные материалы · 2")
    technology = step(app, page, "pgvector")
    assert "Уточнение владельца." in technology.text
    page = step(app, technology, "🔗 Связанные материалы · 4")
    assert page.text.count(" · упоминается в") == 4
    assert all(
        t in page.text
        for t in (
            "Мастерская",
            "Монтаж",
            "Индекс каталога",
            "Пересылки",
            "Технология pgvector",
        )
    )
    assert "Заметка ·" not in page.text
    project = step(app, page, "Мастерская")
    related = step(app, project, "🔗 Связанные материалы · 2")
    assert "🔒 Образец · ссылка из записи" in related.text
    bridge = step(app, related, "Образец")
    linked = step(app, bridge, "🔗 Связанные материалы · 2")
    assert "Мастерская · ссылается на" in linked.text
    assert "Микрометр · ссылается на" in linked.text
    assert "КАЛИБРОВКА" in step(app, linked, "Микрометр").text
    verify_reference(app, "Опыт")


def reminder_during_scan(app: Scenario, card: Path, task: Path) -> None:
    due = datetime.fromisoformat(str(read(task)["due"]) + "+03:00")
    assert due == datetime.fromisoformat("2026-10-07T20:00+03:00")
    assert not app.tick((due - timedelta(seconds=1)).isoformat())
    worker = Scenario(app.vault, provider=app.provider)
    worker.now = app.now
    record(
        app.vault / "Монтаж.md",
        "Технология pgvector находит чертежи.",
        "sb_technologies: [pgvector]\n",
    )
    link = "упоминается в [[Монтаж]]"
    started, release = Event(), Event()
    sync = os.fsync

    def stall(fd: int) -> None:
        if (
            not started.is_set()
            and stat.S_ISREG(os.fstat(fd).st_mode)
            and link.encode() in Path(f"/proc/self/fd/{fd}").read_bytes()
        ):
            started.set()
            assert release.wait(15)
        sync(fd)

    with patch("os.fsync", stall), ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(worker.restart)
        try:
            assert started.wait(15) and link not in card.read_text()
            (alarm,) = app.tick(due.isoformat(), workers=2)
            assert "Прочитать статью" in alarm.text and "Открыть задачу" in visible(
                alarm
            )
        finally:
            release.set()
        future.result()
    assert link in card.read_text()
    app.sent = app.now
    app.restart()
    assert not app.tick((due + timedelta(minutes=1)).isoformat())
    assert URL in press(app, alarm, "Открыть задачу").text


def merge_and_undo(app: Scenario) -> str:
    shared = "https://example.test/workbench"
    first = record(app.vault / "Замер.md", f"Допуск на резку {shared}")
    second = record(app.vault / "Опыт.md", f"Подгонка деталей {shared}")
    reference = record(app.vault / "Протокол.md", "Результат сборки [[Опыт|пример]]")
    app.restart()
    original = files(app.vault)
    queue = duplicates(app)
    assert "Один источник" in queue.text and "Замер + Опыт" in queue.text, visible(
        queue
    )
    compare = (
        "Сравнить · Замер + Опыт" if "Сравнить ·" in visible(queue) else "Сравнить"
    )
    pair = press(app, queue, compare)
    assert all(t in pair.text for t in (shared, "Допуск на резку", "Подгонка деталей"))
    choose = press(app, pair, "Объединить")
    plan = press(app, choose, "Основная · Замер")
    assert "[[Замер|пример]]" in plan.text and "Протокол.md" in plan.text, plan.text
    assert files(app.vault) == original
    assert "Объединено" in press(app, plan, "Подтвердить объединение").text
    assert not second.exists() and "[[Замер|пример]]" in reference.read_text()
    assert all(
        t in first.read_text() for t in (shared, "Допуск на резку", "Подгонка деталей")
    )
    merged = files(app.vault)
    app.restart()
    assert "Объединено" in press(app, plan, "Подтвердить объединение").text
    assert files(app.vault) == merged
    verify_reference(app, "Замер")
    undo = press(app, duplicates(app), "История")
    assert "Объединено · Замер.md" in undo.text
    assert "Оригиналы восстановлены" in press(app, undo, "Отменить").text
    assert files(app.vault) == original
    verify_reference(app, "Опыт")
    result = press(app, duplicates(app), "История")
    assert "Оригиналы восстановлены · Замер.md" in result.text
    return result.text


def verify_reference(app: Scenario, target: str) -> None:
    (protocol,) = search(app, "/search Результат сборки")
    page = step(app, protocol, "🔗 Связанные материалы · 1")
    assert f"{target} · ссылается на" in page.text
    assert "Подгонка деталей" in step(app, page, target).text


def find_article(app: Scenario) -> None:
    (page,) = search(app, "/search Мастерская")
    assert "Через технологию pgvector" in page.text and URL in page.text, visible(page)
    title = next(
        line for line in page.text.splitlines() if "🔗 Индекс каталога" in line
    )
    index = title.split(".", 1)[0]
    path = step(app, page, f"{index}. Путь")
    assert "Мастерская → упоминает → pgvector" in path.text
    assert "Индекс каталога → упоминает → pgvector" in path.text
    found = step(app, path, "Открыть материал")
    assert URL in found.text and COMMENT in found.text
    assert "Сборка каталога." in step(app, found, "К исходной записи").text


def check_chat_scope(app: Scenario, wire: ChatWire) -> None:
    record(app.vault / "Микрометр.md", "КАЛИБРОВКА прибора.")
    app.restart()
    app.message("/ai чат вкл", 7)
    assert "Потрачено $0,00" in app.message("/budget", 8).text
    question = "/ask Мастерская"
    app.message(question, 9)
    assert len(wire.bodies) == 1
    assert "Технология pgvector ускоряет поиск по каталогу." in {
        s["text"] for s in wire.payload()["sources"]
    }
    assert "Потрачено $0,10" in app.message("/budget", 10).text

    record(
        app.vault / "Образец.md",
        "ВИНТОРЕЗНАЯ проба. [[Проекты/Мастерская]] [[Микрометр]]",
        "private: true\n",
    )
    app.restart()
    (page,) = search(app, "/search Мастерская")
    assert "🔒" in page.text and "Образец" in page.text, visible(page)
    app.message("/new", 11)
    request = incoming(text=question, date=app.sent, message_id=12)
    app.feed(request)
    answer = app.messages[-1]
    more = press(app, answer, "Подробнее")
    assert "🔒" in more.text and "КАЛИБРОВКА" in more.text, more.text
    count = len(app.messages)
    app.feed(request)
    assert len(app.messages) == count
    assert len(wire.bodies) == 2 and wire.bodies[0] == wire.bodies[1]
    assert "Потрачено $0,20" in app.message("/budget", 13).text
