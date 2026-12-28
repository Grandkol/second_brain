import asyncio
from datetime import timedelta
from pathlib import Path
from shutil import copytree
from unittest.mock import patch

import pytest
from aiogram.methods import SendMessage
from aiogram.types import User

from tests.integration.article_site import download, process, response
from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_albums import part, photo
from tests.integration.test_task_article_plans import read
from tests.integration.test_task_forwards import HIDDEN
from tests.integration.test_task_privacy import Recognizer
from tests.integration.test_task_sources import REPO
from tests.test_capture import OWNER, incoming

pytestmark = pytest.mark.usefixtures("database")


def menu(app: Scenario) -> SendMessage:
    me = User(id=app.bot.id, is_bot=True, first_name="Test")
    with patch.object(app.bot, "me", return_value=me):
        return app.message("/menu")


def test_manual_capture_only_counts_new_material(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    panel = menu(app)
    assert "Индивидуальные ответы" in panel.text
    app.click(panel, "Начать сбор", sender=OWNER + 1)
    app.click(panel, "Начать сбор", group=True)
    app.feed(incoming(forward_origin=HIDDEN, text="До начала", message_id=3))
    assert "Пересылка принята" in app.messages[-1].text
    app.click(panel, "Начать сбор")
    active = app.messages[-1]
    assert "Завершить сбор" in visible(active)
    assert asyncio.run(process(app))
    assert "сохранена" in app.messages[-1].text
    before = len(app.messages)
    update = incoming(forward_origin=HIDDEN, text="Новый материал", message_id=4)
    app.feed(update)
    app.restart()
    assert asyncio.run(process(app))
    app.feed(update)
    assert len(app.messages) == before
    assert "Материалов — 1" in menu(app).text
    app.click(active, "Завершить сбор")
    report = app.messages[-1]
    assert "Сбор завершён · 1 материал" in report.text
    assert "Сохранено — 1" in report.text
    app.click(active, "Завершить сбор")
    app.restart()
    assert sum("Сбор завершён" in m.text for m in app.messages) == 1


def test_expiration_at_ten_minutes_after_last_new_input(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.click(menu(app), "Начать сбор")
    active = app.messages[-1]
    app.now += timedelta(minutes=10)
    app.restart()
    assert app.messages[-1] is active
    app.click(menu(app), "Начать сбор")
    app.now += timedelta(minutes=1)
    first = incoming(message_id=3, text="До границы", forward_origin=HIDDEN)
    app.feed(first)
    assert asyncio.run(process(app))
    app.now += timedelta(minutes=9, seconds=59)
    app.feed(first)
    app.restart()
    assert "Идёт сбор" in menu(app).text
    app.click(app.messages[-1], "Ход работы")
    assert "Сохранено — 1" in app.messages[-1].text
    app.now += timedelta(seconds=1)
    app.feed(incoming(message_id=4, text="На границе", forward_origin=HIDDEN))
    assert "Пересылка принята" in app.messages[-1].text
    app.restart()
    reports = [m for m in app.messages if "Сбор завершён" in m.text]
    assert len(reports) == 1 and "1 материал" in reports[0].text


def test_quiet_local_time_change_downtime_and_manual_override(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/settings 10:00 Asia/Tokyo", 4)
    app.click(menu(app), "Тихий режим")
    assert "21:00" in visible(app.messages[-1])
    app.click(app.messages[-1], "Включить в 21:00")
    app.feed(incoming(message_id=5, text="Утро", forward_origin=HIDDEN))
    app.message("/quiet 19:45", 6)
    app.restart()
    assert "19:45" in menu(app).text
    app.click(app.messages[-1], "Начать сбор")
    active = app.messages[-1]
    app.feed(incoming(message_id=7, text="Разовый", forward_origin=HIDDEN))
    app.click(active, "Завершить сбор")
    assert "Сбор завершён · 1 материал" in app.messages[-1].text
    app.feed(incoming(message_id=8, text="Вечер", forward_origin=HIDDEN))
    app.tick("2026-10-06T10:44:59Z")
    app.restart()
    assert not any("Итог дня" in m.text for m in app.messages)
    app.now += timedelta(days=2, seconds=1)
    app.restart()
    app.restart()
    assert len([m for m in app.messages if "Итог дня · 2 материала" in m.text]) == 1
    app.click(menu(app), "Отчёты")
    assert "День · 06.10.2026 19:45 · 2 материала" in app.messages[-1].text
    app.click(app.messages[-1], "Предыдущий отчёт")
    assert "Сеанс" in app.messages[-1].text
    assert "19:45" in menu(app).text
    app.feed(incoming(message_id=9, text="Позже", forward_origin=HIDDEN))
    app.click(menu(app), "Тихий режим")
    app.click(app.messages[-1], "Отключить тихий режим")
    assert "Итог дня · 1 материал" in app.messages[-1].text
    assert "Индивидуальные ответы" in menu(app).text


def test_three_forwards_offer_without_switching_or_retroactive_count(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)

    def forward(n: int, album: str | None = None) -> None:
        app.feed(
            incoming(
                text=f"Материал {n}",
                forward_origin=HIDDEN,
                message_id=n,
                media_group_id=album,
            )
        )

    forward(1)
    app.now += timedelta(seconds=61)
    forward(2, "A")
    forward(3, "A")
    forward(2, "A")
    app.message("/save_private", 4)
    forward(5)
    forward(6)
    assert not any("Начать сбор" in visible(m) for m in app.messages)
    app.restart()
    app.now += timedelta(seconds=59)
    forward(7)
    offer = app.messages[-1]
    assert "Начать сбор" in visible(offer)
    forward(8)
    assert "Пересылка принята" in visible(app.messages[-1])
    assert sum("Начать сбор" in visible(m) for m in app.messages) == 1
    app.now += timedelta(seconds=2)
    forward(9)
    assert "Начать сбор" in visible(app.messages[-1])
    app.click(offer, "Начать сбор")
    assert "Материалов — 0" in app.messages[-1].text


def test_post_album_repository_and_video_report(tmp_path: Path) -> None:

    server = tmp_path / "server"
    server.mkdir()
    fast = Recognizer()
    app = Scenario(server, fast=fast)
    app.sent = app.now = app.now.replace(hour=18, minute=0)
    app.message(REPO, 1)
    download(
        app,
        lambda _: response(
            '<meta property="og:description" content="Camera"><div id="readme"><article class="markdown-body">Guide</article></div>'
        ),
    )
    video = "http://www.youtube.com/watch?v=Qr4mnop3456"
    app.click(menu(app), "Начать сбор")
    active = app.messages[-1]
    app.feed(incoming(text="Пост", forward_origin=HIDDEN, message_id=3))
    with patch.object(app.bot, "download", side_effect=photo):
        for i in range(4, 7):
            app.feed(part(i, "album"))
        app.now += timedelta(seconds=3)
        assert asyncio.run(process(app)) and asyncio.run(process(app))
    assert app.messages[-1] is active
    plan = app.message(REPO + "\n" + video, 7)
    assert REPO in plan.text and video in plan.text
    app.click(plan, "Сохранить выбранные")
    app.click(plan, "Сохранить выбранные")
    app.restart()
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        assert asyncio.run(process(app))
    question = app.messages[-1]
    assert "Ссылка и версии" in visible(question)
    app.click(question, "Ссылка и версии")
    assert "Guide" not in app.messages[-1].text and REPO in app.messages[-1].text
    opened = app.messages[-1]
    download(
        app,
        lambda _: response(
            '<meta property="og:title" content="Night sky"><meta property="og:description" content="Guide to stars"><link itemprop="name" content="Garden videos">'
        ),
    )
    assert app.messages[-1] is opened
    app.now = app.now.replace(minute=3, second=0)
    app.click(active, "Завершить сбор")
    report = app.messages[-1]
    assert "Сбор завершён · 4 материала" in report.text
    assert "Сохранено — 3 · Совпадений — 1" in report.text
    assert "Ошибок — 0 · Нужен выбор — 0" in report.text
    assert "Конспекты" not in report.text
    assert "Расходы на AI" not in report.text
    app.click(report, "Показать совпадения")
    assert "Совпадение" in app.messages[-1].text
    app.click(report, "Открыть материалы")
    details = app.messages[-1]
    for i, marker in enumerate(("Пост", "Небо", REPO, video), 1):
        label = "Открыть материал" if i < 3 else "Ссылка и версии"
        app.click(details, f"{i}. {label}")
        assert marker in app.messages[-1].text
    app.click(active, "Завершить сбор")
    app.restart()
    desktop = copytree(server, tmp_path / "desktop")
    materials = list((desktop / "02 Материалы").rglob("*.md"))
    assert len(materials) == 4
    (album,) = [p for p in materials if "Небо" in p.read_text()]
    assert str(read(album)["body"]).count("Небо") == 3
    assert len(list(desktop.rglob("*.png"))) == 3
    assert any("Только описание и метаданные" in p.read_text() for p in materials)

    late = part(8, "album", "После отчёта")
    app.feed(late)
    app.click(app.messages[-1], "Сравнить дополнение")
    with patch.object(app.bot, "download", side_effect=photo):
        assert asyncio.run(process(app))
    review = app.messages[-1]
    app.click(review, "Добавить к альбому")
    app.restart()
    app.feed(late)
    app.click(review, "Добавить к альбому")
    assert not asyncio.run(process(app))
    assert "После отчёта" not in album.read_text()
    copytree(server, desktop, dirs_exist_ok=True)
    assert read(album)["version"] == 2 and album.read_text().count("После отчёта") == 1
    (archive,) = (desktop / "09 Архив").rglob("v1.md")
    assert read(archive)["source_id"] == read(album)["id"]
    assert "После отчёта" not in archive.read_text()
    app.click(menu(app), "Отчёты")
    assert "18:03 · 4 материала" in app.messages[-1].text
    assert "Сохранено — 3 · Совпадений — 1" in app.messages[-1].text
    app.click(report, "Открыть материалы")
    app.click(app.messages[-1], "2. Открыть материал")
    assert "После отчёта" in app.messages[-1].text
    app.click(app.messages[-1], "История версий")
    app.click(app.messages[-1], "Версия 1")
    assert (
        "Небо" in app.messages[-1].text and "После отчёта" not in app.messages[-1].text
    )
    assert not fast.calls
    assert sum("Сбор завершён" in m.text for m in app.messages) == 1


def test_slow_page_warnings_and_decision_after_report(tmp_path: Path) -> None:
    from tests.disk import fail_directory_sync
    from tests.integration.article_site import site
    from tests.integration.test_task_article_images import HTTP

    app = Scenario(tmp_path)
    app.message("/task 2026-10-06 в 01:30 звонок", 1)
    app.click(menu(app), "Начать сбор")
    active = app.messages[-1]
    app.message(HTTP, 2)
    app.restart()
    assert app.messages[-1] is active
    download(app, lambda _: response(status=503))
    assert "Сохранена только ссылка" in app.messages[-1].text
    app.feed(part(3, "failed", ""))
    app.feed(part(4, "partial", "Неполная"))
    app.now += timedelta(seconds=3)
    with patch.object(app.bot, "download", side_effect=OSError("marker")):
        assert asyncio.run(process(app))
        assert "Нет доступного содержимого" in app.messages[-1].text
        assert asyncio.run(process(app))
        assert "Пропущено вложение" in app.messages[-1].text
    app.message(HTTP, 5)
    assert asyncio.run(process(app))
    question = app.messages[-1]
    assert "Ссылка и версии" in visible(question)
    app.message(HTTP + "/slow", 6)
    assert app.messages[-1] is question

    async def run() -> None:
        gate = asyncio.Event()
        async with (
            asyncio.timeout(8),
            site(
                lambda _: response("<article>Поздний текст</article>"), gate=gate
            ) as requests,
        ):
            task = asyncio.create_task(process(app))
            while not requests:
                await asyncio.sleep(0.01)
            await asyncio.to_thread(app.message, "/tasks", 7)
            assert "звонок" in visible(app.messages[-1])
            await asyncio.to_thread(app.message, "/task", 8)
            assert "Что нужно сделать" in app.messages[-1].text
            folder = tmp_path / "Inbox"
            folder.mkdir(exist_ok=True)
            with fail_directory_sync(folder, OSError("disk")):
                await asyncio.to_thread(app.message, "/note Проверка", 9)
            assert "Не удалось" in app.messages[-1].text
            await asyncio.to_thread(app.click, active, "Завершить сбор")
            report = app.messages[-1]
            assert "5 материалов" in report.text
            assert "Сохранено — 2 · Совпадений — 0" in report.text
            assert "Ошибок — 1 · Нужен выбор — 1" in report.text
            assert "В работе — 1" in report.text
            await asyncio.to_thread(app.click, report, "Открыть материалы")
            details = app.messages[-1]
            assert "Закладка" in details.text and "Неполная запись" in details.text
            assert "Повторить вложения" in visible(details)
            await asyncio.to_thread(app.click, question, "Ссылка и версии")
            alerts = await asyncio.to_thread(app.tick, "2026-10-05T22:30Z")
            assert len(alerts) == 1 and "звонок" in alerts[0].text
            assert not task.done()
            gate.set()
            assert await task
            await asyncio.to_thread(app.click, report, "Открыть материалы")
            assert (
                "Совпадение" in app.messages[-1].text
                and "В работе" not in app.messages[-1].text
            )

    asyncio.run(run())
    assert sum("Сбор завершён" in m.text for m in app.messages) == 1


def test_private_reports_and_old_buttons_recheck_folders(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.click(menu(app), "Начать сбор")
    active = app.messages[-1]
    app.feed(incoming(text="Открытый пост", forward_origin=HIDDEN, message_id=2))
    assert asyncio.run(process(app))
    app.message("/save_private", 3)
    app.feed(incoming(text="PrivateMarker", forward_origin=HIDDEN, message_id=4))
    assert asyncio.run(process(app))
    assert "Материалов — 1" in menu(app).text
    app.message("/private_on", 5)
    assert "Материалов — 1" in menu(app).text
    app.click(active, "Завершить сбор")
    ordinary, locked = app.messages[-2:]
    assert "Сбор завершён · 1 материал" in ordinary.text and "🔒" not in ordinary.text
    assert "🔒 Сбор завершён · 1 материал" in locked.text
    app.click(locked, "Открыть материалы")
    app.click(app.messages[-1], "1. Открыть материал")
    assert "PrivateMarker" in app.messages[-1].text
    app.message("/private_off", 6)
    app.click(locked, "Открыть материалы")
    assert "1." not in visible(app.messages[-1])
    app.click(ordinary, "Открыть материалы")
    assert "Открытый пост" in app.messages[-1].text and "PrivateMarker" not in visible(
        app.messages[-1]
    )
    (tmp_path / "02 Материалы" / ".private").touch()
    app.click(ordinary, "Открыть материалы")
    assert "Открытый пост" not in visible(app.messages[-1]) and "1." not in visible(
        app.messages[-1]
    )


@pytest.mark.parametrize("failure", ["rejected", "unknown", "confirmed"])
def test_report_delivery_is_recovered_only_by_explicit_request(
    tmp_path: Path, failure: str
) -> None:
    from aiogram import Bot
    from aiogram.exceptions import TelegramBadRequest

    app = Scenario(tmp_path)
    app.click(menu(app), "Начать сбор")
    active = app.messages[-1]
    app.feed(incoming(text="Проверка доставки", forward_origin=HIDDEN, message_id=2))
    assert asyncio.run(process(app))
    exchange = app.exchange
    attempts = []

    async def transport(bot: Bot, method: object, **kwargs: object) -> object:
        if isinstance(method, SendMessage) and "Сбор завершён" in method.text:
            attempts.append(method)
            if failure == "unknown":
                raise OSError("test interrupted transport")
            if failure == "rejected":
                raise TelegramBadRequest(method, "test rejection")
        return await exchange(bot, method, **kwargs)

    with patch.object(app, "exchange", side_effect=transport):
        app.click(active, "Завершить сбор")
        app.restart()
        app.restart()
    assert len(attempts) == 1
    app.click(menu(app), "Отчёты")
    history = app.messages[-1]
    assert "Сохранено — 1" in history.text
    if failure == "confirmed":
        assert "Отправить повторно" not in visible(history)
        return
    assert (
        "Доставка не подтверждена" if failure == "unknown" else "Telegram отклонил"
    ) in history.text
    app.click(history, "Отправить повторно", sender=OWNER + 1)
    assert app.messages[-1] is history
    app.click(history, "Отправить повторно")
    assert "Сбор завершён" in app.messages[-1].text
    app.click(history, "Отправить повторно")
    app.restart()
    assert sum("Сбор завершён" in m.text for m in app.messages) == 1


def test_replayed_controls_and_single_plan_disk_failure(tmp_path: Path) -> None:
    from tests.disk import fail_directory_sync
    from tests.integration.test_task_article_images import illustrated
    from tests.integration.test_task_article_recovery import MESSAGE

    app = Scenario(tmp_path)
    start = menu(app)
    app.click(start, "Начать сбор")
    active = app.messages[-1]
    app.click(app.message(MESSAGE, 2), "Статья и отдельная заметка")
    confirmation = app.messages[-1]
    app.click(confirmation, "Сохранить статью, заметку и задачу")
    app.restart()
    assert app.messages[-1] is confirmation
    folder = tmp_path / "04 Задачи"
    folder.mkdir()
    with fail_directory_sync(folder, OSError("disk")):
        download(app, illustrated)
    assert "Не удалось завершить сохранение" in app.messages[-1].text
    app.click(active, "Завершить сбор")
    report = app.messages[-1]
    assert "Ошибок — 1" in report.text and "Сохранено — 0" in report.text
    app.click(report, "Показать ошибки")
    assert "перезапустите" in app.messages[-1].text
    app.restart()
    assert not download(app, illustrated)
    app.click(report, "Открыть материалы")
    assert "Сохранено" in app.messages[-1].text
    app.click(start, "Начать сбор")
    assert "Индивидуальные ответы" in menu(app).text
    app.message("/quiet 19:25", 3)
    app.message("/quiet 18:20", 4)
    app.message("/quiet 19:25", 3)
    assert "18:20" in menu(app).text


def test_daily_clock_follows_timezone_and_concurrent_ticks(tmp_path: Path) -> None:
    from second_brain.capture_reports import send_reports
    from second_brain.task_versions import TaskSession
    from tests.integration.scenario import DB

    app = Scenario(tmp_path)
    app.message("/quiet 21:00", 1)
    app.message("/settings 10:00 Asia/Tokyo", 2)
    assert "21:00 · Asia/Tokyo" in menu(app).text
    app.feed(incoming(text="За день", forward_origin=HIDDEN, message_id=3))
    app.now = app.now.replace(hour=15, minute=0)
    app.feed(incoming(text="Следующий день", forward_origin=HIDDEN, message_id=4))
    session = TaskSession(DB, tmp_path, app.bot.id, OWNER)

    async def tick() -> None:
        with patch.object(app.bot.session, "make_request", side_effect=app.exchange):
            await asyncio.gather(
                *(send_reports(app.bot, session, app.now) for _ in range(2))
            )

    asyncio.run(tick())
    app.restart()
    assert sum("Итог дня · 1 материал" in m.text for m in app.messages) == 1
    assert "Материалов — 1" in menu(app).text


def test_report_post_keeps_projects_thought_and_reading_reminder(
    tmp_path: Path,
) -> None:
    from uuid import uuid4

    server = tmp_path / "server"
    projects = server / "03 Проекты"
    projects.mkdir(parents=True)
    links = {"Сад": str(uuid4()), "Лес": str(uuid4())}
    for name, key in links.items():
        (projects / f"{name}.md").write_text(f"---\nid: {key}\n---\n# {name}")

    fast = Recognizer()
    app = Scenario(server, fast=fast)
    app.click(menu(app), "Начать сбор")
    active = app.messages[-1]
    post = "Белый гриб https://example.test/forest"
    app.feed(incoming(text=post, message_id=3, forward_origin=HIDDEN))
    assert asyncio.run(process(app))
    app.click(active, "Завершить сбор")
    app.restart()
    app.click(app.messages[-1], "Открыть материалы")
    app.click(app.messages[-1], "1. Открыть материал")
    card = app.messages[-1]
    assert "Связать с проектом" in visible(card)
    assert "Добавить мысль" in visible(card) and "Выбрать ссылки" in visible(card)
    for name in links:
        app.click(card, "Связать с проектом")
        app.click(app.messages[-1], name)
    app.click(card, "Добавить мысль")
    app.click(app.messages[-1], "Отдельная заметка")
    question = incoming(
        message_id=app.ids[id(app.messages[-1])],
        text=app.messages[-1].text,
        **{"from": {"id": app.bot.id, "is_bot": True, "first_name": "Demo"}},
    ).message
    app.feed(
        incoming(
            text="Сверить со справочником", message_id=4, reply_to_message=question
        )
    )
    app.click(card, "🔔 Напомнить")
    app.click(app.messages[-1], "Завтра в 10:00")
    desktop = copytree(server, tmp_path / "desktop")
    (source,) = (desktop / "02 Материалы").rglob("*.md")
    (thought,) = (desktop / "01 Заметки").glob("*.md")
    (task,) = (desktop / "04 Задачи").glob("*.md")
    assert read(source)["project_ids"] == list(links.values())
    assert read(task)["source_id"] == read(source)["id"] == read(thought)["source_id"]
    assert read(thought)["body"] == "Сверить со справочником"
    assert "Сверить" not in source.read_text() and "Белый гриб" in source.read_text()
    app.restart()
    app.tick("2026-10-07T06:59Z")
    (alarm,) = [
        a for a in app.tick("2026-10-07T07:00Z", workers=2) if "Сейчас" in a.text
    ]
    app.click(alarm, "Открыть задачу")
    app.click(app.messages[-1], "Читать материал")
    assert "Белый гриб" in app.messages[-1].text
    app.click(app.messages[-1], "К задаче")
    app.click(app.messages[-1], "Выполнено")
    assert read(server / task.relative_to(desktop))["status"] == "completed"
    assert (server / source.relative_to(desktop)).read_bytes() == source.read_bytes()
    assert not app.tick("2026-10-07T07:01Z") and not fast.calls
    app.click(menu(app), "Отчёты")
    assert "1 материал" in app.messages[-1].text


def test_repository_plan_confirmed_during_capture_counts_one_update(
    tmp_path: Path,
) -> None:
    def repository(version: str) -> bytes:
        return response(
            f'<div id="readme"><article class="markdown-body">{version}</article></div>'
        )

    app = Scenario(tmp_path)
    app.message(REPO, 1)
    assert len(download(app, lambda _: repository("Guide"))) == 1
    (source,) = tmp_path.rglob("*.md")
    initial = read(source)
    plan = app.message(REPO + "\nПрочитать завтра в 12:00 или 16:00", 3)
    app.click(menu(app), "Начать сбор")
    active = app.messages[-1]
    app.click(plan, "Сохранить только репозиторий")
    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError):
        assert asyncio.run(process(app))
    app.click(app.messages[-1], "Проверить обновление")
    assert len(download(app, lambda _: repository("Manual"))) == 1
    preview = app.messages[-1]
    assert "Guide" in preview.text and "Manual" in preview.text
    app.click(preview, "Подтвердить обновление")
    app.restart()
    app.click(preview, "Подтвердить обновление")
    assert not asyncio.run(process(app))
    app.click(active, "Завершить сбор")
    report = app.messages[-1]
    assert "Сбор завершён · 1 материал" in report.text
    assert "Сохранено — 1 · Совпадений — 0" in report.text
    app.click(report, "Открыть материалы")
    app.click(app.messages[-1], "1. Ссылка и версии")
    assert REPO in app.messages[-1].text and "Manual" not in app.messages[-1].text
    app.click(app.messages[-1], "История версий")
    app.click(app.messages[-1], "Версия 1")
    assert REPO in app.messages[-1].text and "Guide" not in app.messages[-1].text
    assert "Восстановить" in visible(app.messages[-1])
    assert read(source)["version"] == 2 and read(source)["id"] == initial["id"]
    (archive,) = (tmp_path / "09 Архив").rglob("v1.md")
    assert read(archive)["source_id"] == initial["id"]
    assert sum("Сбор завершён" in m.text for m in app.messages) == 1
