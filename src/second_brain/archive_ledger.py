"""Carry only owner settings, restrictions and accounting records across databases."""

import json
import os
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

from psycopg import sql

from second_brain import chat_policy, graph_archive
from second_brain.ai import AI
from second_brain.archive_paths import write_json
from second_brain.task_versions import Connection, TaskSession
from second_brain.tasks import utc_now
from second_brain.vault import private_directory, read_audio, store_audio

SETTINGS = (
    "daily_digests",
    "task_preferences",
    "voice_preferences",
    "reminder_preferences",
    "capture_privacy",
    "ai_accounts",
    "ai_months",
    "summary_settings",
    "knowledge_settings",
    "chat_limits",
)
LEDGER = (*SETTINGS, "ai_jobs", "ai_attempts", "chat_journal", "archive_tasks")


def stores(session: TaskSession, *, prefix: str = "") -> tuple[Path, Path]:
    ai = AI(session, None, utc_now)
    return chat_policy.directory(ai, prefix=prefix) / chat_policy.journal_name(
        ai, prefix=prefix
    ), graph_archive.directory(session, prefix=prefix)


def journal_record(db: Connection, session: TaskSession) -> dict[str, Any]:
    row = db.execute(
        """SELECT id,revision,erased FROM chat_journal
        WHERE bot_id=%s AND owner_id=%s AND trusted""",
        session[2:],
    ).fetchone()
    if not row:
        raise ValueError("Untrusted journal")
    return {
        "id": str(row[0]),
        "revision": row[1],
        "erased": sorted(map(str, row[2])),
        "blocked": sorted(map(str, chat_policy.roots(db, AI(session, None, utc_now)))),
    }


def check_journal(
    db: Connection, session: TaskSession, *, prefix: str = "", recover: bool = False
) -> dict[str, Any]:
    journal, _ = stores(session, prefix=prefix)
    with private_directory(journal.parent) as folder:
        item: dict[str, Any] = json.loads(read_audio(folder, journal.name))
    expected = journal_record(db, session)
    if type(item["revision"]) is not int:
        raise ValueError("Invalid revision")
    if (
        recover
        and item["id"] == expected["id"]
        and item["revision"] > expected["revision"]
    ):
        chat_policy.recover(db, AI(session, None, utc_now))
        return check_journal(db, session)
    if item != expected:
        raise ValueError("Check independent restrictions")
    for op, digest in db.execute(
        """SELECT operation,digest FROM graph_merges
        WHERE bot_id=%s AND owner_id=%s AND vault=%s AND expires>now()""",
        (*session[2:], str(session.vault)),
    ):
        graph_archive.read(session, op, digest, prefix=prefix)
    return item


def stamp(db: Connection, session: TaskSession) -> str:
    digest = sha256()
    for name in LEDGER:
        query = sql.SQL(
            "SELECT to_jsonb(t)::text AS row FROM {} t WHERE bot_id=%s AND owner_id=%s ORDER BY 1"
        ).format(sql.Identifier(name))
        digest.update(name.encode())
        for (data,) in db.execute(query, session[2:]):
            digest.update(data.encode())
    return digest.hexdigest()


def journal_hash(item: dict[str, Any]) -> str:
    return sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()


def publish(db: Connection, session: TaskSession, prior: str | None) -> None:
    """Replay only the committed handoff, even after a crash following rename."""
    expected = journal_record(db, session)
    journal, _ = stores(session)
    with private_directory(journal.parent) as folder:
        try:
            current = journal_hash(json.loads(read_audio(folder, journal.name)))
        except FileNotFoundError:
            if prior is not None:
                raise ValueError("Missing previous journal") from None
            store_audio(folder, journal.name, json.dumps(expected).encode())
        else:
            if current == journal_hash(expected):
                os.fsync(folder)
            elif current == prior:
                write_json(folder, journal.name, expected)
            else:
                raise ValueError("Unexpected journal")
    check_journal(db, session)


