import re
from datetime import datetime, time
from typing import NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg
from psycopg.types.json import Jsonb

from second_brain.personal_time import PersonalClock, PARTS

from second_brain.tasks import DEFAULT_ZONE


class Preferences(NamedTuple):
    zone: str
    digest_time: time
    next_week: bool = False
    clock: PersonalClock = PersonalClock()


def initialize_preferences(db: psycopg.Connection[tuple[object, ...]]) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS task_preferences (
            bot_id bigint NOT NULL, owner_id bigint NOT NULL, message_id bigint NOT NULL,
            sent timestamptz NOT NULL, zone text NOT NULL, digest_time time NOT NULL,
            PRIMARY KEY(bot_id,owner_id,message_id)
        )
    """)
    db.execute(
        "ALTER TABLE task_preferences ADD COLUMN IF NOT EXISTS next_week boolean NOT NULL DEFAULT false, "
        "ADD COLUMN IF NOT EXISTS personal_clock jsonb NOT NULL DEFAULT '{}'"
    )


def read_preferences(
    db: psycopg.Connection[tuple[object, ...]],
    bot_id: int,
    owner_id: int,
    zone: str = DEFAULT_ZONE,
    at: datetime | None = None,
    message_id: int = 2**63 - 1,
) -> Preferences:
    row = db.execute(
        """SELECT zone,digest_time,next_week,personal_clock FROM task_preferences
        WHERE bot_id=%s AND owner_id=%s AND (sent,message_id)<=(coalesce(%s,'infinity'::timestamptz),%s)
        ORDER BY sent DESC,message_id DESC LIMIT 1""",
        (bot_id, owner_id, at, message_id),
    ).fetchone()
    return (
        Preferences(str(row[0]), row[1], bool(row[2]), PersonalClock(**row[3]))
        if row and isinstance(row[1], time) and isinstance(row[3],dict)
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
            current = read_preferences(db, bot_id, owner_id, zone, sent, message_id)
            name, moment, next_week, clock = current
            part = " ".join(fields[1:-1]).lower().replace("днем", "днём")
            if fields[1:] in (["неделя"], ["вторая"]):
                next_week = fields[1] == "неделя"
            elif part in PARTS or part == "часы":
                try:
                    clock = clock.change(part, fields[-1])
                except ValueError:
                    return "Проверьте диапазон от 1 до 11 или время ЧЧ:ММ. Примеры · /settings часы 1-7 и /settings утром 09:00"
            else:
                try:
                    if len(fields) == 2:
                        fields.append(name)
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
                """INSERT INTO task_preferences(bot_id,owner_id,message_id,sent,zone,digest_time,next_week,personal_clock)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (bot_id, owner_id, message_id, sent, name, moment, next_week, Jsonb(clock._asdict())),
            )
        current = read_preferences(db, bot_id, owner_id, zone)
    label = "Москва" if current.zone == DEFAULT_ZONE else current.zone
    rule = "на следующей календарной неделе" if current.next_week else "вторая по счёту"
    return f"Ежедневная сводка\n\n{current.digest_time:%H:%M} {label}\n\n{hint}\nСменить пояс · /settings ЧЧ:ММ пояс\n\n«В следующую пятницу» · {rule}\n/settings неделя — на следующей неделе\n/settings вторая — через неделю после ближайшей\n\n{current.clock.describe()}"
