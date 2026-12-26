from pathlib import Path

import pytest
from aiogram.methods import SendMessage
from aiogram.types import InlineKeyboardMarkup

from tests.integration.scenario import Scenario
from tests.test_capture import OWNER

pytestmark = pytest.mark.usefixtures("database")


def labels(message: SendMessage) -> list[str]:
    assert isinstance(message.reply_markup, InlineKeyboardMarkup)
    return [b.text for row in message.reply_markup.inline_keyboard for b in row]


def test_browse_morning_in_place_after_restart(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/task Завтра в 19:00 Обсудить монтаж", 2)
    app.message("/task Завтра в 12:00 Позвонить в студию", 3)
    app.message("/task Завтра в 15:30 Забрать камеру", 4)
    (first,) = app.tick("2026-10-06T07:00Z", workers=2)
    assert first.text.startswith("Ближайшее дело · 1 из 3\n\n12:00\nПозвонить в студию")
    assert labels(first) == ["Следующее", "Открыть задачу", "Весь день"]
    assert first.entities and first.entities[1].extract_from(first.text) == "12:00"
    app.restart()
    app.click(first, "Следующее", sender=OWNER + 1)
    app.click(first, "Следующее", group=True)
    assert app.messages[-1] == first
    app.click(first, "Следующее")
    second = app.messages[-1]
    assert "2 из 3\n\n15:30\nЗабрать камеру" in second.text
    assert "Предыдущее" in labels(second)
    app.click(second, "Следующее")
    assert "3 из 3" in app.messages[-1].text
    assert "Следующее" not in labels(app.messages[-1])
    app.click(app.messages[-1], "Предыдущее")
    assert app.messages[-1].text == second.text
    assert app.edits == [104, 104, 104]


def test_complete_second_from_full_day_and_return(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/task Завтра в 12:00 Позвонить в студию", 2)
    app.message("/task Завтра в 15:30 Забрать камеру", 3)
    app.message("/task Завтра в 19:00 Обсудить монтаж", 4)
    (first,) = app.tick("2026-10-06T07:00Z")
    before = {p: p.read_bytes() for p in tmp_path.rglob("*.md")}
    app.click(first, "Следующее")
    app.click(app.messages[-1], "Весь день")
    all_day = app.messages[-1]
    assert labels(all_day) == [
        "12:00 · Позвонить в студию",
        "15:30 · Забрать камеру",
        "19:00 · Обсудить монтаж",
        "Меню",
    ]
    assert "Сегодня · 06.10.2026 · 3" in all_day.text
    app.click(all_day, "15:30 · Забрать камеру")
    card = app.messages[-1]
    assert card.text.startswith("📅 Забрать камеру\n\nСрок · 06.10.2026 15:30")
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*.md")}
    app.click(card, "Выполнено")
    assert "выполнена" in app.messages[-1].text
    app.click(app.messages[-1], "К списку")
    left = app.messages[-1]
    assert "Сегодня · 06.10.2026 · 2" in left.text
    assert "камеру" not in left.text and len(labels(left)) == 3
    assert app.edits == [104] * 5
    assert left.text == app.message("/today").text
    (completed,) = [
        p
        for p in before
        if p.parent.name == "Inbox" and b'status: "completed"' in p.read_bytes()
    ]
    assert "Забрать камеру" in completed.read_text()
    assert len(app.tick("2026-10-06T09:00Z")) == 1
    assert not app.tick("2026-10-06T12:30Z")


def test_mixed_day_keeps_date_only_and_past_due_separate(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.now = app.sent
    app.message("/task Сегодня Долг", 2)
    app.message("/task Завтра Прочитать", 3)
    app.message("/save_private", 4)
    app.message("/task Завтра в 15:30 Забрать камеру", 5)
    (first,) = app.tick("2026-10-06T07:00Z")
    assert "15:30" in first.text and "🔒" in first.text and "Сегодня · 2" in first.text
    assert labels(first) == [
        "Открыть задачу",
        "Весь день",
        "Без времени · 1",
        "⏰ Просроченные · 1",
    ]
    app.click(first, "Без времени · 1")
    without = app.messages[-1]
    assert "Прочитать" in without.text and "00:00" not in without.text
    assert "камеру" not in without.text and "Долг" not in without.text
    app.click(without, "Весь день")
    day = app.messages[-1]
    assert (
        day.text.index("⏰ Просроченные")
        < day.text.index("Долг")
        < day.text.index("камеру")
        < day.text.index("Прочитать")
    )
    assert day.text == app.message("/today").text
    app.click(first, "⏰ Просроченные · 1")
    late = app.messages[-1]
    assert "Долг" in late.text and "Прочитать" not in late.text
    app.click(first, "Открыть задачу")
    assert "🔒" in app.messages[-1].text
    app.reschedule(app.messages[-1], "На завтра")
    app.click(app.messages[-1], "К списку")
    assert (
        "Прочитать" in app.messages[-1].text and "камеру" not in app.messages[-1].text
    )
    assert "00:00" not in app.messages[-1].text


def test_morning_preserves_deadline_warnings_once(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/task К пятнице сдать отчёт", 2)
    app.message("/task К четвергу собрать материалы", 3)
    app.message("/task 08.10.2026 в 15:00 Обсудить", 4)
    (first,) = app.tick("2026-10-08T07:00Z")
    assert first.text.startswith("Ближайшее дело · 1 из 1")
    app.click(first, "Весь день")
    for message in (first, app.messages[-1], app.message("/today")):
        assert message.text.count("⚠ Срок завтра") == message.text.count("отчёт") == 1
        assert (
            message.text.count("⚠ Срок сегодня") == message.text.count("материалы") == 1
        )
        assert "остался 1 день" in message.text


def test_long_names_can_be_told_apart_on_every_page(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    name = "Проверить " + "снимок " * 25
    for i in range(12):
        app.message(f"/task {name}№{i}", i + 2)
    start = len(app.messages)
    first = app.message("/undated", 30)
    assert len(app.messages) == start + 1
    assert len(set(labels(first))) == len(labels(first))
    assert all(
        len(label) <= 42 and not label.startswith("Открыть ") for label in labels(first)
    )
    app.click(first, "Далее")
    second = app.messages[-1]
    assert "Далее" not in labels(second)
    app.click(second, "Назад")
    assert app.messages[-1].text == first.text
    card = app.open_task(second, 2)
    assert name in card.text
    app.click(card, "К списку")
    assert app.messages[-1].text == second.text
    assert app.edits == [113] * 4


def test_short_tasks_appear_only_on_their_own_buttons(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/task Завтра в 12:00 Позвонить в студию", 2)
    app.message("/task Завтра в 15:30 Забрать камеру", 3)
    for view in ("/today", "/tasks"):
        listing = app.message(view)
        assert "студию" not in listing.text and "камеру" not in listing.text
        assert labels(listing)[0].endswith("12:00 · Позвонить в студию")
        assert labels(listing)[1].endswith("15:30 · Забрать камеру")


def test_custom_date_returns_to_the_same_week_after_restart(tmp_path: Path) -> None:
    from tests.test_capture import incoming

    app = Scenario(tmp_path)
    app.message("/task Завтра в 15:30 Забрать камеру", 2)
    listing = app.message("/week", 3)
    app.reschedule(app.open_task(listing), "Выбрать дату")
    prompt = app.messages[-1]
    app.sent = app.now
    app.restart()
    app.feed(
        incoming(
            text="завтра в 17:00",
            message_id=4,
            date=app.now,
            reply_to_message=incoming(
                message_id=app.ids[id(prompt)],
                text=prompt.text,
                reply_markup=prompt.reply_markup,
            ).message,
        )
    )
    app.click(app.messages[-1], "Применить")
    app.click(app.messages[-1], "К списку")
    updated = app.messages[-1]
    assert "Семь дней" in updated.text
    assert labels(updated)[0] == "07.10.2026 17:00 · Забрать камеру"


def test_stale_digest_tracks_edited_name_without_changing_the_vault(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    app.message("/task Завтра в 15:30 Забрать камеру, напомни за 15 минут", 2)
    (page,) = app.tick("2026-10-06T07:00Z")
    (path,) = (tmp_path / "Inbox").glob("*.md")
    revised = path.read_text().replace("камеру", "штатив")
    path.write_text(revised)
    app.restart()
    app.click(page, "Открыть задачу")
    assert "не найдена" in app.messages[-1].text
    stale = app.messages[-1]
    app.tick("2026-10-06T07:01Z")
    app.tick("2026-10-06T07:02Z")
    app.click(stale, "К списку")
    assert "штатив" in app.messages[-1].text
    app.click(app.messages[-1], "Открыть задачу")
    card = app.messages[-1]
    assert card.text.startswith("📅 Забрать штатив")
    assert "Завтра в 15:30 Забрать штатив, напомни за 15 минут" in card.text
    app.click(card, "К списку")
    assert "штатив" in app.messages[-1].text
    assert path.read_text() == revised


def test_empty_morning_has_no_navigation(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    (empty,) = app.tick("2026-10-06T07:00Z")
    assert "Нет задач" in empty.text and "1 из 0" not in empty.text
    assert empty.reply_markup is None and "00:00" not in empty.text


def test_uneditable_old_page_can_still_refresh(tmp_path: Path) -> None:
    from aiogram import Bot
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import EditMessageText

    class OldPage(Scenario):
        async def exchange(self, bot: Bot, method: object, **kwargs: object) -> object:
            if isinstance(method, EditMessageText):
                raise TelegramBadRequest(
                    method, "Bad Request: message to edit not found"
                )
            return await super().exchange(bot, method, **kwargs)

    app = OldPage(tmp_path)
    app.message("/task Завтра в 15:30 Забрать камеру", 2)
    (page,) = app.tick("2026-10-06T07:00Z")
    app.click(page, "Весь день")
    assert labels(app.messages[-1]) == ["15:30 · Забрать камеру", "Меню"]


def test_morning_without_timed_tasks_links_to_both_groups(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.now = app.sent
    for i in range(10):
        app.message(f"/task Сегодня Долг №{i}", i + 1)
    app.message("/task Завтра Прочитать", 11)
    (page,) = app.tick("2026-10-06T07:00Z")
    assert "Без времени · 1" in labels(page)
    assert "⏰ Просроченные · 10" in labels(page)
    app.click(page, "Без времени · 1")
    assert "Прочитать" in app.messages[-1].text
    app.click(page, "⏰ Просроченные · 10")
    assert "Долг" in app.messages[-1].text
