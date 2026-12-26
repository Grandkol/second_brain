from datetime import datetime
from pathlib import Path
from shutil import copyfile

import pytest

from tests.integration.scenario import Scenario
from tests.integration.test_task_conflicts import reschedule
from tests.integration.test_task_obsidian import copies, proof
from tests.integration.test_task_series import monday
from tests.test_capture import incoming

pytestmark = pytest.mark.usefixtures("database")


def test_series_field_on_ordinary_task_merges_independently(tmp_path: Path) -> None:
    app, server, peer = copies(tmp_path)
    app.message(proof(peer), 3)
    reschedule(app, "2026-10-06 16:00")
    peer.write_text(
        peer.read_text().replace("status: active", "status: active\npauses: 4")
    )
    copyfile(peer, server)
    app.restart()
    app.tick("2026-10-06T01:00Z")
    app.tick("2026-10-06T01:01Z")
    assert app.read()["pauses"] == 4
    assert app.read()["due"] == "2026-10-06T16:00"


def test_series_rule_cannot_add_occurrences_before_first_due(tmp_path: Path) -> None:
    app = monday(tmp_path)
    card = app.message("/task Читать каждый четверг 15 октября в 9")
    app.click(card, "Накопить все")
    app.click(app.messages[-1], "Вся серия")
    app.click(app.messages[-1], "Ежедневно")
    assert app.read()["repeat"] == "daily"
    assert "Читать" not in app.message("/week").text
    app.now = datetime.fromisoformat("2026-10-15T08:00+03:00")
    assert "Читать" in app.message("/today").text


def test_complete_an_early_successor(tmp_path: Path) -> None:
    app = monday(tmp_path)
    card = app.message(
        "/task Читать 15 октября в 9, повтор через три дня после выполнения"
    )
    app.click(card, "Выполнено")
    app.now = datetime.fromisoformat("2026-10-08T08:00+03:00")
    second = app.open_task(app.message("/today"))
    app.click(second, "Выполнено")
    app.restart()
    assert "11.10.2026 08:00" in app.message("/tasks").text


def test_hourly_yaml_timestamps_survive_obsidian_sync(tmp_path: Path) -> None:
    app = monday(tmp_path)
    card = app.message("/task Читать каждые 8 часов в течение недели с 09:00")
    app.click(card, "Накопить все")
    (path,) = tmp_path.rglob("*.md")
    app.message(proof(path), 3)
    path.write_text(
        path.read_text()
        .replace("2026-10-05T09:00", "2026-10-05T09:00:00")
        .replace("2026-10-12T09:00", "2026-10-12T09:00:00")
    )
    assert "due: 2026-10-05T09:00:00" in path.read_text()
    app.restart()
    app.tick("2026-10-05T05:10Z")
    app.tick("2026-10-05T05:11Z")
    assert app.message("/today").text.count("Читать") == 2


def test_series_keeps_deadlines_and_relative_digest_rules(tmp_path: Path) -> None:
    app = monday(tmp_path)
    card = app.message("/task Читать каждый день до 17, напомни за два дня")
    app.click(card, "Накопить все")
    (digest,) = app.tick("2026-10-05T07:00Z")
    assert "Срок через 2 дн." in digest.text
    assert "Крайний срок" in app.open_task(app.message("/week"), 2).text


@pytest.mark.parametrize("advance", ["накануне", "за два дня"], ids=["prior", "days"])
def test_digest_paused_at_signal_time(tmp_path: Path, advance: str) -> None:
    app = monday(tmp_path)
    card = app.message(f"/task Читать каждый день в 17, напомни {advance}")
    app.click(card, "Накопить все")
    app.click(app.open_task(app.message("/week"), 3), "Пауза")
    app.click(app.messages[-1], "До 10.10.2026")
    (digest,) = app.tick("2026-10-09T07:00Z")
    assert "⚠" not in digest.text
    (resumed,) = app.tick("2026-10-10T07:00Z")
    assert "⚠" in resumed.text


