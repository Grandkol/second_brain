import asyncio
from pathlib import Path
from shutil import copytree
from unittest.mock import patch
from uuid import UUID

import psycopg
import pytest
from aiogram import Bot
from aiogram.methods import GetMe, GetUpdates
from aiogram.types import User

from second_brain.bot import run_bot
from second_brain.search_index import refresh
from second_brain.task_versions import TaskSession
from tests.integration.scenario import DB, Scenario
from tests.integration.test_task_search import record, search
from tests.test_capture import OWNER, incoming

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def test_running_bot_finds_new_note_and_offline_edit(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    desktop = tmp_path / "desktop"
    app = Scenario(vault)
    phase = 0
    original_id: UUID | None = None

    async def telegram(bot: Bot, method: object, **kwargs: object) -> object:
        nonlocal phase, original_id
        if isinstance(method, GetMe):
            return User(id=bot.id, is_bot=True, first_name="Demo")
        if not isinstance(method, GetUpdates):
            return await app.exchange(bot, method, **kwargs)
        number = method.offset or 1
        if not method.offset:
            text = "/note Янтарная полоса"
        else:
            if phase == 0 and "Янтарная полоса" in app.messages[-1].text and number > 2:
                (original,) = vault.rglob("*.md")
                original_id = UUID(str(app.read()["id"]))
                copytree(vault, desktop)
                offline = desktop / original.relative_to(vault)
                edited = offline.with_name("Полевые образцы.md")
                offline.rename(edited)
                edited.write_text(edited.read_text().replace("Янтарная", "Серебряная"))
                assert "Янтарная" in original.read_text()
                original.unlink()
                copytree(desktop / "Inbox", vault / "Архив", dirs_exist_ok=True)
                phase = 1
            if phase == 1 and "Серебряная полоса" in app.messages[-1].text:
                phase = 2
                raise asyncio.CancelledError
            await asyncio.sleep(0.1)
            text = "/search полоса"
        return [
            incoming(text=text, message_id=number, date=app.now).model_copy(
                update={"update_id": number}
            )
        ]

    with (
        patch.object(app.bot.session, "make_request", side_effect=telegram),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(
            asyncio.wait_for(
                run_bot(app.bot, OWNER, vault, DB, clock=lambda: app.now), 6
            )
        )
    assert phase == 2
    (hit,) = search(app, "/search полоса")
    app.click(hit, "Открыть")
    assert "Серебряная полоса" in app.messages[-1].text
    assert "Архив/Полевые образцы.md" in app.messages[-1].text
    assert "Янтарная" not in app.message("/search янтарная", 300).text
    (current,) = vault.rglob("*.md")
    (offline,) = desktop.rglob("*.md")
    assert current.read_bytes() == offline.read_bytes()
    assert UUID(str(app.read()["id"])) == original_id


def test_moved_file_hides_old_title_before_refresh(tmp_path: Path) -> None:
    note = record(tmp_path / "Лунник.md", "Синий образец")
    app = Scenario(tmp_path)
    (old,) = search(app, "/search лунник")
    moved = note.rename(tmp_path / "Очиток.md")
    assert "Синий" not in app.message("/search синий", 10).text
    output = "\n".join(h.text for h in search(app, "/search лунник"))
    assert "Лунник" not in output and "неполн" in output
    app.click(old, "Открыть")
    assert "Синий" not in app.messages[-1].text
    app.restart()
    (new,) = search(app, "/search очиток")
    assert "Очиток" in new.text
    (moved.parent / ".private").touch()
    app.click(new, "Открыть")
    assert "Синий" not in app.messages[-1].text
    assert "Синий" in app.message("/private синий", 11).text


def test_interrupted_scan_matches_fresh_rebuild(
    tmp_path: Path, database: psycopg.Connection[tuple[object, ...]]
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault)
    desktop = tmp_path / "desktop"
    for i in range(100):
        record(desktop / f"Page{i}.md", f"# Раздел {i}\n\nЭксперимент {i}")
    (desktop / "test.bin").write_bytes(b"synthetic attachment")
    copytree(desktop, vault, dirs_exist_ok=True)
    session = TaskSession(DB, vault, app.bot.id, OWNER)
    refresh(session, batch_size=10)
    partial = search(app, "/search эксперимент")
    assert any("Эксперимент" in h.text for h in partial)
    assert any("неполн" in h.text for h in partial)

    removed = desktop / "Page0.md"
    raw = removed.read_bytes()
    removed.unlink()
    (vault / removed.name).unlink()
    for note in desktop.glob("*.md"):
        note.write_text(
            note.read_text()
            .replace("Раздел", "Новая глава")
            .replace("Эксперимент", "Гербарий")
        )
    before = {p.name: p.read_bytes() for p in desktop.iterdir()}
    copytree(desktop, vault, dirs_exist_ok=True)
    app.restart()
    assert "Совпадений нет" in app.message("/search эксперимент").text
    page = [h.text for h in search(app, "/search гербарий")]
    assert len(page) == 5 and all("Новая глава" in text for text in page)
    assert {p.name: p.read_bytes() for p in vault.iterdir()} == before
    database.execute("DROP DATABASE recovery")
    database.execute("CREATE DATABASE recovery")
    app.restart()
    assert [h.text for h in search(app, "/search гербарий")] == page
    assert {p.name: p.read_bytes() for p in vault.iterdir()} == before
    restored = vault / removed.name
    restored.write_bytes(raw)
    refresh(session)
    restored.write_bytes(raw)
    refresh(session)
    (hit,) = search(app, "/search эксперимент")
    assert "Эксперимент 0" in hit.text
    restored.unlink()
    app.click(hit, "Открыть")
    assert "Эксперимент" not in app.messages[-1].text
    refresh(session)
    assert "Совпадений нет" in app.message("/search эксперимент", 302).text


def test_conflicts_and_corruption_recover_without_restarting(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    vault = tmp_path / "server"
    note = record(vault / "Specimen.md", "Семена купены")
    sample = record(vault / "Seed.md", "Семена калины")
    record(vault / "Healthy.md", "Семена липы")
    copytree(vault, tmp_path / "desktop")
    app = Scenario(vault)
    session = TaskSession(DB, vault, app.bot.id, OWNER)
    archive = vault / ".stversions"
    archive.mkdir()
    (archive / note.name).write_bytes(note.read_bytes())
    conflict = vault / "Specimen.sync-conflict-20261222-000000-TEST.md"
    conflict.write_bytes(b"---\nid: [DAMAGEDMARKER\n---\n\xff")
    before = sample.read_bytes()
    sample.write_bytes(b"---\nid: [DAMAGEDMARKER\n---\n")
    refresh(session)
    output = "\n".join(h.text for h in search(app, "/search семена"))
    assert "неполн" in output and "липы" in output
    assert "купены" not in output and "калины" not in output
    conflict.unlink()
    sample.write_bytes(before)
    nested = vault / "Test" / ".stversions"
    nested.mkdir(parents=True)
    (nested / note.name).write_bytes(note.read_bytes())
    refresh(session)
    output = "\n".join(h.text for h in search(app, "/search семена"))
    assert "неполн" in output and "калины" in output and "купены" not in output
    (nested / note.name).unlink()
    refresh(session)
    hits = search(app, "/search семена")
    assert len(hits) == 3 and all("Семена" in h.text for h in hits)
    assert note.read_bytes() == (tmp_path / "desktop" / note.name).read_bytes()
    assert "DAMAGEDMARKER" not in caplog.text and "купены" not in caplog.text


def test_invalid_metadata_does_not_block_healthy_results(tmp_path: Path) -> None:
    record(tmp_path / "Field.md", "Семена липы")
    malformed = record(
        tmp_path / "Broken.md", "Семена клёна", 'title: "Маркер\\0поля"\n'
    )
    app = Scenario(tmp_path)
    output = "\n".join(h.text for h in search(app, "/search семена"))
    assert "неполн" in output and "липы" in output and "клёна" not in output
    malformed.write_text(malformed.read_text().replace("\\0", " "))
    refresh(TaskSession(DB, tmp_path, app.bot.id, OWNER))
    (hit,) = search(app, "/search клёна")
    assert "Маркер поля" in hit.text


def test_unindexable_record_cannot_block_other_publications(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    session = TaskSession(DB, tmp_path, app.bot.id, OWNER)
    # A single title with enough distinct lexemes exceeds PostgreSQL's tsvector limit.
    text = " ".join(f"term{i}" for i in range(80000))
    bad = record(tmp_path / "Big.md", "Палитра", f"title: {text}\n")
    record(tmp_path / "Small.md", "Сапфир")
    refresh(session, batch_size=32)
    hits = search(app, "/search сапфир")
    assert "Сапфир" in hits[0].text and "неполн" in hits[-1].text
    bad.write_text(bad.read_text().replace(text, "Цвета"))
    refresh(session, batch_size=32)
    (fixed,) = search(app, "/search палитра")
    assert "Цвета" in fixed.text
