import logging
from pathlib import Path
from unittest.mock import patch

import psycopg
import pytest

from second_brain.search_index import refresh
from second_brain.search_switch import SwitchError, main, switch
from second_brain.task_versions import TaskSession
from tests.integration.scenario import DB, Scenario, visible
from tests.integration.test_task_search import record, search
from tests.test_capture import OWNER

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


class Forecast:
    threshold = heading_threshold = 0.6

    def __init__(self, name: str) -> None:
        self.key = name
        self.word = "snowfall" if name == "minilm" else "blizzard"
        self.sign = 1.0 if name == "minilm" else -1.0

    def encode(self, texts: list[str], *, query: bool) -> list[list[float]]:
        result = []
        for text in texts:
            axis = (
                0
                if self.word in text or "снег" in text
                else 1
                if "trumpet" in text or "трубы" in text
                else 2
                if "skis" in text or "лыж" in text
                else 3
                if query
                else 4
            )
            vector = [0.0] * 384
            vector[axis] = self.sign
            result.append(vector)
        return result


def test_switch_and_rollback_survive_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SEARCH_MODEL", "e5")
    record(tmp_path / "Field.md", "Вчера шёл снег.")
    with patch(
        "second_brain.embeddings.local_model",
        side_effect=lambda path, name: Forecast(name),
    ):
        app = Scenario(tmp_path)
        session = TaskSession(DB, tmp_path, app.bot.id, OWNER)
        assert "Вчера" in search(app, "/search blizzard")[0].text

        # A shell with a different default cannot bypass the running bot's choice.
        monkeypatch.setenv("SEARCH_MODEL", "minilm")
        monkeypatch.setenv("TEST_DATABASE_URL", DB)
        monkeypatch.setenv("TEST_VAULT_PATH", str(tmp_path))
        monkeypatch.setenv("TELEGRAM_OWNER_ID", str(OWNER))
        monkeypatch.setenv("TELEGRAM_BOT_ID", str(app.bot.id))
        monkeypatch.setattr("sys.argv", ["search_switch", "minilm"])
        main()
        monkeypatch.setenv("SEARCH_MODEL", "e5")
        app.restart()
        assert "Вчера" in search(app, "/search snowfall")[0].text
        assert "Совпадений нет" in search(app, "/search blizzard")[0].text
        switch(session, "rollback")
        app.restart()
        assert "Вчера" in search(app, "/search blizzard")[0].text
        assert "Совпадений нет" in search(app, "/search snowfall")[0].text