def test_daily_request_beats_payment_category(tmp_path: Path) -> None:
    app = monday(tmp_path)
    app.message("/task Напоминай каждый день в 17 оплатить счёт, пока не выполню")
    assert app.read()["reminders"] == ["due"]
    assert len(app.tick("2026-10-05T14:00Z")) == 1
    assert len(app.tick("2026-10-06T14:00Z")) == 1


def test_category_choice_after_deadline_needs_confirmation(tmp_path: Path) -> None:
    app = monday(tmp_path)
    question = app.message("/task Купить билет на поезд сегодня в 17")
    app.now = datetime.fromisoformat("2026-10-05T17:10+03:00")
    app.click(question, "Поездка")
    assert not list(tmp_path.rglob("*.md"))
    assert "прошли" in app.messages[-1].text


def reply(app: Scenario, text: str) -> None:
    app.feed(
        incoming(
            text=text,
            message_id=1000 + len(app.messages),
            date=app.now,
            reply_to_message=incoming(message_id=100 + len(app.messages)).message,
        )
    )


@pytest.mark.parametrize(
    "phrase",
    ["Купить до 5 кг яблок", "Купить батарейки в 5 упаковках"],
    ids=["weight", "packs"],
)
def test_quantity_has_no_schedule(tmp_path: Path, phrase: str) -> None:
    app = monday(tmp_path)
    app.message("/task " + phrase)
    assert "due" not in app.read()


@pytest.mark.parametrize(
    "phrase",
    [
        "Проверить 123 числа в 12",
        "Завтра в 150 позвонить",
        "До 20.12.25 позвонить",
        "Позвонить через 1 час 30 минут",
        "Встреча в пятницу в 15 или 16",
        "Встреча завтра с 14 до 16 или с 17 до 19",
        "Позвонить завтра в 18:30 утра",
    ],
    ids=["day", "hour", "year", "compound", "hours", "events", "conflict"],
)
def test_partial_or_ambiguous_time_needs_an_answer(tmp_path: Path, phrase: str) -> None:
    app = monday(tmp_path)
    response = app.message("/task " + phrase)
    assert "Уточните" in response.text
    assert not list(tmp_path.rglob("*.md"))


def test_evening_applies_to_precise_hour(tmp_path: Path) -> None:
    app = monday(tmp_path)
    app.message("/task Завтра в 7:30 вечера позвонить")
    assert app.read()["due"] == "2026-10-06T19:30"


def test_dotted_hour_keeps_known_day(tmp_path: Path) -> None:
    app = monday(tmp_path)
    app.message("/task Позвонить 28 декабря в 25:00")
    app.restart()
    reply(app, "в 15.30")
    assert app.read()["due"] == "2026-12-28T15:30"


def test_event_list_converts_both_dates(tmp_path: Path) -> None:
    app = monday(tmp_path)
    app.message("/task Завтра с 17 до 19 тренировка")
    app.message("/settings 10:00 Asia/Tokyo", 3)
    assert "06.10.2026 23:00–07.10.2026 01:00" in app.message("/week", 4).text


def test_event_moves_by_elapsed_time(tmp_path: Path) -> None:
    app = Scenario(tmp_path, "Europe/Berlin")
    app.now = app.sent = datetime.fromisoformat("2027-03-27T09:00+01:00")
    card = app.message("/task Завтра с 01:30 до 03:30 концерт")
    app.reschedule(card, "Выбрать дату")
    reply(app, "29 марта в 14")
    app.click(app.messages[-1], "Применить")
    assert app.read()["event_end"] == "2027-03-29T15:00"


