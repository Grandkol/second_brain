from pathlib import Path

import pytest
from aiogram.types import InlineKeyboardMarkup

from tests.integration.scenario import Scenario
from tests.test_capture import OWNER

pytestmark = pytest.mark.usefixtures("database")


def test_advance_reminder_and_completion(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    title = "Позвонить в <студию> & 🎥 _Кадр_"
    app.message(f"/task Завтра в 12:00 {title}, напомни за 15 минут и в срок")
    (alarm,) = app.tick("2026-10-06T08:45:03Z")
    assert alarm.text == f"🔔 Через 15 минут · 12:00\n\n{title}"
    assert alarm.entities
    assert [
        entity.extract_from(alarm.text)
        for entity in alarm.entities
        if entity.type == "bold"
    ] == [
        "🔔 Через 15 минут · 12:00",
        title,
    ]
    assert isinstance(alarm.reply_markup, InlineKeyboardMarkup)
    assert [[b.text for b in row] for row in alarm.reply_markup.inline_keyboard] == [
        ["Готово", "Открыть задачу"],
        ["Напомнить через час"],
    ]
    app.click(alarm, "Готово", sender=OWNER + 1)
    app.click(alarm, "Готово", group=True)
    assert app.read()["status"] == "active"
    app.click(alarm, "Готово")
    assert "выполнена" in app.messages[-1].text
    assert app.read()["status"] == "completed"
    assert not app.tick("2026-10-06T09:00Z")


def test_card_repeats_only_the_selected_signal(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/task Завтра в 12:00 Позвонить в студию, напомни за 30 минут и в срок")
    (early,) = app.tick("2026-10-06T08:30Z")
    app.click(early, "Открыть задачу")
    card = app.messages[-1]
    assert "11:30" in card.text and "Напоминание в срок" in card.text
    app.restart()
    app.click(card, "Напомнить через 15 минут")
    assert app.read()["snoozed_from"] == "2026-10-06T08:30:00+00:00"
    assert len(app.tick("2026-10-06T08:45Z")) == 1
    (due,) = app.tick("2026-10-06T09:00Z")
    assert due.text == "🔔 Сейчас · 12:00\n\nПозвонить в студию"
    app.click(due, "Напомнить через час")
    assert "Напомню в 13:00. Срок остался прежним — 12:00" in app.messages[-1].text
    app.restart()
    app.click(due, "Напомнить через час", query="replayed")
    assert app.read()["due"] == "2026-10-06T12:00"
    (repeat,) = app.tick("2026-10-06T10:00Z", workers=2)
    assert "12:00" in repeat.text and "Повтор" in repeat.text
    assert not app.tick("2026-10-06T10:01Z")


def test_move_and_cancellation_menus_are_reversible(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/task Завтра в 12:00 Позвонить в студию")
    (alarm,) = app.tick("2026-10-06T09:00Z")
    app.click(alarm, "Напомнить через час")
    before = app.read()
    app.click(app.messages[-1], "Перенести срок")
    menu = app.messages[-1]
    app.click(menu, "Назад")
    app.click(menu, "На завтра", query="replayed")
    assert app.read() == before
    app.click(app.messages[-1], "Перенести срок")
    app.click(app.messages[-1], "На завтра")
    assert app.read()["due"] == "2026-10-07T12:00"
    assert not app.read().get("snoozed_until")
    assert not app.tick("2026-10-06T10:00Z")
    app.click(app.messages[-1], "Отменить задачу")
    confirmation = app.messages[-1]
    assert app.read()["status"] == "active"
    app.click(confirmation, "Назад")
    app.restart()
    app.click(confirmation, "Подтвердить отмену")
    assert app.read()["status"] == "active"
    app.click(app.messages[-1], "Отменить задачу")
    app.click(app.messages[-1], "Подтвердить отмену")
    assert app.read()["status"] == "cancelled"
    assert not app.tick("2026-10-07T09:00Z")


def test_old_button_during_dispute_offers_current_choice(tmp_path: Path) -> None:
    from tests.integration.test_task_conflicts import dispute

    app, path, peer, _ = dispute(tmp_path)
    app.tick("2026-10-06T01:00Z")
    app.click(app.messages[0], "Выполнено")
    assert isinstance(app.messages[-1].reply_markup, InlineKeyboardMarkup)
    assert (
        app.messages[-1].reply_markup.inline_keyboard[0][0].text == "Оставить Telegram"
    )
    assert path.read_bytes() == peer.read_bytes()
    (warning,) = app.tick("2026-10-06T11:00Z")
    assert warning.text.startswith("⚠️ Конфликт")
    assert str(app.read()["id"]) not in warning.text
    assert "Задача активна" not in warning.text
    assert "14:00" in warning.text and "16:00" in warning.text
    app.click(warning, "Оставить Telegram")
    app.click(warning, "Оставить Obsidian")
    assert "16:00" in app.messages[-1].text
    assert app.read()["due"] == "2026-10-06T16:00"


def test_private_event_across_timezones_and_long_title(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/save_private", 1)
    title = "📷" * 2000
    receipt = app.message(f"/task Завтра с 14:00 до 16:00 {title}, напомни за 15 минут")
    assert "Приватная задача" in receipt.text
    assert ".md" not in receipt.text and str(app.read()["id"]) not in receipt.text
    app.message("/settings 10:00 Asia/Tokyo", 3)
    (alarm,) = app.tick("2026-10-06T10:45Z")
    assert "20:00–22:00" in alarm.text and "Asia/Tokyo" not in alarm.text
    assert "🔒 Приватная задача" in alarm.text
    assert len(alarm.text.encode("utf-16-le")) // 2 <= 4096
    assert alarm.entities and alarm.entities[1].extract_from(alarm.text).endswith("…")


def test_snooze_card_uses_current_zone_and_one_title(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/task Завтра в 14:00 Студия")
    app.message("/settings 10:00 Asia/Tokyo", 3)
    (alarm,) = app.tick("2026-10-06T11:00Z")
    app.click(alarm, "Напомнить через час")
    card = app.messages[-1].text
    assert "Напомню в 21:00. Срок остался прежним — 20:00" in card
    assert "Срок · 06.10.2026 20:00" in card and "Повтор · 06.10.2026 21:00" in card
    assert (
        card.count("Студия") == 1
        and "Задача активна" not in card
        and "14:00" not in card
    )
    assert app.read()["due"] == "2026-10-06T14:00"
    assert app.read()["snoozed_until"] == "2026-10-06T12:00:00+00:00"


def test_feedback_and_completed_cards_fit_telegram_limit(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    title = "🎥" * 2015
    app.message(f"/task Завтра в 14:00 {title}")
    (alarm,) = app.tick("2026-10-06T11:00Z")
    app.click(alarm, "Напомнить через час")
    result = app.messages[-1]
    assert (
        "Напомню в 15:00" in result.text and "Повтор · 06.10.2026 15:00" in result.text
    )
    assert len(result.text.encode("utf-16-le")) <= 8192
    app.click(result, "Выполнено")
    assert len(app.messages[-1].text.encode("utf-16-le")) <= 8192
    assert "выполнена" in app.messages[-1].text and title in str(app.read()["body"])
