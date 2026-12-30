from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from tests.integration.scenario import Scenario
from tests.test_capture import incoming

pytestmark = pytest.mark.usefixtures("database")


def monday(path: Path) -> Scenario:
    app = Scenario(path)
    app.now = app.sent = datetime.fromisoformat("2026-10-05T08:00+03:00")
    return app


@pytest.mark.parametrize(
    ("repeat", "days", "expected"),
    [
        ("daily", 7, "12.10.2026"),
        ("weekly\nweekdays: [TH]", 10, "15.10.2026"),
        ("monthly", 57, "01.12.2026"),
    ],
    ids=["daily", "weekly", "monthly"],
)
def test_distant_digest_occurrence(
    tmp_path: Path, repeat: str, days: int, expected: str
) -> None:
    (tmp_path / "series.md").write_text(f"""---
id: {uuid4()}
type: task
status: active
series_id: {uuid4()}
due: "2026-10-01"
timezone: Europe/Moscow
repeat: {repeat}
missed_policy: skip
reminders: ["days_before {days}"]
---
Сверить список
""")
    app = monday(tmp_path)
    app.restart()
    (digest,) = app.tick("2026-10-05T07:00Z")
    assert digest.text.count(f"Срок через {days} дн.") == 1
    assert expected in digest.text
    assert not app.tick("2026-10-05T07:00:10Z")
    assert expected not in app.message("/week", 3).text
    assert expected not in app.message("/tasks", 4).text
    card = app.open_task(digest, 2 if repeat == "daily" else 1)
    assert expected in card.text
    app.click(card, "Выполнено")
    assert expected not in app.message("/today", 5).text


def test_distant_digest_uses_effective_date_in_owner_zone(tmp_path: Path) -> None:
    (tmp_path / "series.md").write_text(f"""---
id: {uuid4()}
type: task
status: active
series_id: {uuid4()}
due: "2026-10-01T00:30"
timezone: Asia/Tokyo
repeat: weekly
weekdays: [TH]
missed_policy: skip
reminders: ["days_before 9", "days_before 16", "days_before 24"]
exceptions:
  - "2026-10-22T00:30 cancelled 2026-10-03T08:00Z"
  - "2026-11-12T00:30 moved 2026-10-30T00:30"
---
Сверить список
""")
    app = monday(tmp_path)
    app.restart()
    (digest,) = app.tick("2026-10-05T07:00Z")
    assert digest.text.count("Срок через") == 2
    assert "Срок через 9 дн." in digest.text and "14.10.2026 18:30" in digest.text
    assert "Срок через 24 дн." in digest.text and "29.10.2026 18:30" in digest.text


def test_pending_policy_keeps_first_deadline(tmp_path: Path) -> None:
    app = monday(tmp_path)
    card = app.message("/task Каждый понедельник в 09:00 делать копию")
    assert "не завершена" in card.text and "05.10.2026 09:00" in card.text
    data = app.read()
    assert UUID(str(data["series_id"]))
    assert data["repeat"] == "weekly" and data["weekdays"] == ["MO"]
    assert data["timezone"] == "Europe/Moscow" and not data.get("missed_policy")
    app.restart()
    (first,) = app.tick("2026-10-05T06:00Z")
    app.click(first, "Открыть задачу")
    assert "не завершена" in app.messages[-1].text and "копию" in first.text


def test_clarify_repeat_then_open_daily_window(tmp_path: Path) -> None:
    app = monday(tmp_path)
    card = app.message("/task Ежемесячно делать копию")
    assert "Уточните повтор" in card.text
    app.restart()
    app.feed(
        incoming(
            text="каждый день",
            message_id=4,
            reply_to_message=incoming(message_id=101).message,
        )
    )
    app.click(app.messages[-1], "Накопить все")
    data = app.read()
    assert data["body"] == "Ежемесячно делать копию"
    assert data["due"] == "2026-10-05" and data["missed_policy"] == "all"
    page = app.message("/week")
    week = page.text
    assert week.count("копию") == 7 and "00:00" not in week
    assert "11.10.2026" in week and "12.10.2026" not in week
    assert "06.10.2026" in app.open_task(page, 2).text
    assert "11.10.2026" in app.open_task(page, 7).text


@pytest.mark.parametrize(
    ("policy", "count"),
    [("Продолжить расписание", 0), ("Оставить один", 1), ("Накопить все", 3)],
    ids=["skip", "one", "all"],
)
def test_missed_mondays(tmp_path: Path, policy: str, count: int) -> None:
    app = monday(tmp_path)
    card = app.message("/task Каждый понедельник в 09:00 Архив")
    app.click(card, policy)
    app.now = datetime.fromisoformat("2026-10-05T23:59+03:00")
    assert "05.10.2026" in app.message("/overdue").text
    app.now = datetime.fromisoformat("2026-10-20T00:00+03:00")
    app.restart()
    listing = app.message("/overdue")
    overdue = listing.text
    assert overdue.count("Архив") == count
    if count:
        assert "05.10.2026" in overdue
    app.now = datetime.fromisoformat("2026-10-26T09:00+03:00")
    today = app.message("/today").text
    assert today.count("Архив") == count + int(count != 1)
    assert ("\n09:00\n" in today) == (count != 1)
    if count:
        app.click(app.open_task(listing), "Выполнено")
        app.restart()
        assert app.message("/overdue").text.count("Архив") == count - 1
    app.now = datetime.fromisoformat("2026-11-02T08:00+03:00")
    today = app.message("/today").text
    assert today.count("Архив") == (4 if count == 3 else 1)
    assert today.count("\n09:00\n") == 1