@pytest.mark.parametrize("order", ["first", "second"])
def test_overlap_moves_only_the_selected_occurrence(tmp_path: Path, order: str) -> None:
    app = monday(tmp_path)
    card = app.message("/task Читать каждый день с 14 до 16")
    app.click(card, "Накопить все")
    notice = app.message(
        "/task Завтра "
        + ("с 15 до 17" if order == "first" else "с 13 до 15")
        + " концерт",
        3,
    )
    assert (
        "Пересечение · 1 ч" in notice.text and "06.10.2026 14:00–16:00" in notice.text
    )
    app.click(notice, "Перенести")
    app.click(app.messages[-1], "Событие 1" if order == "first" else "Событие 2")
    app.click(app.messages[-1], "Этот экземпляр")
    app.restart()
    reply(app, "в 18")
    preview = app.messages[-1]
    assert "06.10.2026 18:00–20:00" in preview.text
    app.click(preview, "Применить")
    app.restart()
    week = app.message("/week", 4).text
    for interval in (
        "05.10.2026 14:00–16:00",
        "06.10.2026 18:00–20:00",
        "07.10.2026 14:00–16:00",
    ):
        assert interval in week
    (path,) = [
        p for p in (tmp_path / "Inbox").glob("*.md") if "Читать" in p.read_text()
    ]
    assert "2026-10-06T14:00 moved 2026-10-06T18:00" in path.read_text()


def test_day_button_preserves_event_end(tmp_path: Path) -> None:
    app = monday(tmp_path)
    prompt = app.message("/task Встреча в выходные с 14 до 16")
    app.restart()
    app.click(prompt, "Вс 11.10 · 14:00")
    assert app.read()["event_end"] == "2026-10-11T16:00"


def test_move_day_button_preserves_requested_signals(tmp_path: Path) -> None:
    app = monday(tmp_path)
    app.reschedule(app.message("/task Позвонить в 17"), "Выбрать дату")
    reply(app, "на следующей неделе в 15, напомни за час")
    app.restart()
    app.click(app.messages[-1], "Вт 13.10 · 15:00")
    app.click(app.messages[-1], "Применить")
    assert app.read()["reminders"] == ["before 60"]


@pytest.mark.parametrize("kind", ["invalid", "alternative", "full"])
def test_correct_one_reminder_keeps_task_and_other_signals(
    tmp_path: Path, kind: str
) -> None:
    app = monday(tmp_path)
    hour = "11:00 или 12:00" if kind == "alternative" else "25:00"
    body = f"Завтра в 15 встреча, напомни за час и в {hour}"
    prompt = app.message("/task " + body)
    assert not list(tmp_path.rglob("*.md"))
    app.restart()
    if kind == "alternative":
        app.click(prompt, "Вт 06.10 · 11:00")
    else:
        reply(app, "в 11:00" if kind == "invalid" else "Завтра в 15, напомни в 11:00")
    saved = app.read()
    assert saved["due"] == "2026-10-06T15:00" and saved["body"] == body
    assert saved["reminders"] == ["before 60", "2026-10-06T08:00:00+00:00"]
    assert len(app.tick("2026-10-06T08:00Z")) == 1
    assert len(app.tick("2026-10-06T11:00Z")) == 1
    assert not app.tick("2026-10-06T12:00Z")


def test_signal_correction_when_moving_keeps_proposed_date(tmp_path: Path) -> None:
    app = monday(tmp_path)
    app.reschedule(app.message("/task Позвонить в 17"), "Выбрать дату")
    reply(app, "завтра в 15, напомни в 11:00 или 12:00")
    app.restart()
    app.click(app.messages[-1], "Вт 06.10 · 11:00")
    app.click(app.messages[-1], "Применить")
    assert app.read()["due"] == "2026-10-06T15:00"
    assert app.read()["reminders"] == ["2026-10-06T08:00:00+00:00"]


def test_event_interval_alternatives_keep_known_date(tmp_path: Path) -> None:
    app = monday(tmp_path)
    app.message("/task Встреча завтра с 14 до 16 или с 17 до 19")
    reply(app, "с 17 до 19")
    assert app.read()["due"] == "2026-10-06T17:00"
    assert app.read()["event_end"] == "2026-10-06T19:00"


def test_quantity_does_not_remove_explicit_clock_or_full_date(tmp_path: Path) -> None:
    app = monday(tmp_path)
    app.message("/task Купить до 5 кг яблок 28.12.2027 г. в 17:00")
    assert app.read()["due"] == "2027-12-28T17:00"


