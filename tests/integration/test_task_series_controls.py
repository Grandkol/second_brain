import asyncio
from datetime import datetime
from pathlib import Path
from shutil import copyfile

import pytest
from ruamel.yaml import YAML

from tests.disk import fail_directory_sync
from tests.integration.test_task_obsidian import proof
from tests.integration.test_task_series import monday

pytestmark = pytest.mark.usefixtures("database")


def test_bounded_interval(tmp_path: Path) -> None:
    app = monday(tmp_path)
    prompt = app.message("Каждые 8 часов в течение недели Проверить")
    assert "начал" in prompt.text and not list(tmp_path.rglob("*.md"))
    app.restart()
    app.click(prompt, "Пн 05.10 · 09:00")
    card = app.messages[-1]
    assert "05.10.2026 09:00" in card.text and "12.10.2026 09:00" in card.text
    app.click(card, "Продолжить расписание")
    assert app.message("/today").text.count("Проверить") == 2
    assert len(app.tick("2026-10-05T06:00Z", workers=2)) == 1
    assert len(app.tick("2026-10-05T14:00Z", workers=2)) == 1
    app.restart()
    assert len(app.tick("2026-10-11T22:00Z", workers=2)) == 1
    assert not app.tick("2026-10-12T06:00Z")
    assert "13.10.2026" not in app.message("/week").text


def test_after_completion_keeps_one_open_across_crash_and_sync(tmp_path: Path) -> None:
    vault, peer = tmp_path / "server", tmp_path / "desktop"
    vault.mkdir()
    peer.mkdir()
    app = monday(vault)
    card = app.message("Читать сегодня в 9, повтор через три дня после выполнения")
    assert "после выполнения" in card.text
    assert app.message("/week").text.count("Читать") == 1
    app.now = datetime.fromisoformat("2026-10-07T13:15+03:00")
    with (
        fail_directory_sync(vault / "Inbox", asyncio.CancelledError()),
        pytest.raises(asyncio.CancelledError),
    ):
        app.click(card, "Выполнено")
    app.restart()
    app.click(card, "Выполнено")
    active = app.message("/tasks").text
    assert active.count("Читать") == 1 and "10.10.2026 13:15" in active
    (server,) = (vault / "Inbox").glob("*.md")
    copy = copyfile(server, peer / server.name)
    assert "Общая версия подтверждена" in app.message(proof(copy), 4).text
    copy.write_text(
        copy.read_text().replace(
            '"]\n---', '", "2026-10-10T13:15 completed 2026-10-11T08:30:00Z"]\n---'
        )
    )
    copyfile(copy, server)
    app.restart()
    app.tick("2026-10-11T08:31Z")
    app.tick("2026-10-11T08:32Z")
    active = app.message("/tasks").text
    assert active.count("Читать") == 1 and "14.10.2026 11:30" in active
    app.restart()
    (signal,) = app.tick("2026-10-14T08:30Z", workers=2)
    assert "Сейчас · 11:30" in signal.text


@pytest.mark.parametrize(
    "button", ["Выполнено", "Отменить задачу"], ids=["done", "cancel"]
)
def test_until_done_is_one_task(tmp_path: Path, button: str) -> None:
    app = monday(tmp_path)
    prompt = app.message("Напоминай каждый день, пока не выполню")
    app.click(prompt, "Пн 05.10 · 09:00")
    card = app.messages[-1]
    assert "до выполнения" in card.text
    assert app.message("/week").text.count("Напоминай") == 1
    assert len(app.tick("2026-10-05T06:00Z")) == 1
    app.restart()
    (second,) = app.tick("2026-10-06T06:00Z", workers=2)
    assert app.message("/overdue").text.count("Напоминай") == 1
    app.close_from_alarm(second, button)
    app.restart()
    assert "Напоминай" not in app.message("/tasks").text
    assert not app.tick("2026-10-07T06:00Z")


def test_skip_instance_is_confirmed_once_and_does_not_shift_dates(
    tmp_path: Path,
) -> None:
    app = monday(tmp_path)
    card = app.message("Читать каждый день в 9")
    app.click(card, "Накопить все")
    first = app.messages[-1]
    app.click(first, "Этот экземпляр")
    preview = app.messages[-1]
    assert "05.10.2026" in preview.text and "остальные" in preview.text
    app.click(preview, "Выйти")
    app.click(preview, "Пропустить экземпляр")
    assert "exceptions" not in app.read()
    app.click(app.messages[-1], "Этот экземпляр")
    confirm = app.messages[-1]
    app.restart()
    app.click(confirm, "Пропустить экземпляр")
    app.click(confirm, "Пропустить экземпляр")
    app.click(first, "Перенести срок")
    assert app.read()["exceptions"] == [
        "2026-10-05T09:00 skipped 2026-10-05T05:00:00+00:00"
    ]
    assert not app.tick("2026-10-05T06:00Z")
    assert "06.10.2026 09:00" in app.message("/week").text
    (signal,) = app.tick("2026-10-06T06:00Z")
    app.click(signal, "Открыть задачу")
    assert "05.10.2026" in app.messages[-1].text and "пропущен" in app.messages[-1].text


