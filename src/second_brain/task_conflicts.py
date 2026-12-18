from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import NamedTuple
from zoneinfo import ZoneInfo

from aiogram.types import InlineKeyboardMarkup

from second_brain.preferences import read_preferences
from second_brain.task_files import documents
from second_brain.task_versions import Connection, Head, Key, head, snapshot
from second_brain.task_write import combine, replace_document
from second_brain.tasks import InvalidTask, Task, parse_task, read_task


class Notice(NamedTuple):
    text: str
    markup: InlineKeyboardMarkup


LINKED = {
    "status",
    "completed_at",
    "due",
    "timezone",
    "reminders",
    "snoozed_until",
    "snoozed_from",
    "series_id",
    "repeat",
    "weekdays",
    "series_history",
    "missed_policy",
    "exceptions",
}


def plan(task: Task) -> tuple[object, ...]:
    return task.schedule, {
        k: v
        for k, v in task.properties.items()
        if k in LINKED - {"due", "timezone", "reminders", "snoozed_until"}
    }


class Versions(NamedTuple):
    base: Task
    server: Task
    incoming: Task

    @property
    def fingerprint(self) -> str:
        data = (
            self.base.version
            + self.server.version
            + self.incoming.version
            + str(self.incoming.path)
        )
        return "choice:" + sha256(data.encode()).hexdigest()

    def merge(self, choice: str | None = None) -> Task | None:
        base, local, incoming = self
        disputed = False

        def use_local(original: object, left: object, right: object) -> bool:
            nonlocal disputed
            if left == right or left == original:
                return False
            if right == original:
                return True
            disputed = True
            return choice == "telegram"

        take_plan = use_local(plan(base), plan(local), plan(incoming))
        take_body = use_local(base.text, local.text, incoming.text)
        missing = object()
        names = local.properties.keys() | incoming.properties.keys()
        fields = set()
        for name in names:
            left = local.properties.get(name, missing)
            right = incoming.properties.get(name, missing)
            if left == right:
                continue
            if (
                take_plan
                if name in LINKED
                else use_local(base.properties.get(name, missing), left, right)
            ):
                fields.add(name)
        if disputed and not choice:
            return None
        return combine(
            incoming, local, fields, local.text if take_body else incoming.text
        )


def versions(
    db: Connection, key: Key, current: Head, incoming: Task
) -> Versions | None:
    base = snapshot(db, key, current.common)
    local = snapshot(db, key, current.version)
    if not base or not local:
        return None
    return Versions(
        parse_task(incoming.path, base), parse_task(incoming.path, local), incoming
    )


def publish(
    vault: Path, incoming: Task, updated: Task, *, explicit: bool = False
) -> None:
    if not any(doc.task == incoming for doc in documents(vault)):
        raise InvalidTask("Ambiguous document")
    if explicit or updated.raw != incoming.raw:
        replace_document(vault, incoming.path, incoming.raw, updated.raw)
    if read_task(vault, incoming.path) != updated:
        raise InvalidTask("Task changed")


def notice(db: Connection, key: Key, pair: Versions) -> Notice:
    from second_brain.task_actions import action_buttons

    buttons = action_buttons(
        db,
        *key[:2],
        pair.incoming,
        [
            (f"telegram:{pair.fingerprint}", "Оставить Telegram"),
            (f"obsidian:{pair.fingerprint}", "Оставить Obsidian"),
        ],
    )

    def summary(task: Task) -> str:
        names = pair.server.properties.keys() | pair.incoming.properties.keys()
        extra = ", ".join(
            f"{name} — {task.properties.get(name, 'удалено')}"
            for name in sorted(names - {"due", "timezone", "status"})
            if pair.server.properties.get(name) != pair.incoming.properties.get(name)
        )
        return f"{task.card()[:1150]}\n{extra[:600]}"

    text = (
        "Конфликт правок. Выберите спорные значения.\n"
        f"Telegram — {summary(pair.server)}\n"
        f"Obsidian — {summary(pair.incoming)}\n"
        f"Снимки /sync {key[2]}"
    )
    return Notice(text, buttons)


def conflict_notice(
    db: Connection, vault: Path, key: Key, version: str
) -> Notice | None:
    current = head(db, key)
    if current and current.conflict == version:
        for doc in documents(vault):
            if doc.task and doc.task.id == key[2]:
                pair = versions(db, key, current, doc.task)
                if pair and pair.fingerprint == version:
                    return notice(db, key, pair)
    return None


def dispute(db: Connection, key: Key, pair: Versions, now: datetime) -> Notice | None:
    db.execute(
        """UPDATE task_heads SET conflict=%s
        WHERE bot_id=%s AND owner_id=%s AND task_id=%s""",
        (pair.fingerprint, *key),
    )
    db.execute(
        """DELETE FROM task_signals WHERE bot_id=%s AND owner_id=%s
        AND task_id=%s AND state='pending'""",
        key,
    )
    db.execute(
        """DELETE FROM task_calendars WHERE bot_id=%s AND owner_id=%s
        AND task_id=%s""",
        key,
    )
    prefs = read_preferences(db, *key[:2], at=now)
    dates = []
    for task in (pair.server, pair.incoming):
        due = task.schedule.due
        if due is not None:
            dates.append(
                due
                if isinstance(due, datetime)
                else datetime.combine(due, prefs.digest_time, ZoneInfo(prefs.zone))
            )
    if dates:
        earliest = min(dates)
        db.execute(
            """INSERT INTO task_signals(bot_id,owner_id,task_id,kind,at,path,version,deferred)
        VALUES (%s,%s,%s,'conflict',%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (*key, earliest, str(pair.incoming.path), pair.fingerprint, earliest < now),
        )
        if earliest <= now:
            return None
    return notice(db, key, pair)
