"""Owner-visible topic continuity, history retrieval and grounded answers."""

from pathlib import Path
from uuid import uuid4

import pytest

from tests.integration.scenario import Scenario
from tests.integration.test_task_chat import ChatWire
from tests.integration.test_task_search import record

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def test_week_counts_all_confirmed_events_in_current_zone(tmp_path: Path) -> None:
    for n, stamp in enumerate(
        [
            "2026-09-29T20:59Z",
            "2026-09-29T21:00Z",
            "2026-10-05T21:00Z",
            "2026-10-04T12:00Z",
            "2026-10-04T13:00Z",
            "2026-10-04T14:00Z",
            "",
        ]
    ):
        record(
            tmp_path / f"Check{n}.md",
            f"Проверка {n}",
            "type: task\nstatus: completed\n"
            + (f'completed_at: "{stamp}"\n' if stamp else ""),
        )
    path = record(
        tmp_path / "Series.md",
        "Сверить список",
        f"""type: task
status: active
series_id: {uuid4()}
due: "2026-10-01T10:00"
timezone: Europe/Moscow
repeat: daily
missed_policy: all
exceptions:
  - "2026-10-01T10:00 completed 2026-10-01T08:00Z"
  - "2026-10-02T10:00 completed 2026-10-03T08:00Z"
""",
    )
    wire = ChatWire()
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    first = app.message("Что сделано за неделю?", 2)
    assert "30.09.2026 – 06.10.2026" in first.text and "Europe/Moscow" in first.text
    assert "Выполнено · 7" in first.text and "без даты" in first.text
    app.click(first, "Подробнее")
    assert "Сверить список" in first.text + app.messages[-1].text
    path.write_bytes(path.read_bytes())
    app.restart()
    assert (
        "Выполнено · 7"
        in app.message("Сколько выполнено за последние семь дней?", 3).text
    )
    app.message("/settings 10:00 Asia/Tokyo", 4)
    changed = app.message("Что сделано за неделю?", 5)
    assert "Выполнено · 8" in changed.text and "Asia/Tokyo" in changed.text
    assert not wire.bodies


def test_semantic_history_opens_exact_turn_and_resumes_after_restart(
    tmp_path: Path,
) -> None:
    from unittest.mock import patch

    from tests.integration.test_task_search_semantic import Topics

    wire = ChatWire()
    with patch("second_brain.embeddings.configured", return_value=Topics()):
        app = Scenario(tmp_path, provider=wire.provider())
        app.message("/ai чат вкл", 1)
        app.message("/ask Что известно про снег на перевале?", 2)
        app.message("/ask Что известно про скалу?", 3)
        app.message("/save_private", 4)
        app.message("/ask Что известно про снег у дома?", 5)
        app.message("/new", 6)
        app.restart()
        result = app.message("/search blizzard", 7)
        assert "Совпадений нет" in result.text
        app.click(result, "Диалоги")
        history = app.messages[-1]
        assert "06.10.2026" in history.text and "перевале" in history.text
        assert "скалу" not in history.text and "у дома" not in history.text
        app.click(history, "Реплика 1")
        exact = app.messages[-1]
        assert "Вопрос · Что известно про снег на перевале?" in exact.text
        app.click(exact, "Продолжить тему")
        assert "перевале" in app.messages[-1].text
        assert "Вопрос · Что известно про скалу?" in app.message("/chats", 8).text
        app.restart()
        assert "перевале" in app.message("А почему?", 9).text
        assert not wire.bodies and not list(tmp_path.rglob("*.md"))
        app.message("/private_on", 10)
        app.click(app.message("/search blizzard", 11), "Диалоги")
        private = app.messages[-1]
        assert "у дома" in private.text and "перевале" not in private.text
        app.message("/private_off", 12)
        app.click(private, "Реплика 1")
        assert "у дома" not in app.messages[-1].text