@pytest.mark.parametrize(
    ("policy", "debts"),
    [("Продолжить расписание", 0), ("Оставить один", 1), ("Накопить все", 2)],
    ids=["skip", "one", "all"],
)
def test_pause_excludes_dates_and_advance_signals(
    tmp_path: Path, policy: str, debts: int
) -> None:
    app = monday(tmp_path)
    card = app.message("Читать каждый день в 9, напомни за 24 часа и в срок")
    app.click(card, policy)
    page = app.message("/week")
    app.click(app.open_task(page, 3), "Пауза")
    preview = app.messages[-1]
    assert "07.10.2026" in preview.text and "долг" in preview.text
    app.click(preview, "До 10.10.2026")
    assert (
        "07.10.2026" in app.messages[-1].text and "10.10.2026" in app.messages[-1].text
    )
    app.restart()
    app.tick("2026-10-05T06:00Z")
    app.tick("2026-10-06T06:00Z")
    for day in (7, 8, 9):
        assert not app.tick(f"2026-10-{day:02d}T06:00Z")
        today = app.message("/today").text
        assert today.count("Читать") == debts
        assert " · 0" in today.splitlines()[0]
    assert app.message("/overdue").text.count("Читать") == debts
    app.restart()
    due = app.tick("2026-10-10T06:00Z")
    assert len(due) == (0 if debts == 1 else 2)


def test_resume_limited_series_preserves_skipped_hours(tmp_path: Path) -> None:
    app = monday(tmp_path)
    card = app.message("/task Читать каждые 8 часов в течение недели с 09:00")
    app.click(card, "Накопить все")
    app.click(app.messages[-1], "Пауза")
    app.click(app.messages[-1], "До 12.10.2026")
    assert not app.tick("2026-10-06T06:01Z")
    app.restart()
    paused = app.open_task(app.message("/tasks"))
    app.click(paused, "Возобновить")
    assert "06.10.2026" in app.messages[-1].text
    app.click(app.messages[-1], "Подтвердить")
    app.restart()
    assert "Читать" not in app.message("/overdue").text
    assert len(app.tick("2026-10-06T14:00Z", workers=2)) == 1
    assert all("🔔" not in msg.text for msg in app.tick("2026-10-12T06:00Z"))


def test_future_rule_keeps_history_and_missing_day(tmp_path: Path) -> None:
    app = monday(tmp_path)
    prompt = app.message("/task Читать каждое 31-е в 09:00")
    app.click(prompt, "Последний день месяца")
    app.click(app.messages[-1], "Накопить все")
    (source,) = (tmp_path / "Inbox").glob("*.md")
    original = source.read_bytes()
    task_id = app.read()["series_id"]
    app.now = datetime.fromisoformat("2026-11-29T08:00+03:00")
    app.click(app.open_task(app.message("/week")), "Этот и последующие")
    options = app.messages[-1]
    assert "30.11.2026" in options.text and "долг" in options.text
    app.click(options, "Ежедневно")
    confirmation = app.messages[-1]
    assert source.read_bytes() == original
    assert "Ежедневно" in confirmation.text
    app.restart()
    app.click(confirmation, "Подтвердить")
    app.click(confirmation, "Подтвердить")
    app.restart()
    assert app.message("/week").text.count("Читать") == 6
    assert app.message("/overdue").text.count("Читать") == 1
    data = YAML(typ="safe").load(source.read_text()[4:].split("\n---")[0])
    assert data["missing_date"] == "last" and data["series_id"] == task_id
    assert data["series_history"] == ["2026-11-29 all monthly"]


def test_hourly_rule_change_preserves_anchor_and_limit(tmp_path: Path) -> None:
    app = monday(tmp_path)
    card = app.message("/task Читать каждые 8 часов в течение недели с 09:00")
    app.click(card, "Накопить все")
    app.click(app.open_task(app.message("/week"), 3), "Этот и последующие")
    app.click(app.messages[-1], "Каждые 12 ч")
    app.click(app.messages[-1], "Подтвердить")
    app.restart()
    assert app.message("/today").text.count("Читать") == 2
    week = app.message("/week").text
    assert "06.10.2026 01:00" in week and "06.10.2026 13:00" in week
    assert "06.10.2026 09:00" not in week
    app.now = datetime.fromisoformat("2026-10-12T01:00+03:00")
    last = app.open_task(app.message("/today"))
    app.reschedule(last, "На завтра")
    assert "границ" in app.messages[-1].text
    assert "13.10.2026" not in app.message("/week").text


@pytest.mark.parametrize(
    "phrase",
    ["Каждые 8 часов в течение недели", "Через три дня после выполнения"],
    ids=["hourly", "completion"],
)
def test_interval_without_an_anchor_needs_a_choice(tmp_path: Path, phrase: str) -> None:
    app = monday(tmp_path)
    prompt = app.message(phrase)
    assert "начало" in prompt.text and not list(tmp_path.rglob("*.md"))
    app.click(prompt, "Пн 05.10 · 18:00")
    assert app.read()["due"] == "2026-10-05T18:00"


def test_pause_preserves_earlier_hourly_debts(tmp_path: Path) -> None:
    app = monday(tmp_path)
    card = app.message("Читать каждые 8 часов в течение недели с 09:00")
    app.click(card, "Накопить все")
    app.tick("2026-10-05T06:00Z")
    app.now = datetime.fromisoformat("2026-10-05T09:30+03:00")
    app.click(app.open_task(app.message("/today"), 2), "Пауза")
    app.click(app.messages[-1], "До 06.10.2026")
    app.restart()
    assert "05.10.2026 09:00" in app.message("/overdue").text
    assert not app.tick("2026-10-05T14:00Z")


def test_ordinary_task_keeps_unrelated_pause_metadata(tmp_path: Path) -> None:
    app = monday(tmp_path)
    app.message("Читать сегодня в 9")
    (path,) = tmp_path.rglob("*.md")
    app.message(proof(path), 4)
    path.write_text(
        path.read_text().replace("status: active", "status: active\npauses: 3")
    )
    app.tick("2026-10-05T05:10Z")
    app.tick("2026-10-05T05:11Z")
    (signal,) = app.tick("2026-10-05T06:00Z")
    app.click(signal, "Готово")
    assert app.read()["pauses"] == 3
