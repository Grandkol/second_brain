from datetime import datetime
from pathlib import Path

import pytest

from tests.integration.scenario import visible
from tests.integration.test_task_series import monday

pytestmark = pytest.mark.usefixtures("database")


def test_context_move_requires_current_owner_confirmation(tmp_path: Path) -> None:
    app = monday(tmp_path)
    app.message("/task Встреча в 15, напомни в срок")
    original = app.read()
    preview = app.message("Лучше в 17", 3)
    assert all(word in preview.text for word in ("Встреча", "15:00", "17:00"))
    app.click(preview, "Подтвердить", sender=18)
    app.click(preview, "Подтвердить", group=True)
    assert app.read() == original
    app.restart()
    app.click(preview, "Подтвердить")
    assert app.read()["due"] == "2026-10-05T17:00"
    app.sent = datetime.fromisoformat("2026-10-05T08:30+03:00")
    app.now = datetime.fromisoformat("2026-10-05T08:45+03:00")
    relative = app.message("Лучше через час", 4)
    assert "09:30" in relative.text
    app.click(relative, "Подтвердить")
    assert app.read()["due"] == "2026-10-05T09:30"
    app.click(preview, "Подтвердить")
    assert app.read()["id"] == original["id"]
    assert app.read()["due"] == "2026-10-05T09:30"
    assert len(app.tick("2026-10-05T06:30Z")) == 1
    assert not app.tick("2026-10-05T12:00Z")


def test_named_completion_asks_which_and_closes_only_one(tmp_path: Path) -> None:
    app = monday(tmp_path)
    app.message("/task Оплатить интернет дома в 13")
    app.message("/task Оплатить интернет на даче в 14", 3)
    choice = app.message("Я уже оплатил интернет", 4)
    assert "дома" in choice.text and "даче" in choice.text
    app.click(choice, "Выбрать 2")
    preview = app.messages[-1]
    assert "даче" in preview.text and "дома" not in preview.text
    assert "выполн" in preview.text
    assert all("status: active" in p.read_text() for p in tmp_path.rglob("*.md"))
    app.click(preview, "Подтвердить")
    app.click(choice, "Выбрать 1")
    assert len(app.tick("2026-10-05T10:00Z")) == 1
    assert not app.tick("2026-10-05T11:00Z")
    assert "даче" not in visible(app.message("/tasks"))


def test_additional_signal_survives_restart(tmp_path: Path) -> None:
    app = monday(tmp_path)
    app.message("/task Подготовить отчёт в 12, напомни в срок")
    preview = app.message("Напомни об отчёте ещё раз через час", 3)
    assert "Подготовить" in preview.text and "09:00" in preview.text
    app.restart()
    app.click(preview, "Подтвердить")
    app.click(preview, "Подтвердить")
    assert app.read()["due"] == "2026-10-05T12:00"
    assert len(app.tick("2026-10-05T06:00Z")) == 1
    assert len(app.tick("2026-10-05T09:00Z")) == 1


def test_group_stale_preview_and_cancel(tmp_path: Path) -> None:
    from shutil import copyfile

    vault, peer = tmp_path / "server", tmp_path / "desktop"
    vault.mkdir()
    peer.mkdir()
    app = monday(vault)
    app.message("/task Читать в 12, напомни в срок")
    app.message("/task Купить хлеб в 13, напомни в срок", 3)
    files = list(vault.rglob("*.md"))
    before = [p.read_bytes() for p in files]
    phrase = "Перенеси всё невыполненное на завтра"
    preview = app.message(phrase, 4)
    assert all(
        t in preview.text
        for t in ("Читать", "Купить", "06.10.2026 12:00", "06.10.2026 13:00")
    )
    app.click(preview, "Отмена")
    app.click(preview, "Подтвердить")
    assert before == [p.read_bytes() for p in files]
    preview = app.message(phrase, 5)
    server = next(p for p in files if "Читать" in p.read_text())
    desktop = copyfile(server, peer / server.name)
    desktop.write_text(desktop.read_text().replace("Читать", "Прочитать"))
    copyfile(desktop, server)
    current = [p.read_bytes() for p in files]
    app.click(preview, "Подтвердить")
    newer = app.messages[-1]
    assert "Прочитать" in newer.text and "Купить" in newer.text
    assert [p.read_bytes() for p in files] == current
    app.message("/task Позвонить в 14, напомни в срок", 6)
    app.click(newer, "Подтвердить")
    assert all("2026-10-06T" in p.read_text() for p in files)
    assert not app.tick("2026-10-05T09:00Z")
    assert not app.tick("2026-10-05T10:00Z")
    assert len(app.tick("2026-10-05T11:00Z")) == 1
    assert len(app.tick("2026-10-06T09:00Z")) == 1
    assert len(app.tick("2026-10-06T10:00Z")) == 1