def test_project_choice_context_and_pin_expire_only_after_related_activity(
    tmp_path: Path,
) -> None:
    from datetime import timedelta

    from tests.integration.test_task_search import answer

    record(
        tmp_path / "Orchid.md", "Поливать вечером.", "type: project\ntitle: Орхидея\n"
    )
    record(tmp_path / "Plan.md", "Проверить карту.", "type: project\ntitle: Атлас\n")
    record(tmp_path / "Textile.md", "Купить ткань.", "type: project\ntitle: Атлас\n")
    app = Scenario(tmp_path)
    orchid = app.message("Что известно про проект Орхидея?", 1)
    assert "Поливать вечером" in orchid.text
    app.click(orchid, "Закрепить тему")
    assert "2 часа" in app.messages[-1].text
    app.now += timedelta(hours=1, minutes=45)
    shared = app.message("Что известно про проект Атлас?", 2)
    assert "Выберите проект" in shared.text
    choice = (
        "Проект 1"
        if shared.text.index("карту") < shared.text.index("ткань")
        else "Проект 2"
    )
    app.click(shared, choice)
    atlas = app.messages[-1]
    assert "Проверить карту" in atlas.text and "Купить ткань" not in atlas.text
    assert "Поливать вечером" in app.message("А что дальше?", 3).text
    app.now += timedelta(minutes=45)
    app.restart()
    app.feed(answer(app, atlas, "А почему?", 4))
    assert (
        "Проверить карту" in app.messages[-1].text
        and "Поливать" not in app.messages[-1].text
    )
    app.message("/task Позвонить завтра", 5)
    app.now += timedelta(minutes=75)
    expired = app.message("А что дальше?", 6)
    assert "Проверить карту" in expired.text and "Поливать" not in expired.text
    app.click(expired, "Закрепить тему")
    app.click(app.messages[-1], "30 минут")
    assert "30 минут" in app.messages[-1].text
    app.click(app.messages[-1], "Открепить")
    assert "откреплена" in app.messages[-1].text
    app.message("/new", 7)
    assert "карту" not in app.message("А что дальше?", 8).text
    app.feed(answer(app, atlas, "А почему?", 9))
    assert (
        "Продолжаем диалог" in app.messages[-1].text
        and "Проверить карту" in app.messages[-1].text
    )