def transfer(
    previous: Connection,
    old: TaskSession,
    db: Connection,
    session: TaskSession,
    *,
    refresh: bool = False,
) -> str | None:
    if refresh:
        # A clean rollback leaves only the previous sender's accounting mirror.
        # Never discard a charge missing from the current authoritative ledger.
        attempts: dict[object, object] = dict(
            previous.execute("SELECT attempt,actual FROM ai_attempts")
        )
        for key, cost in db.execute("SELECT attempt,actual FROM ai_attempts"):
            if key not in attempts or (cost is not None and attempts[key] != cost):
                raise ValueError("Missing or changed expense")
    if (
        not refresh
        and db.execute(
            "SELECT 1 FROM ai_attempts UNION ALL SELECT 1 FROM ai_jobs UNION ALL SELECT 1 FROM telegram_captures LIMIT 1"
        ).fetchone()
    ):
        raise ValueError("Target already has a history")
    if not previous.execute(
        "SELECT 1 FROM ai_accounts WHERE bot_id=%s AND owner_id=%s", old[2:]
    ).fetchone():
        raise ValueError("No account")
    source = check_journal(previous, old, prefix="TEST_")
    prior = None
    if db.execute("SELECT 1 FROM chat_journal").fetchone():
        current = check_journal(db, session)
        prior = journal_hash(current)
        if any(not set(current[k]) <= set(source[k]) for k in ("blocked", "erased")):
            raise ValueError("Conflicting journal")
    else:
        journal, _ = stores(session)
        if (
            os.path.lexists(journal)
            or db.execute("SELECT 1 FROM chat_turns LIMIT 1").fetchone()
        ):
            raise ValueError("Unpaired destination journal")
        db.execute(
            "INSERT INTO chat_journal(bot_id,owner_id,id) VALUES(%s,%s,%s)",
            (*session[2:], uuid4()),
        )
    query: sql.Composable
    insert: sql.Composable
    for name in (*SETTINGS, "ai_jobs", "ai_attempts"):
        table = sql.Identifier(name)
        if name in SETTINGS:
            db.execute(
                sql.SQL("DELETE FROM {} WHERE bot_id=%s AND owner_id=%s").format(table),
                session[2:],
            )
        if name == "ai_jobs":
            # Never migrate answers, source IDs, work queues or retry tokens.
            query = sql.SQL("""SELECT to_jsonb(j)::text FROM (
                SELECT bot_id,owner_id,test,job,kind,archive_stage,blocked,
                    CASE WHEN state='review' THEN 'review' ELSE 'settled' END AS state
                FROM ai_jobs j WHERE bot_id=%s AND owner_id=%s AND EXISTS(
                    SELECT 1 FROM ai_attempts a WHERE (a.bot_id,a.owner_id,a.test,a.job)=(j.bot_id,j.owner_id,j.test,j.job))
                ) j""")
            insert = sql.SQL("""INSERT INTO ai_jobs(bot_id,owner_id,test,job,kind,archive_stage,blocked,state)
                SELECT bot_id,owner_id,test,job,kind,archive_stage,blocked,state FROM jsonb_populate_record(NULL::ai_jobs,%s)""")
        else:
            query = sql.SQL(
                "SELECT to_jsonb(t)::text FROM {} t WHERE bot_id=%s AND owner_id=%s"
            ).format(table)
            insert = sql.SQL(
                "INSERT INTO {} SELECT * FROM jsonb_populate_record(NULL::{},%s)"
            ).format(table, table)
        if refresh and name == "ai_jobs":
            insert += sql.SQL(
                " ON CONFLICT(bot_id,owner_id,test,job) DO UPDATE SET state=excluded.state,blocked=excluded.blocked"
            )
        if refresh and name == "ai_attempts":
            insert += sql.SQL(
                " ON CONFLICT(attempt) DO UPDATE SET actual=excluded.actual"
            )
        with db.cursor() as cursor:
            cursor.executemany(insert, previous.execute(query, old[2:]).fetchall())
    db.execute(
        "UPDATE chat_journal SET revision=revision+1,erased=%s::uuid[] WHERE bot_id=%s AND owner_id=%s",
        (source["erased"], *session[2:]),
    )
    return prior