def test_pause_and_resume_by_name(tmp_path: Path) -> None:
    app = monday(tmp_path)
    card = app.message("Читать каждый день в 9")
    app.click(card, "Накопить все")
    preview = app.message("Поставь серию Читать на паузу до 10 октября", 3)
    assert "Читать" in preview.text and "10.10.2026" in preview.text
    assert "pauses" not in app.read()
    app.click(preview, "Подтвердить")
    assert not app.tick("2026-10-05T06:00Z")
    assert not app.tick("2026-10-06T06:00Z")
    app.sent = app.now = datetime.fromisoformat("2026-10-06T09:30+03:00")
    resume = app.message("Возобнови серию Читать", 4)
    app.click(resume, "Подтвердить")
    app.restart()
    assert "Читать" not in app.message("/overdue").text
    assert len(app.tick("2026-10-07T06:00Z")) == 1


def test_future_rule_and_one_occurrence_keep_history(tmp_path: Path) -> None:
    app = monday(tmp_path)
    card = app.message("Читать каждый день в 9")
    app.click(card, "Накопить все")
    move = app.message("Перенеси Читать на завтра в 11", 3)
    app.click(move, "Этот экземпляр")
    preview = app.messages[-1]
    assert "06.10.2026 11:00" in preview.text
    app.click(preview, "Подтвердить")
    saved = app.read()
    assert saved["exceptions"] == ["2026-10-05T09:00 moved 2026-10-06T11:00"]
    rule = app.message("Измени серию Читать с 7 октября по пятницам", 4)
    assert "07.10.2026" in rule.text and "Пт" in rule.text
    assert "series_history" not in app.read()
    app.click(rule, "Подтвердить")
    app.restart()
    assert app.read()["series_history"] == ["2026-10-06 all daily"]
    assert app.read()["missed_policy"] == "all"
    assert app.read()["exceptions"] == saved["exceptions"]
    assert app.read()["weekdays"] == ["FR"]
    week = app.message("/week").text
    assert "07.10.2026 09:00" not in week and "09.10.2026 09:00" in week