def test_moved_deadline_signals_and_digest_keep_series_key(tmp_path: Path) -> None:
    app = monday(tmp_path)
    card = app.message("/task По понедельникам и средам в 09:00 Архив")
    app.click(card, "Продолжить расписание")
    original = app.read()
    first = app.messages[-1]
    app.reschedule(first, "На завтра")
    app.click(first, "Выполнено", query="stale")
    app.restart()
    data = app.read()
    assert (
        data["series_id"] == original["series_id"] and data["due"] == "2026-10-05T09:00"
    )
    assert data["exceptions"] == ["2026-10-05T09:00 moved 2026-10-06T09:00"]
    assert not app.tick("2026-10-05T06:00Z")
    (signal,) = app.tick("2026-10-06T06:00Z", workers=2)
    assert "Сейчас · 09:00" in signal.text
    app.click(signal, "Напомнить через час")
    app.restart()
    digest, repeat = app.tick("2026-10-06T07:00Z")
    assert digest.text.count("Архив") == 1 and "Повтор · срок · 09:00" in repeat.text
    app.click(repeat, "Готово")
    app.message("/settings 10:00 UTC", 10)
    (next_card,) = app.tick("2026-10-07T06:00Z")
    assert "Сейчас · 06:00" in next_card.text and "Europe/Moscow" not in next_card.text
    app.click(signal, "Готово", query="old")
    assert "Архив" in app.message("/today").text
    app.close_from_alarm(next_card, "Отменить задачу")
    app.restart()
    assert "Архив" not in app.message("/today").text
    assert len(app.tick("2026-10-26T06:00Z")) == 1
    assert len(list((tmp_path / "Inbox").glob("*.md"))) == 1


def test_future_series_edits_keep_history_debts_and_exceptions(tmp_path: Path) -> None:
    app = monday(tmp_path)
    card = app.message("/task Каждый понедельник Отчёт")
    app.click(card, "Накопить все")
    app.click(app.messages[-1], "Выполнено")
    app.now = datetime.fromisoformat("2026-10-20T08:00+03:00")
    app.reschedule(app.open_task(app.message("/week")), "На завтра")
    app.click(app.messages[-1], "Вся серия")
    prompt = app.messages[-1]
    assert "будущ" in prompt.text and "долг" in prompt.text
    app.click(prompt, "Продолжить расписание")
    app.click(app.messages[-1], "Вся серия")
    app.click(app.messages[-1], "Ежедневно")
    app.restart()
    assert app.message("/overdue").text.count("Отчёт") == 2
    page = app.message("/week")
    week = page.text
    assert week.count("21.10.2026") == 2 and week.count("26.10.2026") == 0
    assert "22.10.2026" in week
    app.now = datetime.fromisoformat("2026-10-27T08:00+03:00")
    assert app.message("/overdue").text.count("Отчёт") == 2
    (path,) = (tmp_path / "Inbox").glob("*.md")
    text = path.read_text()
    assert "2026-10-05 completed" in text and "2026-10-26 moved 2026-10-21" in text


def test_pending_policy_after_first_completion_and_independent_series(
    tmp_path: Path,
) -> None:
    app = monday(tmp_path)
    for num in (3, 4):
        card = app.message("/task Ежедневно Письмо", num)
        if num == 3:
            app.click(card, "Выполнено")
            app.restart()
            app.click(app.messages[-1], "Накопить все")
        else:
            app.click(card, "Оставить один")
    app.now = datetime.fromisoformat("2026-10-08T08:00+03:00")
    listing = app.message("/overdue")
    overdue = listing.text
    assert overdue.count("Письмо") == 3
    assert all(overdue.count(f"0{day}.10.2026") == 1 for day in (5, 6, 7))
    today = app.message("/today").text
    assert today.count("Письмо") == 4
    assert today.split("Без времени")[-1].count("Письмо") == 1
    assert len(list((tmp_path / "Inbox").glob("*.md"))) == 2


