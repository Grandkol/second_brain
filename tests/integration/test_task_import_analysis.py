"""Owner-visible archive classification, review and budget controls."""

import json
from pathlib import Path
from typing import Any

import psycopg
import pytest

from second_brain.ai import AI
from second_brain.task_versions import TaskSession
from tests.integration.scenario import DB, Scenario
from tests.integration.test_task_graph_write import enable as enable_graph
from tests.integration.test_task_knowledge import choose, enable
from tests.integration.test_task_knowledge_ai import SAMPLE, Classifier
from tests.integration.test_task_search import record
from tests.test_capture import OWNER

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def command(
    app: Scenario, action: str, *args: str, status: int = 0, database: str = DB
) -> dict[str, Any]:
    from second_brain.archive_analysis import main

    report = app.vault.parent / "report"
    session = TaskSession(database, app.vault, app.bot.id, OWNER)
    ai = AI(session, app.provider, lambda: app.now)
    assert (
        main(
            [action, "--report", str(report), "--target", str(app.vault), *args], ai=ai
        )
        == status
    )
    return json.loads((report / "analysis.json").read_bytes()) if status == 0 else {}


def test_restart_keeps_imported_versions_and_reviews_only_shown_changes(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    wire = Classifier()
    app = Scenario(vault, provider=wire.provider())
    enable(app)
    enable_graph(app)
    app.message("/ai разметка вкл", 3)
    record(vault / "project.md", "# Мастерская", "type: project\n")
    one = record(
        vault / "one.md",
        "FastAPI. Проект Мастерская",
        "tags: [Ручная]\nsb_projects: [Мастерская]\n",
    )
    two = record(vault / "two.md", "FastAPI")
    other = record(vault / "other.md", SAMPLE)
    original = {p: p.read_bytes() for p in vault.glob("*.md")}
    command(app, "register")
    app.restart()
    assert {p: p.read_bytes() for p in vault.glob("*.md")} == original
    assert "Предложений пока нет" in app.message("/review", 4).text
    report = command(app, "local")
    assert report["relations"] and "FastAPI" in str(report["suggestions"])
    group = app.message("/review", 5)
    group = choose(app, "Далее", group)
    assert "FastAPI" in group.text and "Выбрано 2 из 2" in group.text
    two.write_text(two.read_text() + " офлайн")
    result = choose(app, "Принять", group)
    assert "Изменено 1" in result.text and "Спорных 1" in result.text
    assert "Ручная" in one.read_text() and "categories:" not in one.read_text()
    assert "tags:" not in two.read_text()
    app.restart()
    assert "tags:" in two.read_text() and "categories:" in two.read_text()
    other.rename(vault / "moved.md")
    app.restart()
    assert not wire.requests


@pytest.mark.parametrize(("size", "sample"), [(0, 0), (12, 12), (40, 40), (70, 50)])
def test_comparable_local_sample_includes_minorities(
    tmp_path: Path, size: int, sample: int
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    wire = Classifier()
    app = Scenario(vault, provider=wire.provider())
    enable(app)
    app.message("/ai разметка вкл", 3)
    for i in range(size):
        if i == 0:
            record(
                vault / "personal" / "rare.md",
                "Python. Local restricted material for archival study",
                "private: true\nsource: telegram_saved\n",
            )
        else:
            record(vault / f"{i}.md", SAMPLE + str(i))
    command(app, "register")
    report = command(app, "local")
    assert len(report["sample"]) == sample
    assert report["limited"] == (size < 30)
    assert not wire.requests
    if not size:
        assert "Нет" in report["reason"]
        return
    assert report["private"] == 1 and report["eligible"] == sample - 1
    assert any(
        row["source"] == "Избранное" and row["private"] for row in report["sample"]
    )
    assert report["quality"]["tags"] == {
        "pending": 1,
        "rejected": 0,
        "accepted": 0,
        "corrected": 0,
    }
    assert "Отклонено 1" in choose(app, "Отклонить", app.message("/review", 4)).text
    app.restart()
    again = command(app, "local")
    assert again["sample"] == report["sample"]
    assert again["quality"]["tags"]["rejected"] == 1
    assert not wire.requests


def switch(app: Scenario, enabled: bool = True) -> None:

    from second_brain.archive_analysis import set_active

    with psycopg.connect(DB) as db:
        set_active(db, TaskSession(DB, app.vault, app.bot.id, OWNER), enabled)


def prepared(tmp_path: Path, wire: Classifier, count: int = 3) -> Scenario:
    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault, provider=wire.provider())
    enable(app)
    app.message("/ai разметка вкл", 3)
    for i in range(count):
        record(vault / "public" / f"{i}.md", SAMPLE)
    record(vault / "closed" / "four.md", "Secret " + SAMPLE, "private: true\n")
    command(app, "register")
    return app


def test_independent_permissions_forecast_and_shared_budget(
    tmp_path: Path, database: psycopg.Connection[tuple[object, ...]]
) -> None:
    wire = Classifier()
    wire.reply = {
        "candidates": [
            {
                "field": "categories",
                "value": "Разработка",
                "quote": "обработки запросов",
            }
        ]
    }
    app = prepared(tmp_path, wire)
    first = command(app, "local", "--count", "1")
    assert not first["active"] and first["trial"]["upper"] == "0.10"
    command(
        app,
        "trial",
        "--count",
        "1",
        "--approve",
        first["trial"]["approval"],
        "--limit",
        "1",
        status=2,
    )
    switch(app)
    plan = command(app, "local", "--count", "1")["trial"]
    assert plan["model"] == "quick" and plan["provider"] == "Тест"
    consent = ["--count", "1", "--approve", plan["approval"]]
    database.execute("CREATE DATABASE copied_account TEMPLATE recovery")
    try:
        command(
            app,
            "trial",
            *consent,
            "--limit",
            "1",
            status=2,
            database=DB + " dbname=copied_account",
        )
    finally:
        database.execute("DROP DATABASE copied_account")
    command(app, "trial", *consent, status=2)
    command(app, "trial", *consent, "--limit", "0.09", status=2)
    command(app, "full", *consent, "--limit", "1", status=2)
    assert not wire.requests
    trial = command(app, "trial", *consent, "--limit", "0.10")
    assert len(wire.requests) == 1 and "Secret" not in str(wire.requests)
    assert trial["costs"]["trial"]["spent"] == "0.10"
    assert trial["forecast"] == ["0.20", "0.20"]
    assert trial["full"]["upper"] == "0.20"
    app.restart()
    command(app, "trial", *consent, "--limit", "0.10", status=2)
    assert len(wire.requests) == 1
    full = command(
        app, "full", "--approve", trial["full"]["approval"], "--limit", "0.20"
    )
    assert len(wire.requests) == 3 and "Secret" not in str(wire.requests)
    assert full["costs"]["full"]["spent"] == "0.20"
    budget = app.message("/budget", 4).text
    assert "Проба архива · Потрачено $0,10" in budget
    assert "Анализ архива · Потрачено $0,20" in budget
    assert "Организация знаний · Лимит $3,00 · Потрачено $0,30" in budget
    assert "Изменено 3" in choose(app, "Принять", app.message("/review", 5)).text
    app.restart()
    assert len(wire.requests) == 3


def run_paid(app: Scenario, stage: str = "trial") -> dict[str, Any]:
    quote = command(app, "local")[stage]
    return command(app, stage, "--approve", quote["approval"], "--limit", "1")


@pytest.mark.parametrize("change", ["pause", "private", "switch"])
def test_interrupt_keeps_cost_and_discards_late_answer(
    tmp_path: Path, change: str
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from tests.integration.test_task_knowledge_ai import Delayed

    wire = Delayed()
    app = prepared(tmp_path, wire, count=2)
    switch(app)
    marker = app.vault / "public" / ".private"
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(run_paid, app)
        try:
            assert wire.started.wait(10)
            assert (
                "Проба архива · Потрачено $0,00 · Резерв $0,10"
                in app.message("/budget", 4).text
            )
            if change == "pause":
                command(app, "pause")
            elif change == "private":
                marker.touch()
            else:
                switch(app, False)
        finally:
            wire.finish.set()
        report = running.result()
    assert len(wire.requests) == 1 and report["costs"]["trial"]["spent"] == "0.10"
    if change == "private":
        marker.unlink()
    if change == "switch":
        switch(app)
    app.restart()
    assert "Предложений пока нет" in app.message("/review", 6).text
    if change == "private":
        assert not command(app, "local")["full"]["documents"]
    else:
        run_paid(app, "full")
        assert len(wire.requests) == 2


@pytest.mark.parametrize(
    "setting",
    ["/budget разметка 0", "/budget разметка 0,09", "/budget 0,09"],
    ids=["zero", "classification", "total"],
)
def test_archive_checks_each_limit_and_never_resumes_next_month(
    tmp_path: Path, setting: str
) -> None:
    wire = Classifier()
    app = prepared(tmp_path, wire)
    switch(app)
    app.message(setting, 5)
    assert "Недостаточно" in run_paid(app)["status"]
    app.now = app.now.replace(month=11)
    app.restart()
    assert not wire.requests


def test_unknown_charge_stays_reserved_until_manual_reconciliation(
    tmp_path: Path,
) -> None:
    class Lost(Classifier):
        def __call__(
            self,
            url: str,
            headers: dict[str, str],
            body: dict[str, Any],
            timeout: float,
        ) -> tuple[int, dict[str, Any]]:
            self.requests.append(body)
            raise TimeoutError

    wire = Lost()
    app = prepared(tmp_path, wire, count=1)
    switch(app)
    trial = run_paid(app)
    assert "сверка" in trial["status"]
    assert trial["costs"]["trial"]["reserved"] == "0.10"
    app.restart()
    report = command(app, "local")
    assert report["unsettled"] == 1 and not report["full"]["documents"]
    queue = choose(app, "Очередь", app.message("/ai", 4))
    reconcile = next(
        line for line in queue.text.splitlines() if line.startswith("/ai сверка")
    )
    assert "сверён" in app.message(reconcile.replace("СУММА", "0,08"), 5).text
    settled = command(app, "local")
    assert settled["costs"]["trial"]["spent"] == "0.08"
    assert settled["unsettled"] == 0 and not settled["full"]["documents"]
    assert len(wire.requests) == 1


def test_closed_result_cannot_be_applied_or_reused_after_marker_loss(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_knowledge_ai import Delayed

    wire = Delayed()
    wire.finish.set()
    app = prepared(tmp_path, wire, count=1)
    switch(app)
    run_paid(app)
    review = app.message("/review", 4)
    assert "Разработка" in review.text
    marker = app.vault / "public" / ".private"
    marker.touch()
    app.restart()
    choose(app, "Принять", review)
    assert "categories:" not in (marker.parent / "0.md").read_text()
    marker.unlink()
    app.restart()
    assert "Предложений пока нет" in app.message("/review", 5).text
    report = command(app, "local")
    assert not report["suggestions"] and not report["eligible"]
    note = marker.parent / "0.md"
    note.write_text(note.read_text() + " More details after marker loss.")
    app.restart()
    assert len(wire.requests) == 1


def test_explicit_reclassification_of_import_only_offers_changes(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault)
    enable(app)
    item = record(vault / "old.md", "Архитектура FastAPI")
    before = item.read_bytes()
    command(app, "register")
    app.restart()
    card = choose(app, "Разметка", app.message("/search Архитектура", 3))
    result = choose(app, "Классифицировать", card)
    assert item.read_bytes() == before
    assert "/review" in result.text
    assert "Разработка" in app.message("/review", 4).text


def test_moving_a_prepared_note_out_of_excluded_folder_is_not_new(
    tmp_path: Path,
) -> None:
    from second_brain.archive import main

    old = tmp_path / "old"
    old.mkdir()
    app = Scenario(old)
    enable(app)
    src = tmp_path / "vault" / "drafts"
    src.mkdir(parents=True)
    (src / "one.md").write_text("FastAPI")
    (tmp_path / "vault" / "two.md").write_text("FastAPI")
    args = [
        part
        for name in ("target", "vault", "report", "backup")
        for part in ("--" + name, str(tmp_path / name))
    ]
    assert main(["inspect", *args]) == 0
    assert main(["backup", *args]) == 0
    code = json.loads((tmp_path / "report" / "report.json").read_bytes())["fingerprint"]
    assert main(["prepare", *args, "--approve", code]) == 0
    app.vault = tmp_path / "target"
    one = app.vault / "drafts" / "one.md"
    two = app.vault / "two.md"
    assert "id:" in one.read_text() and "id:" in two.read_text()
    before = one.read_bytes(), two.read_bytes()
    command(app, "register")
    one = one.rename(app.vault / "one.md")
    app.restart()
    assert (one.read_bytes(), two.read_bytes()) == before


def test_forecast_scales_with_remaining_excerpt_volume(tmp_path: Path) -> None:
    from decimal import Decimal

    from second_brain.ai import Model, Provider

    wire = Classifier()
    vault = tmp_path / "server"
    vault.mkdir()
    model = Model(
        "variable", "Fast", Decimal("0.10"), Decimal("0.0001"), Decimal("0.001"), 2000
    )
    app = Scenario(vault, provider=Provider((model,), wire))
    enable(app)
    app.message("/ai разметка вкл", 3)
    text = "Document materials on design of robust systems."
    record(vault / "one.md", text)
    record(vault / "two.md", text * 2)
    command(app, "register")
    switch(app)
    quote = command(app, "local", "--count", "1")["trial"]
    result = command(
        app, "trial", "--count", "1", "--approve", quote["approval"], "--limit", "1"
    )
    assert result["costs"]["trial"]["spent"] == "0.1060"
    assert result["full"]["upper"] == "0.6840"
    remaining = result["full"]["characters"]
    observed = quote["characters"]
    assert {remaining, observed} == {len(text), 2 * len(text)}
    forecast = Decimal("0.112") if remaining > observed else Decimal("0.103")
    assert [Decimal(x) for x in result["forecast"]] == [forecast, forecast]


def test_recheck_paid_result_on_review_and_reuse_only_if_authorized(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_knowledge_ai import Delayed

    wire = Delayed()
    wire.finish.set()
    app = prepared(tmp_path, wire, count=1)
    switch(app)
    run_paid(app)
    review = app.message("/review", 4)
    switch(app, False)
    choose(app, "Принять", review)
    note = app.vault / "public" / "0.md"
    assert "categories:" not in note.read_text()
    assert "Предложений пока нет" in app.message("/review", 5).text
    switch(app)
    report = command(app, "local")
    assert not report["trial"]["documents"] and not report["full"]["documents"]
    assert "Изменено 1" in choose(app, "Принять", app.message("/review", 6)).text
    assert len(wire.requests) == 1


def test_registration_rechecks_transferred_markers_before_sampling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from second_brain import archive_analysis, archive_search
    from tests.integration.test_task_import_search import prepare
    from tests.test_capture import TOKEN

    monkeypatch.setenv("ARCHIVE_DATABASE_URL", DB)
    monkeypatch.setenv("TELEGRAM_OWNER_ID", str(OWNER))
    monkeypatch.setenv("TELEGRAM_BOT_ID", TOKEN.split(":")[0])
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / ".private").touch()
    (vault / "entry.md").write_text(SAMPLE)
    prepare(tmp_path, {"text": "Imported material"})
    target = tmp_path / "target"
    report = tmp_path / "report"
    args = ["--target", str(target), "--report", str(report)]
    assert archive_search.main(["index", *args]) == 0
    marker = target / ".private"
    marker.unlink()
    assert archive_analysis.main(["register", *args]) == 2
    marker.touch()
    assert archive_analysis.main(["register", *args]) == 0
    assert archive_analysis.main(["local", *args]) == 0
    assert json.loads((report / "analysis.json").read_bytes())["private"] == 2


def test_pause_after_reservation_allows_new_consent_only_for_unsent_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire = Classifier()
    app = prepared(tmp_path, wire, count=1)
    switch(app)
    initial = command(app, "local")["trial"]
    close = psycopg.Connection.close
    checking = False
    paused = False

    def interrupt(db: psycopg.Connection[tuple[object, ...]]) -> None:
        nonlocal checking, paused
        close(db)
        if checking or paused:
            return
        checking = True
        try:
            if command(app, "local")["costs"]["trial"]["reserved"] == "0.10":
                paused = True
                command(app, "pause")
        finally:
            checking = False

    with monkeypatch.context() as m:
        m.setattr(psycopg.Connection, "close", interrupt)
        report = command(app, "trial", "--approve", initial["approval"], "--limit", "1")
    assert paused and not wire.requests
    assert report["trial"]["documents"] == initial["documents"]
    assert report["costs"]["trial"]["count"] == 0
    command(app, "trial", "--approve", initial["approval"], "--limit", "1", status=2)
    assert not wire.requests
    assert run_paid(app)["costs"]["trial"]["spent"] == "0.10"
    assert len(wire.requests) == 1