def test_edits_and_deletion_during_rebuild_survive_rollback(
    tmp_path: Path,
    database: psycopg.Connection[tuple[object, ...]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shutil import copytree

    monkeypatch.setenv("SEARCH_MODEL", "e5")
    desk, vault = tmp_path / "desktop", tmp_path / "server"
    note = record(desk / "Field.md", "## Осень\n\nПервый снег")
    removed = record(desk / "Old.md", "Вчерашний снег")
    restored = removed.read_bytes()
    (desk / "photo.jpg").write_bytes(b"synthetic")
    copytree(desk, vault)

    class Delayed(Forecast):
        def encode(self, texts: list[str], *, query: bool) -> list[list[float]]:
            vectors = super().encode(texts, query=query)
            if not query and any("Вчерашний" in t for t in texts):
                assert "2 результата" in search(app, "/search blizzard")[0].text
                assert "Совпадений нет" in search(app, "/search snowfall")[0].text
                removed.unlink()
                (vault / removed.name).unlink()
                note.write_text(note.read_text().replace("Первый", "Свежий"))
                copytree(desk, vault, dirs_exist_ok=True)
            return vectors

    models = {"e5": Forecast("e5"), "minilm": Delayed("minilm")}
    with patch(
        "second_brain.embeddings.local_model",
        side_effect=lambda path, name: models[name],
    ):
        app = Scenario(vault)
        session = TaskSession(DB, vault, app.bot.id, OWNER)
        switch(session, "minilm")
        (hit,) = search(app, "/search snowfall")
        assert "Свежий снег" in hit.text
        assert "Совпадений нет" in search(app, "/search вчерашний")[0].text
        app.click(hit, "Читать")
        assert "Свежий снег" in app.messages[-1].text
        folder = desk / "Дом"
        folder.mkdir()
        (folder / ".private").touch()
        moved = note.rename(folder / "Январь.md")
        moved.write_text(moved.read_text().replace("Свежий", "Белый"))
        (vault / note.name).unlink()
        copytree(desk, vault, dirs_exist_ok=True)
        switch(session, "rollback")
        app.click(hit, "Читать")
        assert "Свежий" not in app.messages[-1].text
        (private,) = search(app, "/private blizzard")
        assert "Белый снег" in private.text and "🔒" in private.text
        app.click(private, "Читать")
        assert "Дом/Январь.md" in app.messages[-1].text
        assert "Белый снег" in app.messages[-1].text
        assert "Совпадений нет" in search(app, "/search вчерашний")[0].text
        assert [c.text for c in search(app, "/search blizzard")] == [private.text]
        database.execute("DROP DATABASE recovery")
        database.execute("CREATE DATABASE recovery")
        app.restart()
        assert [c.text for c in search(app, "/search blizzard")] == [private.text]
        removed.write_bytes(restored)
        copytree(desk, vault, dirs_exist_ok=True)
        refresh(session)
        refresh(session)
        hits = search(app, "/search blizzard")
        assert (
            len(hits) == 1
            and hits[0].text.count("Вчерашний") == 1
            and "Белый снег" in hits[0].text
        )
        (word,) = search(app, "/search вчерашний")
        assert "Вчерашний снег" in word.text
    for path in desk.rglob("*"):
        if path.is_file():
            assert path.read_bytes() == (vault / path.relative_to(desk)).read_bytes()


def test_rejected_candidate_keeps_active_pair_and_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from decimal import Decimal

    from second_brain.ai import Model, Provider
    from tests.integration.test_task_ai import Wire

    class Broken(Forecast):
        failure = "quality"

        def encode(self, texts: list[str], *, query: bool) -> list[list[float]]:
            if self.failure == "quality":
                return [[1.0] * 384 for _ in texts]
            if self.failure == "outage" and any("private-marker" in t for t in texts):
                raise RuntimeError(f"error-marker {texts}")
            return super().encode(texts, query=query)

    monkeypatch.setenv("SEARCH_MODEL", "e5")
    record(tmp_path / "Field.md", "Снова снег private-marker", "private: true\n")
    caplog.set_level(logging.DEBUG)
    model = Broken("minilm")
    models = {"e5": Forecast("e5"), "minilm": model}
    wire = Wire()
    with patch(
        "second_brain.embeddings.local_model",
        side_effect=lambda path, name: models[name],
    ):
        app = Scenario(
            tmp_path,
            provider=Provider(
                (Model("quick", "Fast", fixed=Decimal("0.03")),), transport=wire
            ),
        )
        session = TaskSession(DB, tmp_path, app.bot.id, OWNER)
        before = app.message("/budget", 21).text
        for failure, reason in (
            ("quality", "качеств"),
            ("outage", "недоступ"),
            ("incomplete", "неполн"),
        ):
            model.failure = failure
            if failure == "incomplete":
                (tmp_path / "Broken.md").write_bytes(b"---\nid: [broken\n")
            with pytest.raises(SwitchError, match=reason):
                switch(session, "minilm")
            assert "private-marker" in search(app, "/private blizzard")[0].text
            assert "private-marker" in search(app, "/search снова")[0].text
        assert app.message("/budget", 22).text == before
    assert not wire.bodies
    assert not any(
        word in caplog.text for word in ("error-marker", "private-marker", "blizzard")
    )


def test_busy_encoder_yields_to_query_and_reminder_before_resuming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys
    from concurrent.futures import ThreadPoolExecutor
    from time import monotonic, sleep

    vault = tmp_path / "server"
    for i in range(40):
        record(vault / f"Page{i}.md", f"Образец {i}")
    record(vault / "January.md", "Снова снег")
    app = Scenario(vault)
    app.message("/task 2026-10-06 в 15:00 встреча, напомни за два часа", 10)
    app.restart()
    session = TaskSession(DB, vault, app.bot.id, OWNER)

    # Replace the isolated encoder, keeping the real IPC and priority queue.
    worker = tmp_path / "venv/bin/python"
    worker.parent.mkdir(parents=True)
    worker.write_text(
        f"#!{sys.executable}\n"
        + """
import json
import sys
import time
from pathlib import Path

root = Path(__file__).parents[2]
for n, line in enumerate(sys.stdin):
    query, texts = json.loads(line)
    if n == 0:
        (root / "busy").touch()
        while not (root / "continue").exists():
            time.sleep(0.01)
        time.sleep(0.5)
    elif not query:
        while not (root / "resume").exists():
            time.sleep(0.01)
    result = [[1.0 if query or 'снег' in text else -1.0] + [0.0]*383 for text in texts]
    print(json.dumps(result), flush=True)
"""
    )
    worker.chmod(0o700)
    monkeypatch.setenv("SEARCH_MODEL", "e5")
    monkeypatch.setenv("SEARCH_MODELS_DIR", str(tmp_path))
    with ThreadPoolExecutor() as pool:
        scan = pool.submit(refresh, session, batch_size=32)
        try:
            until = monotonic() + 5
            while not (tmp_path / "busy").exists():
                assert monotonic() < until
                sleep(0.01)
            assert "встреча" in visible(app.message("/today", 11))
            assert not app.tick("2026-10-06T09:59:59Z")
            (alarm,) = app.tick("2026-10-06T10:00Z", workers=2)
            assert "встреча" in alarm.text
            (tmp_path / "continue").touch()
            page = pool.submit(search, app, "/search образец").result(timeout=4)
            assert any("Образец" in c.text for c in page)
            assert any("неполный" in c.text for c in page)
            assert not scan.done()
        finally:
            (tmp_path / "continue").touch()
            (tmp_path / "resume").touch()
        scan.result(timeout=5)
    assert any("неполный" in c.text for c in search(app, "/search образец"))
    app.restart()
    (hit,) = search(app, "/search blizzard")
    assert "Снова снег" in hit.text
    assert not app.tick("2026-10-06T10:00Z")


def test_rollback_rechecks_words_after_temporary_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SEARCH_MODEL", "e5")
    note = record(tmp_path / "Field.md", "Снова снег")
    original = note.read_bytes()

    class Delayed(Forecast):
        def encode(self, texts: list[str], *, query: bool) -> list[list[float]]:
            vectors = super().encode(texts, query=query)
            if not query and "Метель" in texts:
                note.write_text(note.read_text().replace("Снова снег", "Лето"))
                refresh(session)
                note.write_bytes(original)
            return vectors

    models = {"e5": Delayed("e5"), "minilm": Forecast("minilm")}
    with patch(
        "second_brain.embeddings.local_model",
        side_effect=lambda path, name: models[name],
    ):
        app = Scenario(tmp_path)
        session = TaskSession(DB, tmp_path, app.bot.id, OWNER)
        switch(session, "minilm")
        record(tmp_path / "Winter.md", "Метель")
        switch(session, "rollback")
        (word,) = search(app, "/search снова")
        assert "Снова снег" in word.text
        (meaning,) = search(app, "/search blizzard")
        assert "Снова снег" in meaning.text


def test_incremental_sections_keep_unmodified_hits_and_drop_removed_ones(
    tmp_path: Path,
) -> None:
    note = record(
        tmp_path / "Field.md", "## Лес\n\nЛежит снег\n\n## Дом\n\nМедные трубы"
    )

    class Limited(Forecast):
        reject_repeated = False

        def encode(self, texts: list[str], *, query: bool) -> list[list[float]]:
            if self.reject_repeated and not query and any("трубы" in t for t in texts):
                raise TimeoutError
            return super().encode(texts, query=query)

    model = Limited("e5")
    with patch("second_brain.embeddings.configured", return_value=model):
        app = Scenario(tmp_path)
        session = TaskSession(DB, tmp_path, app.bot.id, OWNER)
        model.reject_repeated = True
        note.write_text(note.read_text().replace("Лежит снег", "Растёт дуб"))
        refresh(session)
        assert "Совпадений нет" in app.message("/search blizzard").text
        (hit,) = search(app, "/search trumpet")
        assert "Медные трубы" in hit.text
        app.click(hit, "Читать")
        assert "Дом" in app.messages[-1].text
        note.write_text(
            note.read_text().partition("## Дом")[0] + "## Парк\n\nВыпал снег"
        )
        refresh(session)
        assert "Совпадений нет" in app.message("/search trumpet", 52).text
        (hit,) = search(app, "/search blizzard")
        assert "Выпал снег" in hit.text
