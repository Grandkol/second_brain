"""Operational rehearsal using disposable stores and a synthetic transport."""

import asyncio
import json
from collections.abc import Iterator
from datetime import timedelta
from hashlib import sha256, shake_256
from pathlib import Path
from shutil import copy2, copytree
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest
from aiogram import Bot
from aiogram.methods import GetMe, GetUpdates
from aiogram.types import Update, User

from second_brain import archive_search
from second_brain.bot import run_bot
from tests.integration.scenario import DB, Scenario, visible
from tests.integration.test_task_import_analysis import command, switch
from tests.integration.test_task_import_search import prepare
from tests.test_capture import DATABASE, OWNER, TOKEN, incoming

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


@pytest.mark.parametrize("policy", ["all", "one"])
def test_only_selected_series_resumes_from_next_signal(
    tmp_path: Path, policy: str
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault)
    key = str(uuid4())
    series = vault / "series.md"
    text = f"""---
type: task
status: active
series_id: {uuid4()}
due: "2026-10-01T09:00"
timezone: Europe/Moscow
repeat: daily
missed_policy: {policy}
reminders: [due]
---
Старая серия
"""
    series.write_text(text.replace("type:", f"id: {key}\ntype:"))
    unknown = vault / "unknown.md"
    unknown.write_text(text.replace("серия", "копия"))
    hidden = vault / ".saved"
    hidden.mkdir()
    dormant = hidden / "earlier.md"
    dormant.write_text(
        text.replace("type:", f"id: {uuid4()}\ntype:").replace("серия", "скрытая")
    )
    command(app, "register")
    dormant.rename(vault / "earlier.md")
    series.rename(vault / "moved.md")
    app.restart()
    assert not app.tick("2026-10-06T00:31+03:00")
    app.restart()
    assert not app.messages and unknown.read_text() == text.replace("серия", "копия")
    assert "Старая" not in app.message("/tasks").text
    command(app, "activate", "--task", key, status=2)
    switch(app)
    activated = command(app, "activate", "--task", key)
    assert activated["next"] == "2026-10-06T09:00:00+03:00"
    app.restart()
    assert not app.tick("2026-10-06T00:32+03:00")
    assert "Старая" not in app.message("/overdue", 4).text
    alarms = app.tick("2026-10-06T09:00+03:00")
    assert any("Старая серия" in a.text for a in alarms)
    assert all("копия" not in a.text for a in alarms)
    assert unknown.read_text() == text.replace("серия", "копия")


def poll(
    app: Scenario, database: str, vault: Path, *updates: Update, idle: bool = False
) -> list[int | None]:
    offsets: list[int | None] = []

    async def telegram(bot: Bot, method: object, **kwargs: object) -> object:
        if isinstance(method, GetMe):
            return User(id=bot.id, is_bot=True, first_name="Demo")
        if isinstance(method, GetUpdates):
            offsets.append(method.offset)
            if idle and len(offsets) == 1:
                app.now += timedelta(days=7)
                return []
            if len(offsets) == 1 + int(idle) and updates:
                return list(updates)
            if app.provider:
                await asyncio.sleep(0.2)
            raise asyncio.CancelledError
        return await app.exchange(bot, method, **kwargs)

    bot = Bot(TOKEN)
    with patch.object(bot.session, "make_request", side_effect=telegram):
        try:
            asyncio.run(
                run_bot(
                    bot,
                    OWNER,
                    vault,
                    database,
                    clock=lambda: app.now,
                    provider=app.provider,
                )
            )
        except asyncio.CancelledError:
            pass
    return offsets


def message(number: int, text: str) -> Update:
    return incoming(
        text=text, message_id=number, date="2026-10-06T00:30+03:00"
    ).model_copy(update={"update_id": number})


