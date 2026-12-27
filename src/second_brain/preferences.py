import re
from datetime import datetime, time
from typing import NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg
from psycopg.types.json import Jsonb

from second_brain.personal_time import PARTS, PersonalClock
from second_brain.reminder_rules import DEFAULTS, parts, relative_rule
from second_brain.series import POLICIES
from second_brain.tasks import DEFAULT_ZONE

MISSED = {"продолжить": "skip", "один": "one", "все": "all", "спросить": None}


class Preferences(NamedTuple):
    zone: str
    digest_time: time
    next_week: bool = False
    clock: PersonalClock = PersonalClock()
    missed_policy: str | None = None


def initialize_preferences(db: psycopg.Connection[tuple[object, ...]]) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS voice_preferences (
            bot_id bigint NOT NULL, owner_id bigint NOT NULL, message_id bigint NOT NULL,
            sent timestamptz NOT NULL, retention text NOT NULL,
            PRIMARY KEY(bot_id,owner_id,message_id)
        )
    """)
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
        "ALTER TABLE task_preferences ADD COLUMN IF NOT EXISTS next_week boolean NOT NULL DEFAULT false, "
        "ADD COLUMN IF NOT EXISTS personal_clock jsonb NOT NULL DEFAULT '{}', ADD COLUMN IF NOT EXISTS missed_policy text"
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
        """SELECT zone,digest_time,next_week,personal_clock,missed_policy FROM task_preferences
        WHERE bot_id=%s AND owner_id=%s AND (sent,message_id)<=(coalesce(%s,'infinity'::timestamptz),%s)
        ORDER BY sent DESC,message_id DESC LIMIT 1""",
        (bot_id, owner_id, at, message_id),
    ).fetchone()
    return (
        Preferences(
            str(row[0]),
            row[1],
            bool(row[2]),
            PersonalClock(**row[3]),
            str(row[4]) if row[4] else None,
        )
        if row and isinstance(row[1], time) and isinstance(row[3], dict)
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
        if fields[1:2] == ["голос"]:
            options = ("заметки", "всегда", "никогда")
            if len(fields) == 3 and fields[2].lower() in options:
                db.execute(
                    """INSERT INTO voice_preferences VALUES (%s,%s,%s,%s,%s)
                  ON CONFLICT DO NOTHING""",
                    (bot_id, owner_id, message_id, sent, fields[2].lower()),
                )
            retention = voice_retention(db, bot_id, owner_id, sent, message_id)
            return (
                f"Сохранять оригиналы · {retention}\nДля новых сообщений · /settings голос "
                + " | ".join(options)
            )
        if fields[1:2] == ["напоминания"]:
            return reminder_settings(
                db, bot_id, owner_id, message_id, sent, " ".join(fields[2:]).lower()
            )
        if len(fields) > 1:
            current = read_preferences(db, bot_id, owner_id, zone, sent, message_id)
            name, moment, next_week, clock, missed = current
            part = " ".join(fields[1:-1]).lower().replace("днем", "днём")
            if fields[1] == "пропуски":
                if len(fields) != 3 or fields[2] not in MISSED:
                    return "Для новых серий · /settings пропуски " + " | ".join(MISSED)
                missed = MISSED[fields[2]]
            elif fields[1:] in (["неделя"], ["вторая"]):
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
                """INSERT INTO task_preferences(bot_id,owner_id,message_id,sent,zone,digest_time,next_week,personal_clock,missed_policy)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (
                    bot_id,
                    owner_id,
                    message_id,
                    sent,
                    name,
                    moment,
                    next_week,
                    Jsonb(clock._asdict()),
                    missed,
                ),
            )
        current = read_preferences(db, bot_id, owner_id, zone)
    label = "Москва" if current.zone == DEFAULT_ZONE else current.zone
    rule = "на следующей календарной неделе" if current.next_week else "вторая по счёту"
    return f"Ежедневная сводка\n\n{current.digest_time:%H:%M} {label}\n\n{hint}\nСменить пояс · /settings ЧЧ:ММ пояс\nНастроить напоминания · /settings напоминания\nОригиналы голоса · /settings голос\n\n«В следующую пятницу» · {rule}\n/settings неделя — на следующей неделе\n/settings вторая — через неделю после ближайшей\n\nДля новых серий · {POLICIES.get(current.missed_policy or '', 'Спрашивать')}\n/settings пропуски {' | '.join(MISSED)}\n\n{current.clock.describe()}"


def reminder_preferences(
    db: psycopg.Connection[tuple[object, ...]],
    bot_id: int,
    owner_id: int,
    at: datetime,
    message_id: int,
) -> dict[str, list[str]]:
    clock = read_preferences(db, bot_id, owner_id, at=at, message_id=message_id).clock
    rules = DEFAULTS.copy()
    rules["день рождения"] = ["prior_digest", "on_day " + clock.part("утром")]
    for category, values in db.execute(
        """
        SELECT DISTINCT ON (category) category,rules FROM reminder_preferences
        WHERE bot_id=%s AND owner_id=%s AND (sent,message_id)<=(%s,%s)
        ORDER BY category,sent DESC,message_id DESC""",
        (bot_id, owner_id, at, message_id),
    ):
        if (
            isinstance(category, str)
            and isinstance(values, list)
            and values != ["default"]
        ):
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
            rules = ["default"]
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
        if rule.startswith("days_before "):
            return f"за {rule.split()[1]} дн."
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


def voice_retention(
    db: psycopg.Connection[tuple[object, ...]],
    bot_id: int,
    owner_id: int,
    sent: datetime,
    message_id: int,
) -> str:
    row = db.execute(
        """SELECT retention FROM voice_preferences WHERE bot_id=%s AND owner_id=%s AND (sent,message_id)<=(%s,%s)
    ORDER BY sent DESC,message_id DESC LIMIT 1""",
        (bot_id, owner_id, sent, message_id),
    ).fetchone()
    return str(row[0]) if row else "заметки"