def test_moved_signal_preview_asks_for_new_deadline(tmp_path: Path) -> None:
    app = monday(tmp_path)
    app.reschedule(app.message("/task Позвонить в 17"), "Выбрать дату")
    reply(app, "завтра в 15, напомни в 25:00")
    reply(app, "в 11:00")
    assert "Ответьте новым сроком" in app.messages[-1].text


def test_incompatible_deadline_then_time_preserves_event(tmp_path: Path) -> None:
    app = monday(tmp_path)
    app.reschedule(app.message("/task Завтра с 14 до 16 концерт"), "Выбрать дату")
    reply(app, "к пятнице в 17")
    assert "Уточните" in app.messages[-1].text
    app.restart()
    reply(app, "в 18")
    preview = app.messages[-1]
    assert "09.10.2026 18:00–20:00" in preview.text
    app.click(preview, "Применить")
    assert app.read()["event_end"] == "2026-10-09T20:00"
    assert "due_kind" not in app.read()


def test_preview_hour_correction_preserves_requested_advance(tmp_path: Path) -> None:
    app = monday(tmp_path)
    app.reschedule(app.message("/task Позвонить в 17"), "Выбрать дату")
    reply(app, "завтра в 15, напомни за час")
    app.restart()
    reply(app, "в 18")
    preview = app.messages[-1]
    assert "Напоминание · 06.10.2026 17:00" in preview.text
    app.click(preview, "Применить")
    assert app.read()["due"] == "2026-10-06T18:00"
    assert app.read()["reminders"] == ["before 60"]


@pytest.mark.parametrize(
    ("phrase", "expected"),
    [
        ("Завтра в 5 упаковать вещи", "2026-10-06T17:00"),
        ("Купить до 5 литров молока", None),
    ],
    ids=["pack-verb", "litres"],
)
def test_quantity_requires_a_unit_noun(
    tmp_path: Path, phrase: str, expected: str | None
) -> None:
    app = monday(tmp_path)
    app.message("/task " + phrase)
    assert app.read().get("due") == expected


@pytest.mark.parametrize("decision", ["keep", "exit", "menu-exit", "stale", "confirm"])
def test_future_rule_from_overlap_remains_bound_to_both_events(
    tmp_path: Path, decision: str
) -> None:
    app = monday(tmp_path)
    app.click(app.message("/task Читать каждый день с 14 до 16"), "Накопить все")
    notice = app.message("/task Завтра с 15 до 17 концерт", 3)
    app.click(notice, "Перенести")
    app.click(app.messages[-1], "Событие 1")
    scope = app.messages[-1]
    app.click(scope, "Этот и последующие")
    if decision == "menu-exit":
        menu = app.messages[-1]
        files = {p: p.read_bytes() for p in (tmp_path / "Inbox").glob("*.md")}
        app.click(menu, "Выйти")
        assert "устарел" not in app.messages[-1].text
        app.click(menu, "Только Пт")
        assert "Подтвердить" not in str(app.messages[-1].reply_markup)
        assert all(p.read_bytes() == original for p, original in files.items())
        return
    app.click(app.messages[-1], "Только Пт")
    preview = app.messages[-1]
    app.restart()
    if decision == "keep":
        app.click(scope, "Оставить оба")
        assert "Оба события" in app.messages[-1].text
    elif decision == "exit":
        app.click(preview, "Выйти")
        assert "устарел" not in app.messages[-1].text
    elif decision == "stale":
        peer = next(
            p for p in (tmp_path / "Inbox").glob("*.md") if "концерт" in p.read_text()
        )
        peer.write_text(peer.read_text().replace("концерт", "хор"))
    files = {p: p.read_bytes() for p in (tmp_path / "Inbox").glob("*.md")}
    app.click(preview, "Подтвердить")
    if decision == "confirm":
        assert (
            'repeat: "weekly"'
            in next(p for p in files if "Читать" in p.read_text()).read_text()
        )
    else:
        assert all(p.read_bytes() == original for p, original in files.items())
