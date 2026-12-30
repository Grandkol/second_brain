import json
from pathlib import Path
from shutil import copy2, copytree
from typing import Any

import psycopg
import pytest

from second_brain import archive
from tests.integration.scenario import DB, Scenario
from tests.integration.test_task_graph_duplicates import duplicates
from tests.integration.test_task_graph_write import press
from tests.integration.test_task_search_switch import Forecast
from tests.test_capture import OWNER, TOKEN

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def prepare(root: Path, *messages: dict[str, Any]) -> list[str]:
    export = root / "export"
    export.mkdir()
    (export / "photo.jpg").write_bytes(b"synthetic")
    records = [
        {"id": i, "type": "message", "date": f"2025-01-{i:02}T01:02:03", **m}
        for i, m in enumerate(messages, 1)
    ]
    (export / "result.json").write_text(
        json.dumps({"type": "saved_messages", "id": 12, "messages": records})
    )
    args = [
        f"--{name}={root / name}" for name in ("vault", "report", "target", "backup")
    ]
    args.append(f"--telegram={export}")
    assert archive.main(["inspect", *args]) == 0
    assert archive.main(["backup", *args]) == 0
    plan = json.loads((root / "report/report.json").read_bytes())["fingerprint"]
    replay = ["prepare", *args, "--approve", plan]
    assert archive.main(replay) == 0
    return replay


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARCHIVE_DATABASE_URL", DB)
    monkeypatch.setenv("TELEGRAM_OWNER_ID", str(OWNER))
    monkeypatch.setenv("TELEGRAM_BOT_ID", TOKEN.split(":")[0])
    monkeypatch.setenv("SEARCH_MODEL", "minilm")
    monkeypatch.setattr(
        "second_brain.embeddings.local_model", lambda path, name: Forecast(name)
    )


def test_review_finds_paraphrase_only_within_one_privacy_scope(
    tmp_path: Path, model: None
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "Поле.md").write_text("Первый снег")
    (vault / "Тайна.md").write_text("---\nprivate: true\n---\nСильный снег")
    prepare(tmp_path, {"text": "Heavy snowfall"})
    target = tmp_path / "target"
    saved = {p: p.read_bytes() for p in target.rglob("*.md")}
    app = Scenario(target)
    page = duplicates(app)
    assert "Близкий смысл" in page.text and "Тайна" not in page.text
    pair = press(app, page, "Сравнить")
    assert all(
        t in pair.text for t in ("Близкий смысл", "Первый снег", "Heavy snowfall")
    )
    assert all(p.read_bytes() == raw for p, raw in saved.items())


def results(root: Path) -> dict[str, Any]:
    value: dict[str, Any] = json.loads((root / "search.json").read_bytes())
    return value


