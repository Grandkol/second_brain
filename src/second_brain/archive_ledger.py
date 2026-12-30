"""Carry only owner settings, restrictions and accounting records across databases."""

import json
from hashlib import sha256
from pathlib import Path
from typing import Any

from psycopg import sql

from second_brain import chat_policy, graph_archive
from second_brain.ai import AI
from second_brain.task_versions import Connection, TaskSession
from second_brain.tasks import utc_now
from second_brain.vault import private_directory, read_audio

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


def check_journal(
    db: Connection, session: TaskSession, *, prefix: str = "", recover: bool = False
) -> dict[str, Any]:
    journal, _ = stores(session, prefix=prefix)
    with private_directory(journal.parent) as folder:
        item: dict[str, Any] = json.loads(read_audio(folder, journal.name))
    row = db.execute(
        """SELECT id,revision,erased FROM chat_journal
        WHERE bot_id=%s AND owner_id=%s AND trusted""",
        session[2:],
    ).fetchone()
    if (
        recover
        and row
        and item["id"] == str(row[0])
        and type(item["revision"]) is int
        and item["revision"] > row[1]
    ):
        chat_policy.recover(db, AI(session, None, utc_now))
        return check_journal(db, session)
    if not row or item != {
        "id": str(row[0]),
        "revision": row[1],
        "erased": sorted(map(str, row[2])),
        "blocked": sorted(map(str, chat_policy.roots(db, AI(session, None, utc_now)))),
    }:
        raise ValueError("Check independent restrictions")
    for op, digest in db.execute(
        """SELECT operation,digest FROM graph_merges
        WHERE bot_id=%s AND owner_id=%s AND vault=%s AND expires>now()""",
        (*session[2:], str(session.vault)),
    ):
        graph_archive.read(session, op, digest, prefix=prefix)
    return item


def stamp(db: Connection, session: TaskSession, *, prefix: str = "") -> str:
    check_journal(db, session, prefix=prefix)
    digest = sha256()
    for name in LEDGER:
        query = sql.SQL(
            "SELECT to_jsonb(t)::text AS row FROM {} t WHERE bot_id=%s AND owner_id=%s ORDER BY 1"
        ).format(sql.Identifier(name))
        digest.update(name.encode())
        for (data,) in db.execute(query, session[2:]):
            digest.update(data.encode())
    return digest.hexdigest()


def transfer(
    previous: Connection,
    old: TaskSession,
    db: Connection,
    session: TaskSession,
    *,
    refresh: bool = False,
) -> None:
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
    ai = AI(session, None, utc_now)
    if db.execute("SELECT 1 FROM chat_journal").fetchone():
        current = check_journal(db, session)
        if any(not set(current[k]) <= set(source[k]) for k in ("blocked", "erased")):
            raise ValueError("Conflicting journal")
    else:
        chat_policy.recover(db, ai)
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
        "UPDATE chat_journal SET erased=%s::uuid[] WHERE bot_id=%s AND owner_id=%s",
        (source["erased"], *session[2:]),
    )
    chat_policy.save(db, ai)
    check_journal(db, session)
