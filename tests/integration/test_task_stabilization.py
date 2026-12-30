from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from second_brain.privacy import open_sources
from tests.integration.scenario import DB, Scenario
from tests.integration.test_task_ai import account
from tests.test_capture import OWNER

pytestmark = pytest.mark.usefixtures("database", "offline_ai")


def test_conflicting_source_with_a_distinct_id_is_local(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    source, reply = uuid4(), uuid4()
    (tmp_path / "Leaf.md").write_text(
        f"---\nid: {reply}\nsource_id: {source}\n---\nLeaf"
    )
    (tmp_path / "Root.md").write_text(f"---\nid: {source}\n---\nSource")
    with psycopg.connect(DB) as db:
        owner = app.bot.id, OWNER
        assert open_sources(tmp_path, {reply}, db, owner)
        other = uuid4()
        (tmp_path / "Root.sync-conflict-20261230-TEST.md").write_text(
            f"---\nid: {other}\n---\nUpdated"
        )
        assert not open_sources(tmp_path, {reply}, db, owner)
        assert not open_sources(tmp_path, {other}, db, owner)


def test_web_answer_reservation_is_counted_once_per_job(tmp_path: Path) -> None:
    ai = account(Scenario(tmp_path))
    day = date(2026, 12, 30)
    key = (*ai.owner, uuid4())
    with psycopg.connect(DB) as db:
        db.execute(
            """INSERT INTO ai_jobs(bot_id,owner_id,test,job,kind,state,answer_hold)
          VALUES (%s,%s,%s,%s,'web','running',0.05)""",
            key,
        )
        for actual in (Decimal("0.01"), None):
            db.execute(
                "INSERT INTO ai_attempts VALUES (%s,%s,%s,%s,%s,%s,'test',0.02,%s)",
                (*key, uuid4(), day, actual),
            )
        assert ai.totals(db, day) == (Decimal("0.01"), Decimal("0.07"))


def test_owner_only_aggregate_diagnostics(tmp_path: Path) -> None:
    from second_brain import diagnostics
    from tests.test_capture import incoming

    app = Scenario(tmp_path)
    app.feed(incoming(text="/health", chat={"id": OWNER, "type": "group"}))
    assert not app.messages
    app.message("/note secret-marker", 4)
    app.message("/save_private", 5)
    assert "Следующий" in app.message("/status", 6).text
    for i, command in enumerate(diagnostics.COMMANDS, 7):
        response = app.message(command, i).text
        assert "secret-marker" not in response and "Не удалось" not in response
    assert "Следующий" in app.message("/status", 14).text
    (tmp_path / "secret-marker.sync-conflict-123.md").write_text("private")
    health = app.message("/health", 15).text
    assert "конфликты" in health and "secret-marker" not in health
    with psycopg.connect(DB) as db:
        db.execute("UPDATE chat_journal SET trusted=false")
    assert "журнал" in app.message("/health", 16).text


def test_search_load_lease_recovery_and_private_ranking(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from second_brain import search_index
    from second_brain.archive_quality import local_search
    from second_brain.task_versions import TaskSession

    app = Scenario(tmp_path)
    session = TaskSession(DB, tmp_path, app.bot.id, OWNER)
    ids = [uuid4() for _ in range(96)]
    for i, key in enumerate(ids):
        (tmp_path / f"file-{i}.md").write_text(
            f"---\nid: {key}\nprivate: {'true' if i % 2 else 'false'}\n---\n# Sample {i}\n\nКонтроль marker{i} материал."
        )
    search_index.refresh_words(session, batch_size=1)
    with psycopg.connect(DB) as db:
        assert db.execute("SELECT count(*) FROM search_pending").fetchone() == (95,)
        db.execute(
            "UPDATE search_pending SET lease=gen_random_uuid(),available_at=now()-interval '1 second'"
        )
    with ThreadPoolExecutor(2) as pool:
        list(
            pool.map(
                lambda _: search_index.refresh_words(session, batch_size=24), range(2)
            )
        )
    for _ in range(4):
        search_index.refresh_words(session, batch_size=24)
    with psycopg.connect(DB) as db:
        assert db.execute("SELECT count(*) FROM search_pending").fetchone() == (0,)
        assert db.execute(
            "SELECT count(distinct document_id) FROM search_passages"
        ).fetchone() == (96,)
    for i in [0, 1, 18, 45, 73, 94]:
        result = local_search(session, {"query": f"marker{i}", "private": bool(i % 2)})
        assert not result["violation"] and result["hits"][0]["id"] == str(ids[i])
    assert not local_search(session, {"query": "marker0", "private": True})["hits"]


def test_signal_load_preserves_uncertain_delivery(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from second_brain import reminders

    app = Scenario(tmp_path)
    owner = app.bot.id, OWNER
    with psycopg.connect(DB) as db:
        db.execute(
            """INSERT INTO task_signals(bot_id,owner_id,task_id,kind,at,path,version)
        SELECT %s,%s,gen_random_uuid(),'due',%s::timestamptz+i*interval '1 second','test.md','test'
        FROM generate_series(0,4999) AS i""",
            (*owner, app.now),
        )
    (signal,) = reminders.due_signals(DB, *owner, app.now)

    def reserve(_: int) -> bool:
        with psycopg.connect(DB) as db:
            return reminders.reserve(db, *owner, signal, app.now)

    # Hold the indexer's queue while competing senders claim a due signal.
    with ThreadPoolExecutor(4) as pool, psycopg.connect(DB) as indexer:
        indexer.execute("LOCK TABLE search_pending IN ACCESS EXCLUSIVE MODE")
        attempts = [pool.submit(reserve, i) for i in range(8)]
        assert sum(future.result(timeout=5) for future in attempts) == 1
    assert not reminders.due_signals(DB, *owner, app.now)
    with psycopg.connect(DB) as db:
        assert db.execute(
            "SELECT state FROM task_signals WHERE id=%s", (signal.id,)
        ).fetchone() == ("unknown",)


def test_monitor_reports_expired_retry_and_temporary_failures(tmp_path: Path) -> None:
    from datetime import timedelta

    from second_brain import diagnostics

    ai = account(Scenario(tmp_path))
    now = ai.clock()
    with psycopg.connect(DB) as db:
        db.execute(
            """INSERT INTO task_signals(bot_id,owner_id,task_id,kind,at,path,version,state,retry_at)
            VALUES (%s,%s,gen_random_uuid(),'due',%s,'test.md','test','rejected',%s)""",
            (*ai.owner[:2], now - timedelta(hours=1), now - timedelta(minutes=4)),
        )
        db.execute(
            """INSERT INTO ai_jobs(bot_id,owner_id,test,job,kind,state,started)
            SELECT %s,%s,%s,gen_random_uuid(),'time','temporary',%s FROM generate_series(1,3)""",
            (*ai.owner, now),
        )
    report = diagnostics.inspect(ai.session, now)
    assert {"reminders", "ai"} <= set(report.issues)
    assert report.late == 1