def test_invalid_local_move_cannot_break_another_series(tmp_path: Path) -> None:
    app = Scenario(tmp_path, zone="Europe/Berlin")
    app.sent = app.now = datetime.fromisoformat("2026-10-24T08:00+02:00")
    app.message("/task Ежедневно в 09:00 Архив")
    (path,) = tmp_path.rglob("*.md")
    path.write_text(
        path.read_text().replace(
            "status: active",
            'status: active\nexceptions: ["2026-10-24T09:00 moved 2026-10-25T02:30"]',
        )
    )
    app.message("/task Каждый день Почта", 3)
    result = app.message("/today").text
    assert "Почта" in result and "Архив" not in result


def test_repeat_reply_keeps_explicit_first_deadline(tmp_path: Path) -> None:
    app = monday(tmp_path)
    card = app.message("/task Ежемесячно с 2026-10-12 в 15:00 Отчёт")
    assert "Уточните повтор" in card.text
    app.feed(
        incoming(
            text="каждый понедельник",
            message_id=4,
            reply_to_message=incoming(message_id=101).message,
        )
    )
    assert app.read()["due"] == "2026-10-12T15:00"


def test_clarify_past_first_deadline_preserves_repeat(tmp_path: Path) -> None:
    app = monday(tmp_path)
    assert "прош" in app.message("/task Каждый день в 07:00 отчёт").text
    app.restart()
    app.feed(
        incoming(
            text="2026-10-06 07:00",
            message_id=4,
            reply_to_message=incoming(message_id=101).message,
        )
    )
    assert app.read()["repeat"] == "daily"
    app.click(app.messages[-1], "Накопить все")
    assert app.message("/week").text.count("отчёт") == 6


@pytest.mark.parametrize(
    ("day", "label"),
    [("2026-10-24", "25.10.2026"), ("2027-03-27", "28.03.2027")],
    ids=["fold", "gap"],
)
def test_transition_in_series_requests_correction(
    tmp_path: Path, day: str, label: str
) -> None:
    app = Scenario(tmp_path, "Europe/Berlin")
    app.now = app.sent = datetime.fromisoformat(day + "T00:00Z")
    app.click(app.message("/task Ежедневно в 02:30 отчёт"), "Накопить все")
    (prompt,) = app.tick(day + "T00:01Z")
    assert (
        "Уточните" in prompt.text
        and label in prompt.text
        and "Europe/Berlin" in prompt.text
    )
    app.restart()
    assert not app.tick(day + "T00:02Z")


@pytest.mark.parametrize("event", ["seconds", "hour", "duplicate", "future"])
def test_series_exception_identity_and_effective_window(
    tmp_path: Path, event: str
) -> None:
    app = monday(tmp_path)
    app.message("/task Каждый понедельник в 09:00 отчёт")
    (path,) = tmp_path.rglob("*.md")
    key = "2026-10-05T09:00"
    entries = [f"{key}:00 completed"]
    if event == "duplicate":
        entries.append(f"{key} completed")
    if event == "future":
        entries.append("2026-11-02T09:00 moved 2026-10-06T09:00")
    content = path.read_text().replace(
        "status: active", f"status: active\nmissed_policy: all\nexceptions: {entries}"
    )
    if event == "hour":
        content = content.replace(key, "2026-10-05T10:00", 1)
    path.write_text(content)
    app.tick("2026-10-05T05:10Z")
    messages = app.tick("2026-10-05T05:11Z")
    if event in ("hour", "duplicate"):
        assert "Проверьте" in messages[0].text
    assert "отчёт" not in app.message("/today").text
    assert not app.tick("2026-10-05T06:00Z")
    if event == "future":
        assert "06.10.2026" in app.message("/week").text
        (signal,) = app.tick("2026-10-06T06:00Z")
        app.click(signal, "Готово")
        assert "2026-11-02T09:00 completed" in path.read_text()


def test_snoozing_independent_series_signal_preserves_first_deadline(
    tmp_path: Path,
) -> None:
    app = monday(tmp_path)
    card = app.message("/task Ежедневно в 09:00 отчёт, напомни в 08:30 и в срок")
    app.click(card, "Накопить все")
    (early,) = app.tick("2026-10-05T05:30Z")
    app.click(early, "Напомнить через час")
    app.restart()
    assert len(app.tick("2026-10-05T06:00Z")) == 1
    assert len(app.tick("2026-10-05T06:30Z")) == 1


def test_corrected_fold_can_be_completed(tmp_path: Path) -> None:
    app = Scenario(tmp_path, "Europe/Berlin")
    app.sent = app.now = datetime.fromisoformat("2026-10-24T00:00Z")
    app.message("/task Ежедневно в 02:30 отчёт")
    (path,) = tmp_path.rglob("*.md")
    path.write_text(
        path.read_text().replace(
            "status: active",
            'status: active\nmissed_policy: skip\nexceptions: ["2026-10-25T02:30 moved 2026-10-25T03:30"]',
        )
    )
    app.tick("2026-10-24T00:01Z")
    app.tick("2026-10-24T00:02Z")
    (moved,) = app.tick("2026-10-25T02:30Z")
    app.click(moved, "Готово")
    assert "2026-10-25T02:30 completed" in path.read_text()