def test_restart_requires_same_pair_and_resumes_at_acknowledged_boundary(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "test"
    vault.mkdir()
    app = Scenario(vault)
    note = message(35, "/note Первая")
    assert poll(app, DB, vault, note) == [None, 36]
    assert poll(app, DB, vault, note) == [36, 36]
    assert len(list(vault.rglob("*.md"))) == 1
    vault.rename(tmp_path / "backup")
    vault.mkdir()
    with pytest.raises(ValueError):
        poll(app, DB, vault, message(36, "/note Лишняя"))
    assert not list(vault.iterdir())


ARCHIVE = DATABASE + " dbname=archive_rehearsal"


@pytest.mark.parametrize("restart", [True, False])
def test_poll_after_silence(tmp_path: Path, restart: bool) -> None:
    app = Scenario(tmp_path)
    assert poll(app, DB, tmp_path, message(9100, "/note Первая")) == [None, 9101]
    if restart:
        app.now += timedelta(days=7)
    fresh = message(9101, "/note Вторая").model_copy(update={"update_id": 800})
    offsets = poll(app, DB, tmp_path, fresh, idle=not restart)
    assert offsets == ([None, 801] if restart else [9101, None, 801])
    assert poll(app, DB, tmp_path, fresh) == [801, 801]
    assert len(list((tmp_path / "Inbox").rglob("*.md"))) == 2


def test_empty_polls_do_not_extend_offset_lifetime(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    poll(app, DB, tmp_path, message(9100, "/note Первая"))
    app.now += timedelta(hours=47)
    assert poll(app, DB, tmp_path) == [9101]
    app.now += timedelta(hours=1)
    assert poll(app, DB, tmp_path) == [None]
    with psycopg.connect(DB) as db:
        assert db.execute(
            "SELECT next_update,last_message FROM polling"
        ).fetchone() == (9101, 9100)


def test_upgrade_without_poll_time_preserves_message_boundary(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    old = message(9100, "/note Первая")
    poll(app, DB, tmp_path, old)
    with psycopg.connect(DB) as db:
        db.execute("ALTER TABLE polling DROP COLUMN received_at")
    replies = len(app.messages)
    assert poll(app, DB, tmp_path, old) == [None, 9101]
    assert len(app.messages) == replies
    assert poll(app, DB, tmp_path) == [9101]


@pytest.fixture(autouse=True)
def simulate_local_encoder(monkeypatch: pytest.MonkeyPatch) -> None:
    from second_brain.local_model import LocalModel

    # Exercise the production model selection and decision path offline.
    # These synthetic vectors measure no personal search quality.
    def encode(self: LocalModel, texts: list[str], *, query: bool) -> list[list[float]]:
        return [
            [float(v) - 127.5 for v in shake_256(text.encode()).digest(384)]
            for text in texts
        ]

    monkeypatch.setattr(LocalModel, "encode", encode)
    monkeypatch.setenv("SEARCH_MODEL", "minilm")


@pytest.fixture
def rehearsal(
    tmp_path: Path,
    database: psycopg.Connection[tuple[object, ...]],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Scenario]:
    test = tmp_path / "test" / "vault"
    test.mkdir(parents=True)
    (tmp_path / "vault").mkdir()
    (tmp_path / "remote").mkdir(mode=0o700)
    monkeypatch.setenv("ARCHIVE_DATABASE_URL", ARCHIVE)
    monkeypatch.setenv("TELEGRAM_OWNER_ID", str(OWNER))
    monkeypatch.setenv("TELEGRAM_BOT_ID", TOKEN.split(":")[0])
    monkeypatch.setenv("TEST_DATABASE_URL", DB)
    monkeypatch.setenv("TEST_VAULT_PATH", str(test))
    database.execute("CREATE DATABASE archive_rehearsal")
    try:
        yield Scenario(test)
    finally:
        database.execute("DROP DATABASE archive_rehearsal")


def server(root: Path) -> Path:
    return root / "server"


def test_silent_archive_keeps_message_boundary(
    tmp_path: Path, rehearsal: Scenario
) -> None:
    app = rehearsal
    prepare(tmp_path, {"text": "Архив"})
    transfer(tmp_path)
    paired(tmp_path)
    old = message(9100, "/note До перехода")
    poll(app, DB, app.vault, old)
    connect(tmp_path)
    app.now += timedelta(days=8)
    replay = old.model_copy(update={"update_id": 801})
    fresh = message(9101, "/note После перехода").model_copy(update={"update_id": 800})
    target = server(tmp_path)
    assert poll(app, ARCHIVE, target, fresh, replay) == [None, 802]
    (saved,) = (target / "Inbox").rglob("*.md")
    assert "После перехода" in saved.read_text()
    assert poll(app, ARCHIVE, target) == [802]


def score(
    root: Path, args: list[str], *, approved: bool = True, success: bool = True
) -> dict[str, Any]:
    sample = root / "remote/queries.json"
    manifest = json.loads((root / "remote/search-manifest.json").read_bytes())
    first = next(e["id"] for e in manifest["files"] if e["target"].endswith("/12-1.md"))
    sample.write_text(
        json.dumps(
            [
                {
                    "query": "12-1",
                    "private": False,
                    "id": first if success else str(uuid4()),
                },
                {"query": "абракадабра", "private": False},
            ]
        )
    )
    sample.chmod(0o600)
    key = sha256(sample.read_bytes()).hexdigest()
    extra = ["--approve-reduced", key] if approved else []
    assert archive_search.main(["quality", *args, "--sample-sha256", key, *extra]) == 0
    result: dict[str, Any] = json.loads((root / "remote/quality.json").read_bytes())
    return result


def transfer(root: Path, *, qualify: bool = True) -> list[str]:
    report = root / "report"
    assert archive_search.main(["manifest", "--report", str(report)]) == 0
    copy2(report / "search-manifest.json", root / "remote")
    copytree(root / "target", server(root))
    for path in (root / "target", server(root)):
        (path / ".stfolder").mkdir()
        (path / ".stignore").write_text(".obsidian\n.stversions\n")
        (path / ".stfolder" / "syncthing-archive.txt").write_text("paired")
    args = ["--report", str(root / "remote"), "--target", str(server(root))]
    assert archive_search.main(["index", *args]) == 0
    if qualify:
        assert score(root, args)["reduced_passed"]
    return args


def step(root: Path, action: str, *args: str, blocked: bool = False) -> dict[str, Any]:
    from second_brain.archive_switch import main

    local = action in {"proof", "confirm"}
    folder = root / ("report" if local else "remote")
    target = root / "target" if local else server(root)
    status = main([action, "--report", str(folder), "--target", str(target), *args])
    assert status == (2 if blocked else 0)
    saved = folder / "switch.json"
    return json.loads(saved.read_bytes()) if saved.exists() else {}


def paired(root: Path) -> None:
    step(root, "probe")
    (probe,) = server(root).glob("Проверка-*.md")
    step(root, "proof", blocked=True)
    copy2(probe, root / "target")
    step(root, "proof")
    assert not (root / "target" / probe.name).exists()
    probe.unlink()


def test_check_refuses_unpaired_changes_and_unresolved_tasks(
    tmp_path: Path, rehearsal: Scenario
) -> None:
    app = rehearsal
    vault = tmp_path / "vault"
    marker = vault / ".private"
    marker.touch()
    note = vault / "a.md"
    note.write_text("Секретное поле")
    prepare(tmp_path, {"text": "/task активировать"})
    transfer(tmp_path)
    with pytest.raises(ValueError):
        poll(app, ARCHIVE, server(tmp_path))
    with pytest.raises(ValueError):
        poll(app, DB, server(tmp_path))
    paired(tmp_path)
    step(tmp_path, "check", blocked=True)
    poll(app, DB, app.vault, message(15, "/note Действующий стенд"))
    remote = server(tmp_path) / ".private"
    remote.unlink()
    step(tmp_path, "check", blocked=True)
    remote.touch()
    review = step(tmp_path, "check")
    assert review["indexed"] == 2 and review["stand"]["notes"] == 1
    note.write_text("Поздняя правка")
    step(tmp_path, "confirm", "--approve", review["approval"], blocked=True)
    note.write_text("Секретное поле")
    step(tmp_path, "confirm", "--approve", review["approval"])
    poll(app, DB, app.vault, message(16, "/task Завтра в 15:00 проверить отчёт"))
    step(tmp_path, "switch", "--approve", review["approval"], blocked=True)
    blocked = step(tmp_path, "check", blocked=True)
    assert blocked["stand"]["tasks"] == 1
    assert poll(app, DB, app.vault) == [17]
    poll(app, DB, app.vault, message(17, "/task Вчера в 15:00 проверить кассу"))
    assert step(tmp_path, "check", blocked=True)["stand"]["pending"] > 0


def connect(root: Path) -> str:
    approved = str(step(root, "check")["approval"])
    step(root, "switch", "--approve", approved, blocked=True)
    step(root, "confirm", "--approve", approved)
    step(root, "switch", "--approve", approved)
    return approved


def test_cutover_keeps_limits_journal_and_rejects_replayed_messages_and_old_buttons(
    tmp_path: Path, rehearsal: Scenario
) -> None:
    from aiogram.types import InlineKeyboardMarkup

    from tests.integration.test_task_chat import ChatWire
    from tests.integration.test_task_search import record

    class Meter(ChatWire):
        failure = False

        def __call__(
            self,
            url: str,
            headers: dict[str, str],
            body: dict[str, Any],
            timeout: float,
        ) -> tuple[int, dict[str, Any]]:
            if self.failure:
                raise TimeoutError
            return super().__call__(url, headers, body, timeout)

    app = rehearsal
    wire = Meter()
    app.provider = wire.provider()
    source = record(app.vault / "Хранилище.md", "Для мастерской я выбрал PostgreSQL.")
    copy2(source, tmp_path / "vault")
    app.restart()
    app.click(app.message("Забудь всё про мастерскую", 2), "Исключить выбранные")
    app.message("/budget 4", 3)
    app.message("/ai чат вкл", 4)
    app.message("/ask Что посоветуешь про базилик?", 5)
    wire.failure = True
    app.message("/ask Что посоветуешь про малину?", 6)
    budget = app.message("/budget", 7).text
    assert "Потрачено $0,10" in budget and "Резерв $0,10" in budget
    panel = app.message("/ai", 8)
    assert isinstance(panel.reply_markup, InlineKeyboardMarkup)
    (button,) = [
        b
        for row in panel.reply_markup.inline_keyboard
        for b in row
        if b.text == "Отключить AI"
    ]
    stale = Update.model_validate(
        {
            "update_id": 22,
            "callback_query": {
                "id": "a",
                "from": {"id": OWNER, "is_bot": False, "first_name": "Demo"},
                "data": button.callback_data,
                "message": incoming(
                    message_id=app.ids[id(panel)],
                    text=panel.text,
                    reply_markup=panel.reply_markup,
                ).message,
                "chat_instance": "test",
            },
        }
    )
    prepare(tmp_path, {"text": "Датчик"})
    args = transfer(tmp_path)
    from second_brain.archive_analysis import main

    assert main(["register", *args]) == 0
    assert main(["local", *args]) == 0
    paired(tmp_path)
    replay = message(20, "/note Файл стенда")
    poll(app, DB, app.vault, replay, message(21, "/private_on"))
    approved = connect(tmp_path)
    with pytest.raises(ValueError):
        poll(app, DB, app.vault)
    target = server(tmp_path)
    assert poll(app, ARCHIVE, target, replay, stale, message(23, "/budget")) == [22, 24]
    after = app.messages[-1].text
    assert all(t in after for t in ("$4,00", "Потрачено $0,10", "Резерв $0,10"))
    poll(app, ARCHIVE, target, replay.model_copy(update={"update_id": 24}))
    assert not list((target / "Inbox").rglob("*.md"))
    poll(app, ARCHIVE, target, message(25, "/ai"))
    assert "Отключить AI" in visible(app.messages[-1])
    poll(app, ARCHIVE, target, message(26, "/note Новый ввод"))
    (saved,) = (target / "Inbox").rglob("*.md")
    assert "private: true" in saved.read_text() and "Новый ввод" in saved.read_text()
    poll(app, ARCHIVE, target, message(27, "/private_off"), message(28, "/ai чат выкл"))
    poll(app, ARCHIVE, target, message(29, "/ask PostgreSQL"))
    assert "PostgreSQL" not in app.messages[-1].text
    step(tmp_path, "rollback", "--approve", approved, blocked=True)
    assert saved.exists()
    with pytest.raises(ValueError):
        poll(app, DB, app.vault)


def test_clean_rollback_restores_previous_receiver_only_after_desktop_check(
    tmp_path: Path, rehearsal: Scenario
) -> None:
    app = rehearsal
    prepare(tmp_path, {"text": "Архив"})
    transfer(tmp_path)
    paired(tmp_path)
    poll(app, DB, app.vault, message(8, "/note До перехода"))
    token = connect(tmp_path)
    assert poll(app, ARCHIVE, server(tmp_path)) == [9]
    step(tmp_path, "proof", blocked=True)
    step(tmp_path, "rollback", "--approve", token, blocked=True)
    step(tmp_path, "confirm", "--approve", token)
    step(tmp_path, "rollback", "--approve", token)
    with pytest.raises(ValueError):
        poll(app, ARCHIVE, server(tmp_path))
    assert poll(app, DB, app.vault, message(9, "/note После возврата")) == [9, 10]
    assert len(list(app.vault.rglob("*.md"))) == 2


def test_offline_edit_or_unconfirmed_send_prevents_rollback(
    tmp_path: Path, rehearsal: Scenario
) -> None:
    from aiogram.exceptions import TelegramNetworkError
    from aiogram.methods import SendMessage

    app = rehearsal
    prepare(tmp_path, {"text": "Архив"})
    transfer(tmp_path)
    paired(tmp_path)
    poll(app, DB, app.vault, message(20, "/note До перехода"))
    token = connect(tmp_path)
    step(tmp_path, "confirm", "--approve", token)
    target = server(tmp_path)
    (note,) = target.rglob("*.md")
    original = note.read_bytes()
    note.write_text("Новая правка")
    result = step(tmp_path, "rollback", "--approve", token, blocked=True)
    assert "files" in result["differences"] and note.read_text() == "Новая правка"
    note.write_bytes(original)

    async def lost(bot: Bot, method: object, **kwargs: object) -> object:
        assert isinstance(method, SendMessage)
        raise TelegramNetworkError(method, "lost")

    with patch.object(app, "exchange", side_effect=lost) as send:
        poll(app, ARCHIVE, target, message(21, "/budget"))
        assert send.call_count == 1
    step(tmp_path, "confirm", "--approve", token)
    result = step(tmp_path, "rollback", "--approve", token, blocked=True)
    assert "attempted" in result["differences"]
    with pytest.raises(ValueError):
        poll(app, DB, app.vault)
    assert poll(app, ARCHIVE, target, message(21, "/budget")) == [22, 22]


def test_archive_rehearsal_from_interrupted_copy_to_reconciliation(
    tmp_path: Path,
    rehearsal: Scenario,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    import os

    from second_brain import archive
    from tests.integration.test_task_graph_duplicates import duplicates, preview
    from tests.integration.test_task_graph_write import press
    from tests.integration.test_task_import_search import results

    app = rehearsal
    app.sent = app.now
    app.message("/task Сегодня в 09:00 Проверить кассу", 5)
    vault = tmp_path / "vault"
    key = uuid4()
    for i in range(40):
        header = f"---\nid: {key}\n---\n" if i >= 38 else ""
        if i == 0:
            header = "---\nprivate: true\n---\nЗакрытыйблокнот "
        (vault / f"{i}.md").write_text(header + f"Наблюдение{i}")
    original = {p: sha256(p.read_bytes()).digest() for p in vault.glob("*.md")}
    url = "https://example.invalid/sensor"
    export = tmp_path / "telegram"
    export.mkdir()
    messages = [
        {
            "type": "message",
            "id": i,
            "date": f"2025-03-{i:02}T01:02:03",
            "text": f"Эксперимент{i}",
        }
        for i in range(1, 13)
    ]
    messages[0].update(url=url, text="Теплица")
    messages[1].update(url=url, text="Схема")
    messages[2].update(photo="missing.jpg")
    messages[3].update(text="/task Сегодня в 09:00 Проверить архив")
    source = export / "result.json"
    args = [
        f"--{name}={tmp_path / name}"
        for name in ("vault", "telegram", "report", "backup", "target")
    ]
    report = tmp_path / "report"
    target = tmp_path / "target"

    def data() -> dict[str, Any]:
        value: dict[str, Any] = json.loads((report / "report.json").read_bytes())
        return value

    def plan() -> list[str]:
        source.write_text(
            json.dumps({"id": 12, "type": "saved_messages", "messages": messages})
        )
        assert archive.main(["inspect", *args]) == archive.main(["backup", *args]) == 0
        return ["prepare", *args, "--approve", data()["fingerprint"]]

    approved = plan()
    assert data()["totals"]["vault"] == {"ready": 38, "excluded": 0, "review": 2}
    assert data()["attachments"]["warnings"] == 1
    link = os.link

    def interrupt(src: str, dest: str, **kwargs: Any) -> None:
        link(src, dest, **kwargs)
        if dest.endswith(".md") and len(list(target.rglob("*.md"))) == 25:
            raise OSError("Interrupted")

    with patch("os.link", interrupt):
        assert archive.main(approved) != 0
    assert len(list(target.rglob("*.md"))) == 25
    assert poll(app, DB, app.vault, message(8, "/note Файл стенда")) == [None, 9]
    (alarm,) = app.tick("2026-10-06T09:00+03:00")
    assert "Проверить кассу" in alarm.text
    app.close_from_alarm(alarm, "Выполнено")
    app.restart()
    assert not app.tick("2026-10-06T09:01+03:00")
    assert archive.main(["resume", *args]) == 0
    messages.reverse()
    replay = plan()
    assert archive.main(replay) == 0
    assert data()["saved"]["written"] == 0 and data()["saved"]["unchanged"] == 12
    remote = tmp_path / "remote"
    index = transfer(tmp_path)
    assert results(remote)["words"] == 50
    paired(tmp_path)
    with monkeypatch.context() as m:
        m.setattr("tests.integration.scenario.DB", ARCHIVE)
        review = Scenario(server(tmp_path))
        assert not review.messages
        assert url in review.message("/search " + url, 31).text
        assert "Закрытыйблокнот" in review.message("/private Закрытыйблокнот", 32).text
        assert "Совпадений нет" in review.message("/search стенда", 33).text
        plan_merge = preview(review, "12-1")
        assert "Объединено" in press(review, plan_merge, "Подтвердить объединение").text
        assert (
            archive_search.main(["index", *index]) == 0
            and results(remote)["words"] == 49
        )
        assert (
            "восстановлены"
            in press(
                review, press(review, duplicates(review), "История"), "Отменить"
            ).text
        )
        assert (
            archive_search.main(["index", *index]) == 0
            and results(remote)["words"] == 50
        )
    assert archive.main(replay) == 0
    assert {p: sha256(p.read_bytes()).digest() for p in vault.glob("*.md")} == original
    approval = connect(tmp_path)
    summary = json.loads((remote / "switch.json").read_bytes())
    assert (
        summary["obsidian"],
        summary["saved"],
        summary["indexed"],
        summary["warnings"],
    ) == (38, 12, 50, 1)
    assert summary["stand"]["spent"] == "0"
    assert poll(app, ARCHIVE, server(tmp_path), message(9, "/note Публикация")) == [
        9,
        10,
    ]
    (new,) = (server(tmp_path) / "Inbox").glob("*.md")
    (target / "Inbox").mkdir()
    offline = target / new.relative_to(server(tmp_path))
    copy2(new, offline)
    offline.write_text(offline.read_text() + " Возвращённаяправка")
    copy2(offline, new)
    assert archive_search.main(["index", *index]) == 0
    poll(app, ARCHIVE, server(tmp_path), message(10, "/search Возвращённаяправка"))
    assert "Возвращённаяправка" in app.messages[-1].text
    step(tmp_path, "rollback", "--approve", approval, blocked=True)
    assert new.read_bytes() == offline.read_bytes()
    out, err = capsys.readouterr()
    for marker in (
        str(tmp_path),
        str(key),
        "Закрытыйблокнот",
        "Возвращённаяправка",
        url,
    ):
        assert marker not in out + err + caplog.text + json.dumps(
            summary, ensure_ascii=False
        )


def test_separate_protected_folders_and_command_after_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    database: psycopg.Connection[tuple[object, ...]],
) -> None:
    from tests.integration.test_task_search import record

    for name in ("CHAT_RESTRICTIONS_DIR", "GRAPH_ARCHIVE_DIR"):
        monkeypatch.setenv(name, str(tmp_path / ("old-" + name)))
    (tmp_path / "test").mkdir()
    app = Scenario(tmp_path / "test")
    poll(app, DB, app.vault, message(6, "/note До перехода"))
    monkeypatch.setenv("ARCHIVE_DATABASE_URL", ARCHIVE)
    monkeypatch.setenv("TELEGRAM_OWNER_ID", str(OWNER))
    monkeypatch.setenv("TELEGRAM_BOT_ID", TOKEN.split(":")[0])
    monkeypatch.setenv("TEST_DATABASE_URL", DB)
    monkeypatch.setenv("TEST_VAULT_PATH", str(app.vault))
    database.execute("CREATE DATABASE archive_rehearsal")
    try:
        for name in ("CHAT_RESTRICTIONS_DIR", "GRAPH_ARCHIVE_DIR"):
            monkeypatch.setenv("TEST_" + name, str(tmp_path / ("old-" + name)))
            monkeypatch.setenv(name, str(tmp_path / ("new-" + name)))
        (tmp_path / "remote").mkdir(mode=0o700)
        record(
            tmp_path / "vault" / "task.md",
            "Старое",
            'type: task\nstatus: active\ndue: "2026-10-06T09:00"\ntimezone: Europe/Moscow\n',
        )
        (tmp_path / "vault" / ".private").touch()
        prepare(tmp_path, {"text": "Датчик"})
        transfer(tmp_path)
        paired(tmp_path)
        connect(tmp_path)
        new = server(tmp_path)
        (new / ".private").unlink()
        with pytest.raises((ValueError, OSError)):
            poll(app, ARCHIVE, new)
        (new / ".private").touch()
        poll(app, ARCHIVE, new, message(7, "/task Сегодня в 09:00 Проверить кассу"))
        app.now = app.now.replace(hour=9, minute=0)
        with monkeypatch.context() as m:
            m.setattr("tests.integration.scenario.DB", ARCHIVE)
            before = len(app.messages)
            app.vault = new
            app.restart()
            app.tick("2026-10-06T09:00+03:00")
            assert any("Проверить кассу" in msg.text for msg in app.messages[before:])
            assert all("Старое" not in msg.text for msg in app.messages[before:])
        journal = tmp_path / "new-CHAT_RESTRICTIONS_DIR" / "journal.json"
        journal.rename(journal.with_name("lost"))
        with pytest.raises((ValueError, OSError)):
            poll(app, ARCHIVE, new)
    finally:
        database.execute("DROP DATABASE archive_rehearsal")


def test_incomplete_registration_blocks_archive_restart_and_reregistration(
    tmp_path: Path, rehearsal: Scenario
) -> None:
    from second_brain.archive_analysis import main
    from tests.integration.test_task_search import record

    record(
        tmp_path / "vault/old.md",
        "Старое дело",
        'type: task\nstatus: active\ndue: "2026-10-06T09:00"\ntimezone: Europe/Moscow\n',
    )
    prepare(tmp_path, {"text": "Рабочая запись"})
    args = transfer(tmp_path)
    paired(tmp_path)
    poll(rehearsal, DB, rehearsal.vault, message(8, "/note До перехода"))
    connect(tmp_path)
    # Simulate partial restores. Assert only the owner's commands and receiver behavior.
    with psycopg.connect(ARCHIVE, autocommit=True) as db:
        for table in ("archive_tasks", "archive_documents"):
            db.execute(f"CREATE TEMP TABLE saved AS TABLE {table}")
            db.execute(f"DELETE FROM {table}")
            with pytest.raises(ValueError):
                poll(rehearsal, ARCHIVE, server(tmp_path), message(9, "/note Лишняя"))
            assert main(["register", *args]) == 2
            assert not (server(tmp_path) / "Inbox").exists()
            db.execute(f"INSERT INTO {table} SELECT * FROM saved")
            db.execute("DROP TABLE saved")
    assert poll(rehearsal, ARCHIVE, server(tmp_path)) == [9]


def test_newer_matching_chat_restrictions_replay_before_polling(
    tmp_path: Path,
    rehearsal: Scenario,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(tmp_path, {"text": "План для мастерской"})
    transfer(tmp_path)
    paired(tmp_path)
    poll(rehearsal, DB, rehearsal.vault, message(8, "/note До перехода"))
    connect(tmp_path)
    target = server(tmp_path)
    with psycopg.connect(ARCHIVE, autocommit=True) as db:
        db.execute("CREATE TEMP TABLE saved AS TABLE chat_journal")
        with monkeypatch.context() as m:
            m.setattr("tests.integration.scenario.DB", ARCHIVE)
            app = Scenario(target)
            app.click(
                app.message("Забудь всё про мастерскую", 9), "Исключить выбранные"
            )
            assert "План" not in app.message("/ask мастерской", 10).text
        # Restore just the old restrictions snapshot, retaining the current file.
        db.execute(
            "DELETE FROM chat_limits; DELETE FROM chat_journal; INSERT INTO chat_journal TABLE saved"
        )
    poll(rehearsal, ARCHIVE, target, message(11, "/ask мастерской"))
    assert "План" not in rehearsal.messages[-1].text
    poll(rehearsal, ARCHIVE, target, message(12, "/search мастерской"))
    assert "План" in rehearsal.messages[-1].text


def test_probe_can_be_repeated_after_an_interrupted_desktop_proof(
    tmp_path: Path,
    rehearsal: Scenario,
) -> None:
    prepare(tmp_path, {"text": "Датчик"})
    transfer(tmp_path)
    step(tmp_path, "probe")
    (probe,) = server(tmp_path).glob("Проверка-*.md")
    copy2(probe, tmp_path / "target")
    extra = tmp_path / "target/Правка.md"
    extra.write_text("Сохранить")
    step(tmp_path, "proof", blocked=True)
    assert extra.read_text() == "Сохранить"
    extra.rename(tmp_path / "Правка.md")
    if not (tmp_path / "target" / probe.name).exists():
        probe.unlink()
    paired(tmp_path)


def test_cutover_waits_for_local_classification_before_paid_dispatch(
    tmp_path: Path,
    rehearsal: Scenario,
) -> None:
    from second_brain import knowledge
    from second_brain.ai import AI
    from second_brain.task_versions import TaskSession
    from tests.integration.test_task_knowledge import enable
    from tests.integration.test_task_knowledge_ai import SAMPLE, Classifier
    from tests.integration.test_task_personal_rules import mark
    from tests.integration.test_task_search import record
    from tests.integration.test_task_search_semantic import Topics

    app = rehearsal
    wire = Classifier()
    app.provider = wire.provider()
    prepare(tmp_path, {"text": "Датчик"})
    transfer(tmp_path)
    paired(tmp_path)
    poll(app, DB, app.vault, message(8, "/budget"))
    enable(app)
    with patch("second_brain.embeddings.configured", return_value=Topics()):
        sources = [
            record(app.vault / f"source{i}.md", f"прогноз снега {i}") for i in range(3)
        ]
        app.restart()
        for source in sources:
            mark(source)
        app.restart()
        app.message("/ai разметка вкл", 10)
        record(app.vault / "новая.md", SAMPLE)
        session = TaskSession(DB, app.vault, app.bot.id, OWNER)
        knowledge.process(session, AI(session, app.provider, lambda: app.now))
    result = step(tmp_path, "check", blocked=True)
    assert result["stand"]["operations"] == 1 and not wire.requests


def test_digest_already_delivered_before_cutover_is_not_sent_a_second_time(
    tmp_path: Path,
    rehearsal: Scenario,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = rehearsal
    prepare(tmp_path, {"text": "Датчик"})
    transfer(tmp_path)
    paired(tmp_path)
    poll(app, DB, app.vault, message(8, "/budget"))
    assert len(app.tick("2026-10-06T10:00:03+03:00")) == 1
    connect(tmp_path)
    with monkeypatch.context() as m:
        m.setattr("tests.integration.scenario.DB", ARCHIVE)
        app.vault = server(tmp_path)
        app.restart()
        assert not app.tick("2026-10-06T10:00:45+03:00")
        assert len(app.tick("2026-10-07T10:00+03:00")) == 1


def test_cutover_requires_current_quality_decision_and_working_model(
    tmp_path: Path,
    rehearsal: Scenario,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(tmp_path, {"text": "Датчик"})
    args = transfer(tmp_path, qualify=False)
    paired(tmp_path)
    poll(rehearsal, DB, rehearsal.vault, message(8, "/budget"))
    assert not step(tmp_path, "check", blocked=True)["approval"]
    assert not score(tmp_path, args, approved=False)["reduced_passed"]
    assert not step(tmp_path, "check", blocked=True)["approval"]
    assert score(tmp_path, args)["reduced_passed"]
    approval = step(tmp_path, "check")["approval"]
    step(tmp_path, "confirm", "--approve", approval)
    assert not score(tmp_path, args, success=False)["reduced_passed"]
    step(tmp_path, "switch", "--approve", approval, blocked=True)
    assert not step(tmp_path, "check", blocked=True)["approval"]
    assert score(tmp_path, args)["reduced_passed"]
    with monkeypatch.context() as m:
        m.delenv("SEARCH_MODEL", raising=False)
        assert not step(tmp_path, "check", blocked=True)["approval"]


def test_interrupted_switch_resumes_only_after_rechecking_both_sides(
    tmp_path: Path,
    rehearsal: Scenario,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = rehearsal
    prepare(tmp_path, {"text": "Датчик"})
    transfer(tmp_path)
    paired(tmp_path)
    poll(app, DB, app.vault, message(8, "/note До перехода"))
    token = step(tmp_path, "check")["approval"]
    step(tmp_path, "confirm", "--approve", token)
    commit = psycopg.Connection.commit

    def interrupt(db: psycopg.Connection[tuple[object, ...]]) -> None:
        commit(db)
        if db.info.dbname == "recovery":
            raise psycopg.OperationalError("Old database disconnected after commit")

    with monkeypatch.context() as m:
        m.setattr(psycopg.Connection, "commit", interrupt)
        step(tmp_path, "switch", "--approve", token, blocked=True)
    with pytest.raises(ValueError):
        poll(app, DB, app.vault)
    with pytest.raises(ValueError):
        poll(app, ARCHIVE, server(tmp_path))
    extra = server(tmp_path) / "Правка.md"
    extra.write_text("Изменения")
    step(tmp_path, "switch", "--approve", token, blocked=True)
    extra.rename(tmp_path / "Правка.md")
    step(tmp_path, "switch", "--approve", token)
    assert poll(app, ARCHIVE, server(tmp_path)) == [9]
    with pytest.raises(ValueError):
        poll(app, DB, app.vault)


def test_new_switch_after_clean_return_reconciles_the_updated_stand(
    tmp_path: Path,
    rehearsal: Scenario,
) -> None:
    from tests.integration.test_task_chat import ChatWire

    app = rehearsal
    wire = ChatWire()
    app.provider = wire.provider()
    app.restart()
    app.message("/ai чат вкл", 1)
    app.message("/ask Что посоветуешь про базилик?", 2)
    assert "Потрачено $0,10" in app.message("/budget", 3).text
    prepare(tmp_path, {"text": "Датчик"})
    transfer(tmp_path)
    paired(tmp_path)
    poll(app, DB, app.vault, message(8, "/note До перехода"))
    token = connect(tmp_path)
    step(tmp_path, "confirm", "--approve", token)
    step(tmp_path, "rollback", "--approve", token)
    poll(app, DB, app.vault, message(9, "/note После возврата"))
    step(tmp_path, "switch", "--approve", token, blocked=True)
    assert connect(tmp_path) != token
    assert poll(app, ARCHIVE, server(tmp_path), message(10, "/budget")) == [10, 11]
    assert "Потрачено $0,10" in app.messages[-1].text
    with pytest.raises(ValueError):
        poll(app, DB, app.vault)


@pytest.mark.parametrize("refresh", [False, True])
def test_switch_survives_failure_before_destination_commit(
    tmp_path: Path, rehearsal: Scenario, refresh: bool
) -> None:
    app = rehearsal
    prepare(tmp_path, {"text": "Датчик"})
    transfer(tmp_path)
    paired(tmp_path)
    poll(app, DB, app.vault, message(8, "/note До перехода"))
    if refresh:
        first = connect(tmp_path)
        step(tmp_path, "confirm", "--approve", first)
        step(tmp_path, "rollback", "--approve", first)
    token = step(tmp_path, "check")["approval"]
    step(tmp_path, "confirm", "--approve", token)
    original = psycopg.Connection.commit
    interrupted = False

    def interrupt(db: psycopg.Connection[tuple[object, ...]]) -> None:
        nonlocal interrupted
        if db.info.dbname == "archive_rehearsal" and db.execute(
            "SELECT phase FROM archive_handoff"
        ).fetchone() in (("prepared",), ("publishing",)):
            interrupted = True
            raise psycopg.OperationalError("Target commit lost")
        original(db)

    with patch.object(psycopg.Connection, "commit", interrupt):
        step(tmp_path, "switch", "--approve", token, blocked=True)
    assert interrupted
    with psycopg.connect(DB) as old:
        assert old.execute("SELECT enabled FROM polling").fetchone() == (True,)
    with pytest.raises(ValueError):
        poll(app, ARCHIVE, server(tmp_path))
    step(tmp_path, "switch", "--approve", token)
    assert poll(app, ARCHIVE, server(tmp_path)) == [9]
    with pytest.raises(ValueError):
        poll(app, DB, app.vault)


@pytest.mark.parametrize("archive", [False, True])
def test_recover_new_database_and_disk(
    tmp_path: Path,
    rehearsal: Scenario,
    archive: bool,
    database: psycopg.Connection[tuple[object, ...]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from second_brain import receiver
    from second_brain.archive_registry import guard
    from second_brain.task_versions import TaskSession

    app = rehearsal
    poll(app, DB, app.vault, message(14, "/note На стенде"))
    source, dsn = app.vault, DB
    if archive:
        prepare(tmp_path, {"text": "Датчик"})
        transfer(tmp_path)
        paired(tmp_path)
        connect(tmp_path)
        source, dsn = server(tmp_path), ARCHIVE
    poll(app, dsn, source, message(15, "/note Контрольная запись"))
    original = TaskSession(dsn, source, app.bot.id, OWNER)
    revision = uuid4()
    with psycopg.connect(dsn) as db:
        db.execute(
            """INSERT INTO graph_preferences(bot_id,owner_id,vault,revision,enabled)
            VALUES (%s,%s,%s,%s,false) ON CONFLICT(bot_id,owner_id,vault)
            DO UPDATE SET revision=excluded.revision""",
            (*original[2:], str(source), revision),
        )
    second = tmp_path / "restored"
    second.mkdir()
    target = second / source.name
    copytree(source, target)
    journal, merges = receiver.storage(original)[2:]
    copytree(Path(journal).parent, second / Path(journal).parent.name)
    if Path(merges).exists():
        copytree(merges, second / Path(merges).name)
    if archive:
        copytree(guard(source), guard(target))
    restored = DATABASE + " dbname=new_vps"
    database.execute(
        "CREATE DATABASE new_vps TEMPLATE "
        + ("archive_rehearsal" if archive else "recovery")
    )
    try:
        with pytest.raises(ValueError):
            poll(app, restored, target)
        from second_brain import recovery

        monkeypatch.setenv("TEST_DATABASE_URL", dsn)
        monkeypatch.setenv("TEST_VAULT_PATH", str(source))
        capsys.readouterr()
        assert recovery.main(["seal"]) == 0
        seal = capsys.readouterr().out.split()[-1]
        monkeypatch.setenv("TEST_DATABASE_URL", restored)
        monkeypatch.setenv("TEST_VAULT_PATH", str(target))
        check = ["check", "--seal", seal]
        assert recovery.main(check) == 0
        token = capsys.readouterr().out.split()[-1]
        restore = ["restore", "--seal", seal, "--approve", token]
        assert recovery.main(restore) == 2
        restore.append("--source-offline")
        assert recovery.main([*restore[:-2], "wrong", "--source-offline"]) == 2
        with pytest.raises(ValueError):
            poll(app, restored, target)
        extra = target / "extra.bin"
        extra.write_bytes(b"synthetic")
        assert recovery.main(restore) == 2
        extra.unlink()
        with psycopg.connect(restored, autocommit=True) as db:
            receiver.lock(db, app.bot.id)
            assert recovery.main(restore) == 2
        assert recovery.main(restore) == 0
        assert poll(app, restored, target) == [16]
        assert poll(
            app, restored, target, message(16, "/note После восстановления")
        ) == [16, 17]
        with psycopg.connect(restored) as db:
            assert db.execute(
                "SELECT next_update,last_message FROM polling"
            ).fetchone() == (17, 16)
            assert db.execute(
                "SELECT vault FROM graph_preferences WHERE revision=%s", (revision,)
            ).fetchone() == (str(target),)
        assert recovery.main(restore) == 2
    finally:
        database.execute("DROP DATABASE new_vps")


@pytest.mark.parametrize("after_write", [False, True])
@pytest.mark.parametrize("refresh", [False, True])
def test_interrupted_journal_publication_is_idempotent(
    tmp_path: Path, rehearsal: Scenario, after_write: bool, refresh: bool
) -> None:
    from second_brain import archive_ledger

    app = rehearsal
    prepare(tmp_path, {"text": "Датчик"})
    transfer(tmp_path)
    paired(tmp_path)
    poll(app, DB, app.vault, message(8, "/note До перехода"))
    if refresh:
        first = connect(tmp_path)
        step(tmp_path, "confirm", "--approve", first)
        step(tmp_path, "rollback", "--approve", first)
    token = step(tmp_path, "check")["approval"]
    step(tmp_path, "confirm", "--approve", token)
    original = archive_ledger.publish

    def fail(*args: Any) -> None:
        if after_write:
            original(*args)
        raise OSError("Interrupted publication")

    with patch.object(archive_ledger, "publish", fail):
        step(tmp_path, "switch", "--approve", token, blocked=True)
    with psycopg.connect(ARCHIVE) as db:
        assert db.execute("SELECT phase FROM archive_handoff").fetchone() == (
            "publishing",
        )
        row = db.execute("SELECT journal FROM polling").fetchone()
        assert row
        journal = Path(str(row[0]))
        expected = db.execute("SELECT id, revision FROM chat_journal").fetchone()
    with pytest.raises(ValueError):
        poll(app, ARCHIVE, server(tmp_path))
    assert poll(app, DB, app.vault) == [9]
    assert journal.exists() == (after_write or refresh)
    journal.parent.mkdir(exist_ok=True, mode=0o700)
    prior = journal.read_bytes() if journal.exists() else None
    journal.write_bytes(b'{"id":"other"}')
    step(tmp_path, "switch", "--approve", token, blocked=True)
    assert journal.read_bytes() == b'{"id":"other"}'
    if prior:
        journal.write_bytes(prior)
    else:
        journal.unlink()
    step(tmp_path, "switch", "--approve", token)
    with psycopg.connect(ARCHIVE) as db:
        assert db.execute("SELECT id,revision FROM chat_journal").fetchone() == expected
    assert poll(app, ARCHIVE, server(tmp_path)) == [9]
    with pytest.raises(ValueError):
        poll(app, DB, app.vault)


@pytest.mark.parametrize("phase", ["review", "returned", "retired"])
def test_restore_never_activates_offline_pair(
    tmp_path: Path,
    rehearsal: Scenario,
    phase: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from second_brain import recovery

    app = rehearsal
    prepare(tmp_path, {"text": "Датчик"})
    transfer(tmp_path)
    paired(tmp_path)
    poll(app, DB, app.vault, message(8, "/note До перехода"))
    if phase != "review":
        token = connect(tmp_path)
        if phase == "returned":
            step(tmp_path, "confirm", "--approve", token)
            step(tmp_path, "rollback", "--approve", token)
    target, dsn = (app.vault, DB) if phase == "retired" else (server(tmp_path), ARCHIVE)
    monkeypatch.setenv("TEST_DATABASE_URL", dsn)
    monkeypatch.setenv("TEST_VAULT_PATH", str(target))
    assert recovery.main(["seal"]) == 0
    seal = capsys.readouterr().out.split()[-1]
    old = target.rename(target.with_name("old-vault"))
    copytree(old, target)
    assert recovery.main(["check", "--seal", seal]) == 0
    approval = capsys.readouterr().out.split()[-1]
    assert (
        recovery.main(
            ["restore", "--seal", seal, "--approve", approval, "--source-offline"]
        )
        == 0
    )
    with pytest.raises(ValueError):
        poll(app, dsn, target)
    if phase != "retired":
        monkeypatch.setenv("TEST_DATABASE_URL", DB)
        monkeypatch.setenv("TEST_VAULT_PATH", str(app.vault))
        connect(tmp_path)
        assert poll(app, ARCHIVE, target) == [9]
    else:
        step(tmp_path, "confirm", "--approve", token)
        step(tmp_path, "rollback", "--approve", token)
        assert poll(app, DB, target) == [9]


def test_restore_replays_newer_journal_only_with_fresh_consent(
    tmp_path: Path,
    rehearsal: Scenario,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from second_brain import receiver, recovery
    from second_brain.task_versions import TaskSession

    app = rehearsal
    poll(app, DB, app.vault, message(8, "/note До восстановления"))
    session = TaskSession(DB, app.vault, app.bot.id, OWNER)
    journal = Path(receiver.storage(session)[2])
    assert recovery.main(["seal"]) == 0
    seal = capsys.readouterr().out.split()[-1]
    old = app.vault.rename(tmp_path / "old")
    copytree(old, app.vault)
    check = ["check", "--seal", seal]
    assert recovery.main(check) == 0
    approval = capsys.readouterr().out.split()[-1]
    restore = ["restore", "--source-offline", "--seal", seal, "--approve"]
    saved = json.loads(journal.read_bytes())
    journal.write_text(json.dumps(saved | {"id": str(uuid4())}))
    assert recovery.main(check) == 2
    journal.write_text(json.dumps(saved | {"revision": saved["revision"] - 1}))
    assert recovery.main(check) == 2
    blocked, erased = uuid4(), uuid4()
    journal.write_text(
        json.dumps(
            saved
            | {
                "revision": saved["revision"] + 1,
                "blocked": [str(blocked)],
                "erased": [str(erased)],
            }
        )
    )
    assert recovery.main([*restore, approval]) == 2
    assert recovery.main(check) == 0
    updated = capsys.readouterr().out.split()[-1]
    assert approval != updated
    with psycopg.connect(DB, autocommit=True) as db:
        assert not db.execute("SELECT source FROM chat_limits").fetchall()
        db.execute("UPDATE polling SET next_update=12")
        assert recovery.main([*restore, updated]) == 2
        db.execute("UPDATE polling SET next_update=9")
        assert recovery.main([*restore, updated]) == 0
        assert db.execute("SELECT source FROM chat_limits").fetchall() == [(blocked,)]
        assert db.execute("SELECT erased FROM chat_journal").fetchone() == ([erased],)
    assert poll(app, DB, app.vault) == [9]


@pytest.mark.parametrize("old_enabled", [False, True])
def test_interrupted_return_rechecks_both_receivers(
    tmp_path: Path, rehearsal: Scenario, old_enabled: bool
) -> None:
    app = rehearsal
    prepare(tmp_path, {"text": "Датчик"})
    transfer(tmp_path)
    paired(tmp_path)
    poll(app, DB, app.vault, message(8, "/note До перехода"))
    token = connect(tmp_path)
    step(tmp_path, "confirm", "--approve", token)
    commit = psycopg.Connection.commit
    interrupted = False

    def stop(db: psycopg.Connection[tuple[object, ...]]) -> None:
        nonlocal interrupted
        commit(db)
        if db.info.dbname == ("recovery" if old_enabled else "archive_rehearsal") and (
            old_enabled
            or db.execute("SELECT phase FROM archive_handoff").fetchone()
            == ("returning",)
        ):
            interrupted = True
            raise psycopg.OperationalError("Return interrupted after commit")

    with patch.object(psycopg.Connection, "commit", stop):
        step(tmp_path, "rollback", "--approve", token, blocked=True)
    assert interrupted
    with pytest.raises(ValueError):
        poll(app, ARCHIVE, server(tmp_path))
    with psycopg.connect(DB) as db:
        assert db.execute("SELECT enabled FROM polling").fetchone() == (old_enabled,)
    step(tmp_path, "rollback", "--approve", token)
    assert poll(app, DB, app.vault) == [9]
    with pytest.raises(ValueError):
        poll(app, ARCHIVE, server(tmp_path))
