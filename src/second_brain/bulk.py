"""One PostgreSQL transaction assigns a material to at most one capture period."""

from datetime import UTC, datetime, time, timedelta
from typing import NamedTuple
from uuid import UUID
from zoneinfo import ZoneInfo

from second_brain.preferences import read_preferences
from second_brain.privacy import privacy_mode
from second_brain.task_versions import Connection

type Owner = tuple[int, int]
IDLE = timedelta(minutes=10)


def initialize_bulk(db: Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS capture_periods (
            period bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            bot_id bigint NOT NULL, owner_id bigint NOT NULL, deadline timestamptz NOT NULL,
            quiet_time time, zone text, closed boolean NOT NULL DEFAULT false
        )
    """)
    db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS open_capture_period
        ON capture_periods(bot_id,owner_id,(quiet_time IS NULL)) WHERE NOT closed
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS capture_controls (
            bot_id bigint NOT NULL, owner_id bigint NOT NULL, message_id bigint NOT NULL,
            PRIMARY KEY(bot_id,owner_id,message_id)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS capture_reports (
            period bigint REFERENCES capture_periods,private boolean NOT NULL,
            delivery text NOT NULL DEFAULT 'ready',attempt integer NOT NULL DEFAULT 0, PRIMARY KEY(period,private)
        )
    """)
    db.execute("""
        ALTER TABLE capture_reports ADD COLUMN IF NOT EXISTS knowledge_message bigint,
        ADD COLUMN IF NOT EXISTS knowledge_text text;
        ALTER TABLE article_jobs ADD COLUMN IF NOT EXISTS period bigint REFERENCES capture_periods,
        ADD COLUMN IF NOT EXISTS received_at timestamptz,
        ADD COLUMN IF NOT EXISTS warning boolean NOT NULL DEFAULT false,
        ADD COLUMN IF NOT EXISTS bookmark boolean NOT NULL DEFAULT false
    """)


class Period(NamedTuple):
    identifier: int
    quiet: time | None
    zone: str | None


def schedule_daily(
    db: Connection, owner: Owner, now: datetime, slot: time, zone: str
) -> None:
    local = now.astimezone(ZoneInfo(zone))
    due = datetime.combine(local.date(), slot, local.tzinfo)
    if due.astimezone(UTC) <= now.astimezone(UTC):
        due += timedelta(days=1)
    db.execute(
        """INSERT INTO capture_periods(bot_id,owner_id,deadline,quiet_time,zone)
        VALUES(%s,%s,%s,%s,%s)
        ON CONFLICT (bot_id,owner_id,(quiet_time IS NULL)) WHERE NOT closed
        DO UPDATE SET deadline=EXCLUDED.deadline, quiet_time=EXCLUDED.quiet_time, zone=EXCLUDED.zone""",
        (*owner, due, slot, zone),
    )


def close(db: Connection, period: int, now: datetime | None = None) -> None:
    db.execute(
        "UPDATE capture_periods SET closed=true,deadline=COALESCE(%s,deadline) WHERE period=%s",
        (now, period),
    )
    db.execute(
        """INSERT INTO capture_reports(period,private)
        SELECT DISTINCT period,private FROM article_jobs JOIN telegram_captures USING(note_id) WHERE period=%s""",
        (period,),
    )


def expire(db: Connection, owner: Owner, now: datetime) -> None:
    for period, slot, zone, due in db.execute(
        """SELECT period,quiet_time,zone,deadline<=%s FROM capture_periods
        WHERE bot_id=%s AND owner_id=%s AND NOT closed AND
        (deadline<=%s OR zone<>(SELECT zone FROM task_preferences WHERE bot_id=%s AND owner_id=%s
                               ORDER BY sent DESC,message_id DESC LIMIT 1))
        FOR UPDATE""",
        (now, *owner, now, *owner),
    ):
        if due:
            close(db, period)
        if slot:
            schedule_daily(
                db, owner, now, slot, read_preferences(db, *owner, zone).zone
            )


def current(db: Connection, owner: Owner, now: datetime) -> list[Period]:
    privacy_mode(db, *owner)
    expire(db, owner, now)
    return [
        Period(*row)
        for row in db.execute(
            """SELECT period,quiet_time,zone FROM capture_periods WHERE bot_id=%s AND owner_id=%s
           AND NOT closed ORDER BY quiet_time NULLS FIRST FOR UPDATE""",
            owner,
        )
    ]


def assign(db: Connection, identifier: UUID, now: datetime) -> bool:
    row = db.execute(
        "SELECT bot_id,chat_id FROM telegram_captures WHERE note_id=%s", (identifier,)
    ).fetchone()
    assert row
    periods = current(db, (row[0], row[1]), now)
    if not periods:
        return False
    period = periods[0]
    if not period.quiet:
        db.execute(
            "UPDATE capture_periods SET deadline=%s WHERE period=%s",
            (now + IDLE, period.identifier),
        )
    db.execute(
        "UPDATE article_jobs SET period=%s,accepted=true,received_at=%s WHERE note_id=%s",
        (period.identifier, now, identifier),
    )
    return True


def grouped(db: Connection, identifier: UUID) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM article_jobs WHERE note_id=%s AND period IS NOT NULL",
            (identifier,),
        ).fetchone()
        is not None
    )


def routine_success(db: Connection, identifier: UUID) -> bool:
    """Only plain successful saves can skip their individual notification."""
    row = db.execute(
        """SELECT path,partial,scope,choice,warning,state FROM article_jobs
        LEFT JOIN source_matches USING(note_id) WHERE note_id=%s""",
        (identifier,),
    ).fetchone()
    assert row
    path, partial, scope, choice, warning, state = row
    if partial or warning or state == "pending":
        return False
    if state in ("matched", "updated"):
        return True
    return bool(path and not (scope == "forward" and choice))