def test_private_matches_stay_local_and_old_context_expires(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from tests.integration.scenario import Scenario
    from tests.integration.test_task_privacy import Recognizer

    fast = Recognizer()
    app = Scenario(tmp_path, fast=fast)
    app.sent = app.now = datetime.fromisoformat("2026-10-05T08:00+03:00")
    app.message("/private_on", 1)
    app.message("/task Синтетика Омега в 15", 2)
    preview = app.message("Лучше в 17", 3)
    assert "Омега" in preview.text and "🔒" in preview.text
    app.message("/private_off", 4)
    start = len(app.messages)
    app.click(preview, "Подтвердить")
    assert "Уточните" in app.message("Лучше в 18", 5).text
    app.message("Заверши Омега", 6)
    app.message("Перенеси всё невыполненное на завтра", 7)
    app.message("/private_on", 8)
    app.click(preview, "Подтвердить")
    assert "Уточните" in app.message("Лучше в 17", 9).text
    assert all("Омега" not in msg.text for msg in app.messages[start:])
    assert app.read()["due"] == "2026-10-05T15:00"
    assert not fast.calls and "Омега" not in caplog.text


def test_lost_context_and_private_folder_block_existing_preview(tmp_path: Path) -> None:
    app = monday(tmp_path)
    assert "Уточните" in app.message("Лучше в 17", 1).text
    app.message("/task Встреча в 15", 2)
    preview = app.message("Лучше в 17", 3)
    (tmp_path / "Inbox" / ".private").touch()
    app.click(preview, "Подтвердить")
    assert "Встреча" not in app.messages[-1].text
    assert app.read()["due"] == "2026-10-05T15:00"
    (tmp_path / "Inbox" / ".private").unlink()
    app.now = app.sent = datetime.fromisoformat("2026-10-05T08:31+03:00")
    assert "Уточните" in app.message("Лучше в 18", 4).text


def test_group_rechecks_access_before_first_write(tmp_path: Path) -> None:
    app = monday(tmp_path)
    app.message("/task Читать в 12, напомни в срок")
    app.message("/task Позвонить в 13, напомни в срок", 3)
    files = list(tmp_path.rglob("*.md"))
    before = [p.read_bytes() for p in files]
    preview = app.message("Перенеси всё невыполненное на завтра", 4)
    other = next(f for f in files if "Позвонить" in f.read_text())
    other.chmod(0o400)
    app.click(preview, "Подтвердить")
    assert [p.read_bytes() for p in files] == before
    assert len(app.tick("2026-10-05T09:00Z")) == 1
    assert len(app.tick("2026-10-05T10:00Z")) == 1


def test_group_only_moves_open_occurrences_through_request_day(tmp_path: Path) -> None:
    app = monday(tmp_path)
    card = app.message("Читать каждый день в 9")
    app.click(card, "Накопить все")
    app.sent = app.now = datetime.fromisoformat("2026-10-06T08:30+03:00")
    preview = app.message("Перенеси всё невыполненное на завтра", 3)
    assert "05.10.2026 09:00" in preview.text and "06.10.2026 09:00" in preview.text
    assert "08.10.2026" not in preview.text
    app.click(preview, "Подтвердить")
    assert app.read()["exceptions"] == [
        "2026-10-05T09:00 moved 2026-10-07T09:00",
        "2026-10-06T09:00 moved 2026-10-07T09:00",
    ]


def test_future_scope_requires_a_second_review(tmp_path: Path) -> None:
    app = monday(tmp_path)
    card = app.message("Читать каждый день в 9")
    app.click(card, "Накопить все")
    scope = app.message("Перенеси Читать на 7 октября", 3)
    app.click(scope, "Этот и последующие")
    app.click(app.messages[-1], "По будням")
    preview = app.messages[-1]
    assert "По будням" in preview.text and "07.10.2026" in preview.text
    assert "series_history" not in app.read()
    app.click(preview, "Подтвердить")
    assert app.read()["series_history"] == ["2026-10-06 all daily"]
    assert app.read()["weekdays"] == ["MO", "TU", "WE", "TH", "FR"]


def test_interrupted_move_recovers_published_schedule_only(tmp_path: Path) -> None:
    import asyncio

    from tests.disk import fail_directory_sync

    app = monday(tmp_path)
    app.message("/task Читать в 12, напомни в срок")
    first = app.message("Лучше в 13", 3)
    app.click(first, "Подтвердить")
    second = app.message("Лучше в 14", 4)
    with (
        fail_directory_sync(tmp_path / "Inbox", asyncio.CancelledError()),
        pytest.raises(asyncio.CancelledError),
    ):
        app.click(second, "Подтвердить")
    app.restart()
    app.click(second, "Подтвердить")
    assert app.read()["due"] == "2026-10-05T14:00"
    app.tick("2026-10-05T05:10Z")
    assert not app.tick("2026-10-05T10:00Z")
    assert len(app.tick("2026-10-05T11:00Z")) == 1


def test_followup_refers_to_last_discussed_task_not_unrelated_capture(
    tmp_path: Path,
) -> None:
    app = monday(tmp_path)
    app.message("/task Читать в 12, напомни в срок")
    app.message("/task Позвонить в 13, напомни в срок", 3)
    app.message("Перенеси Читать на завтра", 4)
    app.restart()
    reply = app.message("Лучше в 17", 5)
    assert "Читать" in reply.text and "Позвонить" not in reply.text
    app.message("Перенеси всё невыполненное на завтра", 6)
    assert "Уточните" in app.message("Лучше в 18", 7).text


def test_obsidian_revision_survives_interrupted_context_edit(tmp_path: Path) -> None:
    import asyncio

    from tests.disk import fail_directory_sync
    from tests.integration.test_task_obsidian import proof

    app = monday(tmp_path)
    app.message("/task Читать в 12, напомни в срок")
    (path,) = tmp_path.rglob("*.md")
    path.write_text(path.read_text() + " · новая редакция")
    command, version = proof(path).rsplit(" ", 1)
    preview = app.message("Лучше в 13", 3)
    with (
        fail_directory_sync(tmp_path / "Inbox", asyncio.CancelledError()),
        pytest.raises(asyncio.CancelledError),
    ):
        app.click(preview, "Подтвердить")
    app.restart()
    assert app.read()["due"] == "2026-10-05T13:00"
    assert version in app.message(command, 4).text


def test_named_move_after_lost_context_preserves_event_duration(tmp_path: Path) -> None:
    app = monday(tmp_path)
    app.message("/task Встреча с 14 до 16")
    app.message("/note Рабочий план", 3)
    assert "Уточните" in app.message("Лучше в 17", 4).text
    preview = app.message("Перенеси встречу на завтра в 17", 5)
    assert "05.10.2026 14:00–16:00" in preview.text
    assert "06.10.2026 17:00–19:00" in preview.text
    app.click(preview, "Подтвердить")
    assert "06.10.2026 17:00–19:00" in app.message("/tasks").text


def test_cancelled_group_move_delivers_both_original_reminders(tmp_path: Path) -> None:
    app = monday(tmp_path)
    app.message("/task Читать в 12, напомни в срок")
    app.message("/task Купить хлеб в 13, напомни в срок", 3)
    preview = app.message("Перенеси всё невыполненное на завтра", 4)
    assert "Читать" in preview.text and "Купить хлеб" in preview.text
    app.click(preview, "Отмена")
    app.restart()
    (first,) = app.tick("2026-10-05T09:00Z")
    assert "Читать" in first.text
    (second,) = app.tick("2026-10-05T10:00Z")
    assert "Купить хлеб" in second.text
    assert not app.tick("2026-10-06T09:00Z")
    assert not app.tick("2026-10-06T10:00Z")
