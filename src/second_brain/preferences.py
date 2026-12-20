import re
from datetime import datetime, time
from typing import NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg

from second_brain.reminder_rules import DEFAULTS, parts, relative_rule
from second_brain.tasks import DEFAULT_ZONE


class Preferences(NamedTuple):
    zone: str
    digest_time: time
    next_week: bool = False


def initialize_preferences(db: psycopg.Connection[tuple[object, ...]]) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS reminder_preferences (
            bot_id bigint NOT NULL, owner_id bigint NOT NULL, message_id bigint NOT NULL,
            sent timestamptz NOT NULL, category text NOT NULL, rules text[] NOT NULL,
            PRIMARY KEY(bot_id,owner_id,message_id)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS task_preferences (
            bot_id bigint NOT NULL, owner_id bigint NOT NULL, message_id bigint NOT NULL,
            sent timestamptz NOT NULL, zone text NOT NULL, digest_time time NOT NULL,
            PRIMARY KEY(bot_id,owner_id,message_id)
        )
    """)
    db.execute(
        "ALTER TABLE task_preferences ADD COLUMN IF NOT EXISTS next_week boolean NOT NULL DEFAULT false"
    )


def read_preferences(
    db: psycopg.Connection[tuple[object, ...]],
    bot_id: int,
    owner_id: int,
    zone: str = DEFAULT_ZONE,
    at: datetime | None = None,
) -> Preferences:
    row = db.execute(
        """SELECT zone,digest_time,next_week FROM task_preferences
        WHERE bot_id=%s AND owner_id=%s AND sent<=coalesce(%s,'infinity'::timestamptz)
        ORDER BY sent DESC,message_id DESC LIMIT 1""",
        (bot_id, owner_id, at),
    ).fetchone()
    return (
        Preferences(str(row[0]), row[1], bool(row[2]))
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
        if fields[1:2] == ["напоминания"]:
            return reminder_settings(
                db, bot_id, owner_id, message_id, sent, " ".join(fields[2:]).lower()
            )
        if len(fields) > 1:
            current = read_preferences(db, bot_id, owner_id, zone, sent)
            name, moment, next_week = current
            if fields[1:] in (["неделя"], ["вторая"]):
                next_week = fields[1] == "неделя"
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
                """INSERT INTO task_preferences(bot_id,owner_id,message_id,sent,zone,digest_time,next_week)
                VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (bot_id, owner_id, message_id, sent, name, moment, next_week),
            )
        current = read_preferences(db, bot_id, owner_id, zone)
    label = "Москва" if current.zone == DEFAULT_ZONE else current.zone
    rule = "на следующей календарной неделе" if current.next_week else "вторая по счёту"
    return f"Ежедневная сводка\n\n{current.digest_time:%H:%M} {label}\n\n{hint}\nСменить пояс · /settings ЧЧ:ММ пояс\nНастроить напоминания · /settings напоминания\n\n«В следующую пятницу» · {rule}\n/settings неделя — на следующей неделе\n/settings вторая — через неделю после ближайшей"


def reminder_preferences(
    db: psycopg.Connection[tuple[object, ...]],
    bot_id: int,
    owner_id: int,
    at: datetime,
    message_id: int,
) -> dict[str, list[str]]:
    rules = DEFAULTS.copy()
    for category, values in db.execute(
        """
        SELECT DISTINCT ON (category) category,rules FROM reminder_preferences
        WHERE bot_id=%s AND owner_id=%s AND (sent,message_id)<=(%s,%s)
        ORDER BY category,sent DESC,message_id DESC""",
        (bot_id, owner_id, at, message_id),
    ):
        if isinstance(category, str) and isinstance(values, list):
            rules[category] = values
    return rules


def reminder_settings(
    db: psycopg.Connection[tuple[object, ...]],
    bot_id: int,
    owner_id: int,
    message_id: int,
    sent: datetime,
    text: str,
) -> str:
    hint = "Пример · /settings напоминания встреча за 30 минут и в срок\nВместо списка можно написать «отключить» или «сбросить»."
    if text:
        category = next((key for key in DEFAULTS if text.startswith(key + " ")), None)
        if not category:
            return f"Укажите категорию и правило. {hint}"
        value = text[len(category) :].strip()
        rules = []
        if value == "сбросить":
            rules = DEFAULTS[category]
        elif value != "отключить":
            try:
                for part in parts(value):
                    rule = relative_rule(part)
                    if not rule:
                        raise ValueError
                    if rule not in rules:
                        rules.append(rule)
            except ValueError:
                return f"Проверьте правило. {hint}"
        db.execute(
            """INSERT INTO reminder_preferences (bot_id,owner_id,message_id,sent,category,rules)
            VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (bot_id, owner_id, message_id, sent, category, rules),
        )
    current = reminder_preferences(db, bot_id, owner_id, sent, message_id)

    def label(rule: str) -> str:
        if rule.startswith("before "):
            return f"за {rule.split()[1]} мин"
        if rule.startswith("on_day "):
            return "в день срока в " + rule.split()[1]
        return {"due": "в срок", "prior_digest": "накануне", "digest": "в день срока"}[
            rule
        ]

    lines = ["Напоминания для новых задач"]
    for key, items in current.items():
        lines.append(
            key.capitalize() + " · " + (", ".join(map(label, items)) or "отключены")
        )
    return "\n".join([*lines, "", hint])