def test_transfer_search_checks_fresh_versions_privacy_and_gaps(
    tmp_path: Path, model: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from second_brain.archive_search import main

    vault = tmp_path / "vault"
    (vault / "Поле").mkdir(parents=True)
    (vault / "Поле/Зима.md").write_text("Первый снег [[Склон]]")
    (vault / "Склон.md").write_text("Скорость лыжника")
    (vault / "Templates").mkdir()
    (vault / "Templates/Пример.md").write_text("Не индексировать")
    url = "https://example.invalid/plot"
    prepare(
        tmp_path,
        {"text": "Наблюдения за температурой", "url": url},
        {"photo": "missing.jpg"},
    )
    local = tmp_path / "report"
    assert main(["manifest", "--report", str(local)]) == 0
    manifest = local / "search-manifest.json"
    assert all(
        t not in manifest.read_text()
        for t in (str(tmp_path), "Первый снег", "температурой", url)
    )
    report = tmp_path / "remote"
    report.mkdir(mode=0o700)
    copy2(manifest, report)
    target = tmp_path / "server"
    copytree(tmp_path / "target", target)
    index = ["index", "--report", str(report), "--target", str(target)]
    assert main(index) == 0
    first = results(report)
    assert first["words"] == first["vectors"] == first["graph"] == 3
    assert first["relations"] == 1
    assert {e["reason"] for e in first["entries"]} == {"", "excluded", "media"}
    app = Scenario(target)
    assert "Первый снег" in app.message("/search snowfall", 10).text
    assert "Совпадений нет" in app.message("/private снег", 11).text
    assert "Совпадений нет" in app.message("/search индексировать", 12).text
    (target / "Поле/.private").touch()
    assert "Первый снег" in app.message("/private снег", 13).text
    (target / "Склон.md").unlink()
    winter = target / "Поле/Зима.md"
    winter.write_text(winter.read_text().replace("Первый", "Свежий"))
    monkeypatch.delenv("SEARCH_MODEL")
    assert main(index) == 0
    changed = results(report)
    assert changed["private"] == changed["missing"] == 1
    assert changed["relations"] == changed["vectors"] == 0
    assert changed["words"] == 2
    assert "Свежий снег" in app.message("/private снег", 14).text
    assert url in app.message("/search " + url, 15).text
    assert url in app.message("/search температурой", 16).text
    assert "Совпадений нет" in app.message("/search лыжника", 17).text
    assert main([*index[:-1], str(tmp_path / "target")]) != 0
    target.rename(tmp_path / "old")
    copytree(tmp_path / "target", target)
    assert main(index) != 0


def test_replay_honors_confirmed_merge_and_undo(
    tmp_path: Path, model: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import timedelta

    from second_brain.archive_search import main
    from tests.integration.test_task_graph_duplicates import preview

    monkeypatch.delenv("SEARCH_MODEL")

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "Сад.md").write_text("Источник [[Избранное Telegram/12-2|схема]]")
    url = "https://example.invalid/sensor"
    replay = prepare(
        tmp_path,
        {"text": "Датчик", "url": url},
        {"text": "Описание", "url": url, "photo": "photo.jpg"},
    )
    target = tmp_path / "target"
    report = tmp_path / "report"
    index = ["index", "--target", str(target), "--report", str(report)]
    assert main(index) == 0
    before = {p: p.read_bytes() for p in target.rglob("*.md")}
    app = Scenario(target)
    assert "Один источник" in duplicates(app).text
    plan = preview(app, "12-1")
    assert all(
        t in plan.text
        for t in (
            "Датчик",
            "Описание",
            "2025-01-01",
            "2025-01-02",
            '"telegram_message_id": 2',
            url,
            "photo.jpg",
            "Сад.md",
        )
    )
    assert all(p.read_bytes() == raw for p, raw in before.items())
    merged = press(app, plan, "Подтвердить объединение")
    assert "Объединено" in merged.text
    assert archive.main(replay) == 0
    counts = json.loads((report / "report.json").read_bytes())["saved"]
    assert counts["written"] == counts["missing"] == 0 and counts["merged"] == 1
    assert main(index) == 0 and results(report)["words"] == 2
    assert "12-1|схема" in (target / "Сад.md").read_text()
    first = target / "Избранное Telegram/12-1.md"
    original = first.read_text()
    first.write_text(original.replace("Описание", "Изменение"))
    assert archive.main(replay) != 0
    assert "Изменение" in press(app, merged, "Отменить").text
    first.write_text(original)
    app.restart()
    assert (
        "восстановлены"
        in press(app, press(app, duplicates(app), "История"), "Отменить").text
    )
    assert archive.main(replay) == 0
    assert json.loads((report / "report.json").read_bytes())["saved"]["unchanged"] == 2
    assert main(index) == 0 and results(report)["words"] == 3
    assert all(p.read_bytes() == raw for p, raw in before.items())
    merged = press(app, preview(app, "12-1"), "Подтвердить объединение")
    app.now += timedelta(days=90)
    assert "90 дней" in press(app, merged, "Отменить").text
    assert archive.main(replay) == 0 and len(list(target.rglob("*.md"))) == 2


def test_local_quality_scores_precommitted_sample_without_certifying_a_fake_model(
    tmp_path: Path, model: None, capsys: pytest.CaptureFixture[str]
) -> None:
    from hashlib import sha256

    from second_brain.archive_search import main

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "Дневник.md").write_text("---\nprivate: true\n---\n## Январь\nПервый снег")
    url = "https://example.invalid/sensor"
    prepare(tmp_path, {"text": "Датчик", "url": url})
    report = tmp_path / "report"
    args = ["--target", str(tmp_path / "target"), "--report", str(report)]
    assert main(["index", *args]) == 0
    data = results(report)
    assert data["index_bytes"] > 0 and data["seconds"] > 0 and data["memory_kib"] > 0
    expected = next(e["id"] for e in data["entries"] if e["private"])
    sample = report / "queries.json"
    sample.write_text(
        json.dumps(
            [
                {
                    "query": "snowfall",
                    "private": True,
                    "id": expected,
                    "section": "Январь",
                },
                {"query": url, "private": False, "url": url},
                {
                    "query": "snowfall",
                    "private": True,
                    "id": expected,
                    "section": "Февраль",
                },
                {"query": "snowfall", "private": False},
                {"query": "quasar", "private": False},
            ]
        )
    )
    sample.chmod(0o600)
    command = [
        "quality",
        *args,
        "--sample-sha256",
        sha256(sample.read_bytes()).hexdigest(),
    ]
    assert main(command) == 0
    summary = json.loads((report / "quality.json").read_bytes())
    assert summary["hits"] == 2 and summary["positive"] == 3
    assert summary["empty"] == 1 and summary["negative"] == 2
    assert summary["missed"] == [3, 4] and summary["violations"] == 0
    assert summary["warm_p95_ms"] > 0 and not summary["personal_passed"]
    sample.write_bytes(sample.read_bytes() + b" ")
    assert main(command) != 0
    assert all(
        t not in str(capsys.readouterr()) + str(summary)
        for t in (url, "quasar", "snowfall", expected)
    )


