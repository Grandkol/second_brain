import logging
from datetime import datetime
from pathlib import Path

import psycopg
import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage

from tests.integration.scenario import DB, Scenario
from tests.test_capture import TOKEN

pytestmark = pytest.mark.usefixtures("database")


def test_restart_combines_current_misses_and_day_once(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    for num, task in enumerate(
        [
            "в 08:00 Первый, напомни в 07:00",
            "в 11:00 Второй",
            "в 17:00 Будущий",
            "БезЧасов",
            "в 06:00 Доставлен",
            "в 07:30 Завершен",
            "в 08:30 Отменен",
            "в 09:00 Перенесен",
        ],
        2,
    ):
        app.message("/task Завтра " + task, num)
    (early,) = app.tick("2026-10-06T03:00Z")
    assert "Доставлен" in early.text
    for path in tmp_path.rglob("*.md"):
        content = path.read_text()
        if "Завершен" in content:
            path.write_text(content.replace("status: active", "status: completed"))
        if "Отменен" in content:
            path.write_text(content.replace("status: active", "status: cancelled"))
        if "Перенесен" in content:
            path.write_text(content.replace("2026-10-06T09", "2026-10-07T09"))
    app.now = datetime.fromisoformat("2026-10-06T10:00Z")
    app.restart()
    (summary,) = app.tick("2026-10-06T10:00:03Z", workers=2)
    assert "Пропущенные" in summary.text
    for word in ("Первый", "Второй", "Будущий", "БезЧасов"):
        assert summary.text.count(word) == 1
    for word in ("Доставлен", "Завершен", "Отменен", "Перенесен"):
        assert word not in summary.text
    for path in (tmp_path / "Inbox").glob("*.md"):
        if "Первый" in path.read_text():
            path.write_text(path.read_text() + "\nНовое описание")
    app.restart()
    assert not app.tick("2026-10-06T10:01Z")
    app.restart()
    assert not app.tick("2026-10-06T10:02Z")
    (normal,) = app.tick("2026-10-06T14:00Z")
    assert "Будущий" in normal.text


def test_missed_daily_without_signals_after_restart(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/task Завтра Отчёт")
    assert not app.tick("2026-10-06T06:00Z")
    app.now = datetime.fromisoformat("2026-10-06T08:00Z")
    app.restart()
    (summary,) = app.tick("2026-10-06T08:00Z", workers=2)
    assert summary.text.count("Отчёт") == 1
    app.restart()
    assert not app.tick("2026-10-06T08:05Z")
    app.now = datetime.fromisoformat("2026-10-07T08:00Z")
    app.restart()
    assert not app.tick("2026-10-07T08:00Z")


class UnreliableTelegram(Scenario):
    failure: str = ""

    async def exchange(self, bot: Bot, method: object, **kwargs: object) -> object:
        result = await super().exchange(bot, method, **kwargs)
        if isinstance(method, SendMessage):
            if self.failure == "rejected":
                raise TelegramRetryAfter(method, "Busy", retry_after=90)
            if self.failure == "lost":
                raise TelegramNetworkError(method, f"Lost response for {TOKEN}")
            if self.failure == "crash":
                raise RuntimeError("Interrupted")
        return result


def test_private_reminder_failure_keeps_diagnostics_safe(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    app = UnreliableTelegram(tmp_path)
    app.message("/save_private", 1)
    app.message("/task Завтра в 08:00 reminder-marker")
    assert app.read()["private"] is True
    (card,) = app.tick("2026-10-06T05:00Z")
    app.click(card, "Напомнить через час")
    app.failure = "lost"
    (attempt,) = app.tick("2026-10-06T06:00Z")
    assert "reminder-marker" in attempt.text
    for secret in ("reminder-marker", TOKEN, "callback_query", "chat_instance"):
        assert secret not in caplog.text


def test_rejection_waits_and_rechecks(tmp_path: Path) -> None:
    app = UnreliableTelegram(tmp_path)
    app.message("/task Завтра в 08:00 Архив")
    closed = app.message("/task Завтра в 08:00 Офис", 3)
    app.failure = "rejected"
    assert len(app.tick("2026-10-06T05:00Z")) == 2
    app.failure = ""
    app.click(closed, "Выполнено")
    path = next(p for p in tmp_path.rglob("*.md") if "Архив" in p.read_text())
    path.rename(path.with_name("moved.md"))
    app.restart()
    assert not app.tick("2026-10-06T05:01Z")
    (retry,) = app.tick("2026-10-06T05:01:30Z", workers=2)
    assert "Архив" in retry.text and "Офис" not in retry.text
    assert "🔔" in retry.text
    assert not app.tick("2026-10-06T05:05Z")


@pytest.mark.parametrize("failure", ["lost", "crash"])
def test_unconfirmed_signal_needs_explicit_retry(tmp_path: Path, failure: str) -> None:
    app = UnreliableTelegram(tmp_path)
    app.message("/task Завтра в 08:00 Архив")
    app.failure = failure
    if failure == "crash":
        with pytest.raises(RuntimeError, match="Interrupted"):
            app.tick("2026-10-06T05:00Z")
    else:
        assert len(app.tick("2026-10-06T05:00Z")) == 1
    app.failure = ""
    (path,) = tmp_path.rglob("*.md")
    path.rename(path.with_name("moved.md"))
    app.restart()
    (summary,) = app.tick("2026-10-06T05:02Z", workers=2)
    assert "Доставка не подтверждена" in summary.text
    assert summary.text.count("Архив") == 1
    app.restart()
    assert not app.tick("2026-10-06T05:03Z")
    app.click(summary, "Повторить")
    app.click(summary, "Повторить", query="duplicate")
    (retry,) = app.tick("2026-10-06T05:04Z", workers=2)
    assert "🔔" in retry.text and "Архив" in retry.text
    app.restart()
    assert not app.tick("2026-10-06T05:05Z")


@pytest.mark.parametrize("at", ["05:20", "07:00"])
def test_summary_loss_visible_without_another_summary(tmp_path: Path, at: str) -> None:
    app = UnreliableTelegram(tmp_path)
    hour = "08:00" if at == "05:20" else "15:00"
    app.message(f"/task Завтра в {hour} Архив")
    app.failure = "lost"
    assert len(app.tick(f"2026-10-06T{at}Z")) == 1
    app.failure = ""
    for _ in range(2):
        app.restart()
        assert not app.tick("2026-10-06T08:30Z")
    assert "Доставка сводки не подтверждена" in app.message("/today").text


def test_rejected_summary_rechecks_current_tasks(tmp_path: Path) -> None:
    app = UnreliableTelegram(tmp_path)
    app.message("/task Завтра в 08:00 Архив")
    closed = app.message("/task Завтра в 09:00 Офис", 3)
    app.failure = "rejected"
    assert len(app.tick("2026-10-06T07:20Z")) == 1
    app.failure = ""
    app.click(closed, "Выполнено")
    app.restart()
    assert not app.tick("2026-10-06T07:21Z")
    (retry,) = app.tick("2026-10-06T07:21:30Z", workers=2)
    assert "Архив" in retry.text and "Офис" not in retry.text


def test_rebuild_series_and_exception_with_journal(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.now = app.sent = datetime.fromisoformat("2026-10-05T08:00+03:00")
    card = app.message("/task Каждый понедельник в 09:00 Архив")
    app.click(card, "Накопить все")
    app.reschedule(app.messages[-1], "На завтра")
    (normal,) = app.tick("2026-10-06T06:00Z")
    app.click(normal, "Напомнить через час")
    app.message("/settings 10:00 UTC", 3)
    app.click(app.message("/task Завтра в 10:00 Закрыт", 4), "Выполнено")
    with psycopg.connect(DB) as db:
        db.execute(
            "TRUNCATE task_heads, task_observations, task_versions, task_calendars"
        )
        db.execute("DELETE FROM task_signals WHERE state='pending'")
    app.restart()
    assert not app.tick("2026-10-06T06:02Z")
    today = app.message("/today").text
    assert today.count("Архив") == 1 and "Закрыт" not in today
    (repeat,) = app.tick("2026-10-06T07:00Z", workers=2)
    assert "Архив" in repeat.text and "Повтор" in repeat.text
    app.click(repeat, "Готово")
    app.restart()
    (next_item,) = app.tick("2026-10-12T06:00Z")
    assert "Архив" in next_item.text and "Сейчас · 06:00" in next_item.text


@pytest.mark.parametrize("fresh", [True, False], ids=["database", "journal"])
def test_missing_journal_requires_backup_check(tmp_path: Path, fresh: bool) -> None:
    app = Scenario(tmp_path)
    app.message("/task Завтра в 08:00 Архив")
    app.message("/task Завтра в 09:00 Новый", 3)
    assert len(app.tick("2026-10-06T05:00Z")) == 1
    with psycopg.connect(DB) as db:
        if fresh:
            db.execute("DROP SCHEMA public CASCADE")
            db.execute("CREATE SCHEMA public")
        else:
            db.execute("TRUNCATE task_signals,daily_digests")
    path = next(p for p in tmp_path.rglob("*.md") if "Новый" in p.read_text())
    path.write_text(path.read_text() + " текст")
    app.now = datetime.fromisoformat("2026-10-06T05:00:20Z")
    app.restart()
    assert not app.tick("2026-10-06T05:00:20Z")
    app.now = datetime.fromisoformat("2026-10-06T05:10Z")
    app.restart()
    assert not app.tick("2026-10-06T05:11Z")
    app.restart()
    assert not app.tick("2026-10-06T05:12Z")
    listing = app.message("/today").text
    assert "резервной копией" in listing and "Архив" in listing
    (future,) = app.tick("2026-10-06T06:00Z")
    assert "Новый" in future.text


def test_rebuild_keeps_link_and_manual_digest(tmp_path: Path) -> None:
    from tests.integration.test_task_intent import MATERIAL, pair, properties

    app = Scenario(tmp_path)
    app.click(app.message(MATERIAL), "Создать оба")
    source, task = pair(tmp_path)
    original = source.read_bytes()
    app.message("/today")
    digest = tmp_path / "Сводки" / "Задачи.md"
    manual = digest.read_text() + "\nМоя запись"
    digest.write_text(manual)
    with psycopg.connect(DB) as db:
        db.execute(
            "TRUNCATE task_heads, task_observations, task_versions, task_calendars"
        )
        db.execute("DELETE FROM task_signals WHERE state='pending'")
    app.restart()
    assert not app.tick("2026-10-06T01:00Z")
    listing = app.message("/today").text
    assert listing.count("Прочитать") == 1 and "Моя запись" not in listing
    (normal,) = app.tick("2026-10-06T12:00Z")
    app.click(normal, "Готово")
    assert source.read_bytes() == original
    assert properties(task)["source_id"] == properties(source)["id"]
    assert properties(task)["source_link"] == f"[[Inbox/{source.stem}]]"
    assert digest.read_text() == manual


def test_recovery_honors_each_series_policy(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.now = app.sent = datetime.fromisoformat("2026-10-05T08:00+03:00")
    for num, (name, policy) in enumerate(
        [
            ("Копия", "Накопить все"),
            ("Почта", "Оставить один"),
            ("Урок", "Продолжить расписание"),
        ],
        2,
    ):
        app.click(app.message(f"/task Каждый понедельник в 09:00 {name}", num), policy)
    app.now = datetime.fromisoformat("2026-10-20T08:00+03:00")
    app.restart()
    (summary,) = app.tick("2026-10-20T05:01Z", workers=2)
    assert summary.text.count("Копия") == 3 and summary.text.count("Почта") == 1
    assert "Урок" not in summary.text
    app.restart()
    assert not app.tick("2026-10-20T05:02Z")


def test_waits_for_stable_offline_change_before_grouping(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/task Завтра в 08:00 Архив")
    app.message("/task Завтра в 15:00 Письмо", 3)
    path = next(p for p in tmp_path.rglob("*.md") if "Письмо" in p.read_text())
    path.write_text(path.read_text().replace("T15:00", "T09:00"))
    app.now = datetime.fromisoformat("2026-10-06T08:00Z")
    app.restart()
    assert not app.tick("2026-10-06T08:00Z")
    (summary,) = app.tick("2026-10-06T08:00:02Z", workers=2)
    assert "Архив" in summary.text and "Письмо" in summary.text
    assert "09:00" in summary.text
    assert not app.tick("2026-10-06T12:00Z")


def test_missed_daily_after_unavailable_vault_without_restart(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    app = Scenario(vault)
    app.message("/task Завтра Отчёт")
    assert not app.tick("2026-10-06T06:59Z")
    offline = vault.rename(tmp_path / "offline")
    assert "недоступно" in app.tick("2026-10-06T07:00Z")[0].text
    offline.rename(vault)
    (summary,) = app.tick("2026-10-06T07:02Z", workers=2)
    assert summary.text.count("Отчёт") == 1
    assert not app.tick("2026-10-06T07:03Z")


def test_recovered_digest_includes_prior_warning_only_if_created_before_morning(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    app.message("/task К пятнице отчёт")
    app.sent = app.now = datetime.fromisoformat("2026-10-08T08:00Z")
    app.message("/task К пятнице поздняя", 3)
    app.restart()
    (summary,) = app.tick("2026-10-08T08:01Z")
    assert "Срок завтра" in summary.text and "отчёт" in summary.text
    assert "поздняя" not in summary.text


def test_missed_rechecks_earlier_task_and_releases_queue_during_scan(
    tmp_path: Path,
) -> None:
    import os
    from typing import Any
    from unittest.mock import patch

    app = Scenario(tmp_path)
    app.message("/task Завтра в 08:00 Архив")
    (first,) = tmp_path.rglob("*.md")
    app.message("/task Завтра в 09:00 Отчёт", 3)
    last = next(p for p in tmp_path.rglob("*.md") if p != first)
    stat = os.stat
    reads = 0
    unlocked = True

    def close(name: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        nonlocal reads, unlocked
        info = stat(name, *args, **kwargs)
        if name == last.name:
            reads += 1
            if reads == 2:
                with psycopg.connect(DB) as db:
                    unlocked = (
                        len(
                            db.execute(
                                "SELECT id FROM task_signals FOR UPDATE SKIP LOCKED"
                            ).fetchall()
                        )
                        == 2
                    )
                first.write_text(
                    first.read_text().replace("status: active", "status: completed")
                )
        return info

    with patch("os.stat", close):
        (summary,) = app.tick("2026-10-06T06:10Z")
    assert reads >= 2 and unlocked
    assert "Отчёт" in summary.text and "Архив" not in summary.text
    assert not app.tick("2026-10-06T06:11Z")


@pytest.mark.parametrize("kind", ["daily", "missed", "unknown"])
def test_summary_continuation_keeps_full_membership_and_matching_actions(
    tmp_path: Path, kind: str
) -> None:
    from aiogram.types import InlineKeyboardMarkup

    from tests.test_capture import OWNER

    app = UnreliableTelegram(tmp_path)
    for num in range(25):
        app.message(f"/task Завтра в 08:00 Сигнал{num:02d} " + "я" * 180, num + 2)
    if kind == "unknown":
        app.failure = "lost"
        assert len(app.tick("2026-10-06T05:00Z")) == 25
        app.failure = ""
    if kind == "daily":
        assert len(app.tick("2026-10-06T05:00Z")) == 25
    tick = "2026-10-06T07:00Z" if kind == "daily" else "2026-10-06T05:10Z"
    (first,) = app.tick(tick)
    assert len(first.text) <= 4096
    app.restart()
    app.click(first, "Далее", sender=OWNER + 1)
    assert app.messages[-1] == first
    app.click(first, "Далее")
    second = app.messages[-1]
    pages = [first, second]
    while isinstance(pages[-1].reply_markup, InlineKeyboardMarkup) and any(
        b.text == "Далее" for row in pages[-1].reply_markup.inline_keyboard for b in row
    ):
        assert len(pages) < 25
        app.click(pages[-1], "Далее")
        pages.append(app.messages[-1])
    result = "".join(page.text for page in pages)
    for num in range(25):
        assert result.count(f"Сигнал{num:02d}") == 1
    assert "/open_" not in result and len(second.text) <= 4096
    commands = set()
    for page in pages:
        assert isinstance(page.reply_markup, InlineKeyboardMarkup)
        for row in page.reply_markup.inline_keyboard:
            for button in row:
                assert not button.text.startswith("Открыть ")
                if "Сигнал" in button.text:
                    assert button.callback_data and "/open_" in button.callback_data
                    commands.add(button.callback_data)
    for page in reversed(pages[:-1]):
        app.click(app.messages[-1], "Назад")
        assert app.messages[-1].text == page.text
    assert len(commands) == 25
    assert not app.tick(tick)
    if kind == "unknown":
        for page in pages:
            assert isinstance(page.reply_markup, InlineKeyboardMarkup)
            for row in page.reply_markup.inline_keyboard:
                for button in row:
                    if "Повторить" in button.text:
                        assert (
                            f"Повтор №{button.text.split('№')[1]}\n" in page.text + "\n"
                        )
        app.click(second, "Повторить №25")
        (card,) = app.tick(tick)
        assert "Сигнал24" in card.text
