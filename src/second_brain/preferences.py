import re
from datetime import datetime, time
from typing import NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg

from second_brain.tasks import DEFAULT_ZONE


class Preferences(NamedTuple):
    zone: str
    digest_time: time


def initialize_preferences(db: psycopg.Connection[tuple[object, ...]]) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS task_preferences (
            bot_id bigint NOT NULL, owner_id bigint NOT NULL, message_id bigint NOT NULL,
            sent timestamptz NOT NULL, zone text NOT NULL, digest_time time NOT NULL,
            PRIMARY KEY(bot_id,owner_id,message_id)
        )
    """)


def read_preferences(
    db: psycopg.Connection[tuple[object, ...]],
    bot_id: int,
    owner_id: int,
    zone: str = DEFAULT_ZONE,
    at: datetime | None = None,
) -> Preferences:
    row = db.execute(
        """SELECT zone,digest_time FROM task_preferences
        WHERE bot_id=%s AND owner_id=%s AND sent<=coalesce(%s,'infinity'::timestamptz)
        ORDER BY sent DESC,message_id DESC LIMIT 1""",
        (bot_id, owner_id, at),
    ).fetchone()
    return (
        Preferences(str(row[0]), row[1])
        if row and isinstance(row[1], time)
        else Preferences(zone, time(10))
    )


def preferences(
    database: str, bot_id: int, owner_id: int, zone: str = DEFAULT_ZONE
) -> Preferences:
    with psycopg.connect(database) as db:
        return read_preferences(db, bot_id, owner_id, zone)


def settings(
    database: str,
    bot_id: int,
    owner_id: int,
    zone: str,
    message_id: int,
    sent: datetime,
    text: str,
) -> str:
    fields = text.split()
    hint = "Изменить время · /settings 10:00"
    with psycopg.connect(database) as db:
        if len(fields) > 1:
            try:
                if len(fields) == 2:
                    fields.append(read_preferences(db, bot_id, owner_id, zone).zone)
                _, hour, name = fields
                if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", hour) or not re.fullmatch(
                    r"[A-Za-z0-9_+/-]{1,100}", name
                ):
                    raise ValueError
                moment = time.fromisoformat(hour)
                ZoneInfo(name)
            except (ValueError, ZoneInfoNotFoundError, OSError):
                return f"Проверьте время и имя часового пояса. {hint}"
            db.execute(
                """INSERT INTO task_preferences(bot_id,owner_id,message_id,sent,zone,digest_time)
                VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (bot_id, owner_id, message_id, sent, name, moment),
            )
        current = read_preferences(db, bot_id, owner_id, zone)
    label = "Москва" if current.zone == DEFAULT_ZONE else current.zone
    return f"Ежедневная сводка\n\n{current.digest_time:%H:%M} {label}\n\n{hint}\nСменить пояс · /settings ЧЧ:ММ пояс"