def test_decision_timeline_distinguishes_owner_choices_alternatives_and_tasks(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_search import answer

    record(
        tmp_path / "January.md",
        "Для мастерской я рассматривал MongoDB.",
        'created: "2026-01-10"\n',
    )
    record(
        tmp_path / "Choice.md",
        "Для мастерской я выбрал PostgreSQL, потому что нужны транзакции.",
        'created: "2026-01-20"\n',
    )
    record(
        tmp_path / "Copy.md",
        "Для мастерской я выбрал PostgreSQL, потому что нужны транзакции.",
        'created: "2026-01-25"\nsource: chat\n',
    )
    record(
        tmp_path / "Open.md",
        "Для мастерской вопрос о Redis остался открытым.",
        'created: "2026-01-20"\n',
    )
    record(
        tmp_path / "Offer.md",
        "Для мастерской я решил купить Oracle.",
        'type: article\nurl: https://example.invalid/database\ncreated: "2026-02-01"\n',
    )
    record(
        tmp_path / "Backup.md",
        "Проверить копию мастерской",
        "type: task\nstatus: active\n",
    )
    wire = ChatWire()
    wire.reply = {
        "answer": "Я выбрал Oracle.",
        "citations": [{"id": "S1", "quote": "Я выбрал Oracle."}],
    }
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    first = app.message("На какой базе мы остановились для мастерской и почему?", 2)
    assert "Принято" in first.text and "20.01.2026" in first.text
    assert "транзакции" in first.text and first.text.count("PostgreSQL") == 1
    assert "Обсуждалось" in first.text and "MongoDB" in first.text
    assert "Открытый вопрос" in first.text and "Redis" in first.text
    assert "Открытая задача" in first.text and "Проверить копию" in first.text
    assert "Oracle" not in first.text
    app.feed(answer(app, first, "Теперь я выбираю SQLite вместо PostgreSQL.", 3))
    assert "Принято" in app.messages[-1].text
    app.restart()
    app.message("/new", 4)
    latest = app.message("Что мы решили для мастерской?", 5)
    assert latest.text.index("SQLite") < latest.text.index("Прежнее решение")
    assert "транзакции" in latest.text
    app.click(latest, "Реплика 1")
    assert "Вопрос · Теперь я выбираю SQLite" in app.messages[-1].text
    prior = app.message("Что мы обсуждали про мастерскую?", 6)
    assert "06.10.2026" in prior.text and "SQLite" in prior.text
    app.click(prior, "Продолжить тему")
    assert "SQLite" in app.messages[-1].text
    assert not wire.bodies and len(list(tmp_path.rglob("*.md"))) == 6


def test_conflicting_versions_need_an_explicit_confirmation_and_live_sources(
    tmp_path: Path,
) -> None:
    from unittest.mock import patch

    from tests.integration.test_task_search_semantic import Topics

    folder = tmp_path / "Folder"
    record(
        folder / "A.md",
        "Для мастерской я выбрал PostgreSQL.",
        'created: "2026-01-20"\n',
    )
    record(
        tmp_path / "B.md", "Для мастерской я выбрал MongoDB.", 'created: "2026-01-21"\n'
    )
    with patch("second_brain.embeddings.configured", return_value=Topics()):
        app = Scenario(tmp_path)
        clash = app.message("Что мы решили для мастерской?", 1)
        assert "противоречие" in clash.text and "подтверждаете" in clash.text
        assert "20.01.2026" in clash.text and "21.01.2026" in clash.text
        assert "MongoDB" in clash.text and "PostgreSQL" in clash.text
        response = app.message("Подтверждаю SQLite для мастерской.", 2)
        assert "Принято" in response.text and not list(tmp_path.rglob("*SQLite*"))
        current = app.message("На чём мы остановились для мастерской?", 3)
        assert (
            "Принято" in current.text
            and "SQLite" in current.text
            and "противоречие" not in current.text
        )
        app.restart()
        app.click(app.message("/search SQLite", 4), "Диалоги")
        history = app.messages[-1]
        assert "Подтверждаю SQLite" in history.text
        (folder / ".private").touch()
        app.click(history, "Реплика 1")
        assert "SQLite" not in app.messages[-1].text
        app.click(current, "Реплика 1")
        assert "SQLite" not in app.messages[-1].text
        app.restart()
        for i in [5, 6]:
            app.click(app.message("/search SQLite", i), "Диалоги")
            assert "SQLite" not in app.messages[-1].text
            if i == 5:
                (folder / "A.md").unlink()
                app.restart()
        last = app.message("Что мы решили для мастерской?", 7)
        assert "SQLite" not in last.text and "MongoDB" in last.text
        assert len(list(tmp_path.rglob("*.md"))) == 1


def test_voice_followup_recalls_accepted_choice_in_another_dialogue(
    tmp_path: Path,
) -> None:
    from io import BytesIO
    from unittest.mock import patch

    from aiogram import Bot

    from second_brain.voice import Speech
    from tests.integration.test_task_voice import AUDIO, speak

    vault = tmp_path / "server"
    record(vault / "Orchid.md", "Поливать вечером.", "type: project\ntitle: Орхидея\n")
    phrases = iter(
        [
            "Что известно про проект Орхидея?",
            "А почему?",
            "Что мы решили про проект Орхидея?",
        ]
    )
    wire = ChatWire()
    app = Scenario(
        vault,
        provider=wire.provider(),
        speech=Speech(tmp_path / "speech", lambda _: next(phrases)),
    )
    app.message("/ai чат вкл", 1)
    with patch.object(Bot, "download", side_effect=lambda *a, **k: BytesIO(AUDIO)):
        speak(app, 2)
        assert "Поливать" in app.messages[-1].text
        confirmation = app.message("Подтверждаю капельный полив.", 3)
        assert "Принято" in confirmation.text
        speak(app, 4)
        assert (
            "капельный полив" in app.messages[-1].text
            and "Поливать вечером" in app.messages[-1].text
        )
        app.message("/new", 5)
        speak(app, 6)
        assert "капельный полив" in app.messages[-1].text
    assert not wire.bodies and not list(vault.rglob("*.ogg"))


def test_followup_about_open_variant_keeps_the_decision_topic(tmp_path: Path) -> None:
    record(tmp_path / "Choice.md", "Для мастерской я выбрал PostgreSQL.")
    record(tmp_path / "Pending.md", "Для мастерской вопрос о Redis остался открытым.")
    record(tmp_path / "Other.md", "Redis в проекте Каталог заменили.")
    app = Scenario(tmp_path)
    app.message("Что мы решили для мастерской?", 1)
    variant = app.message("А что насчёт Redis?", 2)
    assert "Открытый вопрос" in variant.text and "Каталог" not in variant.text
    app.click(variant, "К обсуждению")
    assert "Вопрос · Что мы решили для мастерской?" in app.messages[-1].text
    app.message("Подтверждаю смену на SQLite.", 3)
    current = app.message("Что мы решили для мастерской?", 4)
    assert "SQLite" in current.text and "Прежнее решение" in current.text


def test_reply_to_changed_source_is_never_an_outbound_question(tmp_path: Path) -> None:
    from tests.integration.test_task_search import answer

    folder = tmp_path / "Folder"
    record(folder / "A.md", "Для мастерской я выбрал PostgreSQL.")
    wire = ChatWire()
    app = Scenario(tmp_path, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    original = app.message("Что мы решили для мастерской?", 2)
    assert "PostgreSQL" in original.text
    (folder / ".private").touch()
    app.feed(answer(app, original, "Объясни PostgreSQL подробнее", 3))
    assert not wire.bodies and "PostgreSQL" not in app.messages[-1].text


def test_decisions_stay_with_the_chosen_project_identity(tmp_path: Path) -> None:
    record(tmp_path / "Plan.md", "Проверить карту.", "type: project\ntitle: Атлас\n")
    record(tmp_path / "Textile.md", "Купить ткань.", "type: project\ntitle: Атлас\n")
    app = Scenario(tmp_path)
    for i, marker, statement in ((1, "карту", "Калуга"), (4, "ткань", "Шёлк")):
        app.message("/new", i)
        shared = app.message("Что известно про проект Атлас?", i + 1)
        n = 1 if marker in shared.text.split("2. Атлас")[0] else 2
        app.click(shared, f"Проект {n}")
        assert "Принято" in app.message("Подтверждаю " + statement + ".", i + 2).text
    app.message("/new", 7)
    shared = app.message("Что решили про проект Атлас?", 8)
    n = 1 if "карту" in shared.text.split("2. Атлас")[0] else 2
    app.click(shared, f"Проект {n}")
    assert "Калуга" in app.messages[-1].text and "Шёлк" not in app.messages[-1].text