def test_local_search_rebuilds_from_files_without_touching_live_stand(
    tmp_path: Path,
    model: None,
    monkeypatch: pytest.MonkeyPatch,
    database: psycopg.Connection[tuple[object, ...]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    from second_brain.archive_search import main
    from tests.integration.test_task_search import record
    from tests.test_capture import DATABASE

    live = tmp_path / "live"
    record(live / "Стeнд.md", "Сигнал стенда")
    app = Scenario(live)
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "Привод.md").write_text(
        "---\nprivate: true\n---\nСигнал датчика [[Контроль]]"
    )
    (vault / "Контроль.md").write_text("Показания")
    prepare(tmp_path, *[{"text": f"Сигнал теста {n}"} for n in range(6)])
    report = tmp_path / "report"
    target = tmp_path / "target"
    saved = {p: p.read_bytes() for p in target.rglob("*.md")}
    args = ["--report", str(report), "--target", str(target)]
    assert main(["index", *args]) != 0
    assert "Сигнал стенда" in app.message("/search Сигнал", 50).text
    monkeypatch.setenv("ARCHIVE_DATABASE_URL", DATABASE + " dbname=archive_test")
    monkeypatch.delenv("SEARCH_MODEL")
    for private in (False, True):
        database.execute("CREATE DATABASE archive_test")
        try:
            assert main(["index", *args]) == 0
            assert results(report)["relations"] == 1
            query = report / "query.json"
            query.write_text(json.dumps({"query": "Сигнал", "private": private}))
            query.chmod(0o600)
            assert main(["search", *args]) == 0
            output = report / "results.json"
            hits = json.loads(output.read_bytes())["hits"]
            assert len(hits) == (1 if private else 5)
            assert (
                "стенда" not in output.read_text()
                and output.stat().st_mode & 0o077 == 0
            )
            if private:
                assert "Сигнал датчика" in hits[0]["text"]
        finally:
            database.execute("DROP DATABASE archive_test")
    assert all(p.read_bytes() == raw for p, raw in saved.items())
    assert "Сигнал" not in str(capsys.readouterr())


def test_relocated_export_replay_requires_registered_history_and_matching_versions(
    tmp_path: Path, model: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from second_brain.archive_search import main

    (tmp_path / "vault").mkdir()
    replay = prepare(tmp_path, {"text": "Датчик"}, {"text": "Данные"})
    report = tmp_path / "report"
    target = tmp_path / "target"
    assert main(["index", "--report", str(report), "--target", str(target)]) == 0
    before = {p: p.read_bytes() for p in target.rglob("*.md")}
    settings = target / ".obsidian/workspace.json"
    settings.parent.mkdir()
    settings.write_text("локальные настройки")
    assert archive.main(["verify", *replay[1:-2]]) == 0
    assert settings.read_text() == "локальные настройки"
    with monkeypatch.context() as offline:
        offline.delenv("ARCHIVE_DATABASE_URL")
        assert archive.main(replay) != 0
    moved = tmp_path / "moved"
    (tmp_path / "export").rename(moved)
    data = json.loads((moved / "result.json").read_bytes())
    data["messages"].reverse()
    (moved / "result.json").write_text(json.dumps(data))
    args = [
        f"--telegram={moved}" if v.startswith("--telegram=") else v
        for v in replay[1:-2]
    ]
    assert archive.main(["inspect", *args]) == 0
    assert archive.main(["backup", *args]) == 0
    approved = json.loads((report / "report.json").read_bytes())["fingerprint"]
    assert archive.main(["prepare", *args, "--approve", approved]) == 0
    assert archive.main(["verify", *args]) == 0
    assert all(p.read_bytes() == raw for p, raw in before.items())


def test_pause_between_batches_and_resume_without_repeating_completed_embeddings(
    tmp_path: Path,
    model: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from second_brain.archive_search import main

    vault = tmp_path / "vault"
    vault.mkdir()
    for i in range(34):
        (vault / f"{i}.md").write_text(f"Сад номер {i}")
    prepare(tmp_path, {"text": "Датчик"})
    report = tmp_path / "report"
    args = ["--target", str(tmp_path / "target"), "--report", str(report)]
    batches: list[str] = []
    pauses: list[int] = []

    class Pausing(Forecast):
        def encode(self, texts: list[str], *, query: bool) -> list[list[float]]:
            if not pauses:
                pauses.append(main(["stop", "--report", str(report)]))
            batches.extend(texts)
            return super().encode(texts, query=query)

    monkeypatch.setattr(
        "second_brain.embeddings.local_model", lambda path, name: Pausing(name)
    )
    assert main(["index", *args]) != 0 and pauses == [0]
    partial = results(report)
    assert 0 < partial["vectors"] < 35 and partial["pending"] > 0
    assert main(["resume", *args]) == 0
    final = results(report)
    assert (
        final["words"] == final["vectors"] == final["graph"] == 35
        and not final["pending"]
    )
    assert len(set(batches)) == len(batches)


def test_saved_replies_follow_all_album_sources_before_external_chat(
    tmp_path: Path, model: None
) -> None:
    from second_brain.archive_search import main
    from tests.integration.test_task_chat import ChatWire

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "Сад.md").write_text("Оранжерея открыта")
    prepare(
        tmp_path,
        {"text": "Первая часть", "grouped_id": 321},
        {"text": "Другая часть", "photo": "photo.jpg", "grouped_id": 321},
        {"text": "Оранжерея тайныйответ", "reply_to_message_id": 1},
        {"text": "Оранжерея неизвестныйответ", "reply_to_message_id": 555},
    )
    target = tmp_path / "target"
    assert (
        main(["index", "--target", str(target), "--report", str(tmp_path / "report")])
        == 0
    )
    wire = ChatWire()
    app = Scenario(target, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    part = target / "Избранное Telegram/12-2.md"
    part.write_text(part.read_text().replace("type: note", "type: note\nprivate: true"))
    app.message("/ask Оранжерея", 2)
    sent = str(wire.payload())
    assert (
        "открыта" in sent
        and "тайныйответ" not in sent
        and "неизвестныйответ" not in sent
    )
    assert "тайныйответ" in app.message("/private Оранжерея", 3).text


def test_removed_import_marker_cannot_open_material_in_running_chat(
    tmp_path: Path, model: None
) -> None:
    from second_brain.archive_search import main
    from tests.integration.test_task_chat import ChatWire

    vault = tmp_path / "vault"
    (vault / "Сад").mkdir(parents=True)
    (vault / "Сад/.private").touch()
    (vault / "Сад/Цветы.md").write_text("Оранжерея тайнаязапись")
    prepare(tmp_path, {"text": "Оранжерея открыта"})
    target = tmp_path / "target"
    assert (
        main(["index", "--target", str(target), "--report", str(tmp_path / "report")])
        == 0
    )
    wire = ChatWire()
    app = Scenario(target, provider=wire.provider())
    app.message("/ai чат вкл", 1)
    (target / "Сад/.private").unlink()
    app.message("/ask Оранжерея", 2)
    sent = str(wire.payload())
    assert "открыта" in sent and "тайнаязапись" not in sent
    assert "тайнаязапись" in app.message("/private Оранжерея", 3).text


def test_unregistered_stand_keeps_search_in_templates_and_custom_hidden_folders(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_search import record

    for folder in ("Templates", "Шаблоны", ".custom"):
        record(tmp_path / folder / f"{folder.strip('.')}.md", f"Реестр {folder}")
    text = Scenario(tmp_path).message("/search Реестр", 1).text
    assert all(name in text for name in ("Templates", "Шаблоны", "custom"))
