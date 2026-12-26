from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import NamedTuple
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg
from aiogram.types import InlineKeyboardMarkup

from second_brain.occurrences import OccurrenceKey, selected
from second_brain.preferences import read_preferences
from second_brain.series import exception_map
from second_brain.task_files import documents
from second_brain.task_lists import local_due, task_label
from second_brain.task_versions import Connection, Head, TaskKey, head, snapshot
from second_brain.task_write import changed, combine, replace_document
from second_brain.tasks import (
    InvalidTask,
    Task,
    parse_task,
    read_task,
    schedule,
    task_title,
)


class Notice(NamedTuple):
    text: str
    markup: InlineKeyboardMarkup
    key: TaskKey
    fingerprint: str


LINKED = {
    "status",
    "completed_at",
    "due",
    "due_kind",
    "event_end",
    "timezone",
    "reminders",
    "snoozed_until",
    "snoozed_from",
}
SERIES_FIELDS = {
    "series_id",
    "repeat",
    "weekdays",
    "missing_date",
    "month_day",
    "series_history",
    "interval_hours",
    "interval_days",
    "pauses",
    "until",
    "missed_policy",
}


def schedule_fields(task: Task, linked: set[str]) -> tuple[object, ...]:
    return task.schedule, {
        k: v
        for k, v in task.properties.items()
        if k in linked - {"due", "timezone", "reminders", "snoozed_until"}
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

    def exception_changes(
        self,
    ) -> dict[str, tuple[dict[str, str], dict[str, str], dict[str, str]]]:
        before, left, right = (exception_map(task.properties) for task in self)
        return {
            key: (before.get(key, {}), left.get(key, {}), right.get(key, {}))
            for key in sorted(before.keys() | left.keys() | right.keys())
        }

    def disputed_dates(self) -> list[str]:
        return [
            key
            for key, (before, left, right) in self.exception_changes().items()
            if left != before and right != before and left != right
        ]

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

        linked = LINKED
        if any("series_id" in task.properties for task in self):
            linked = linked | SERIES_FIELDS
        take_plan = use_local(*(schedule_fields(task, linked) for task in self))
        take_body = use_local(base.text, local.text, incoming.text)
        missing = object()
        names = local.properties.keys() | incoming.properties.keys()
        fields = set()
        entries: list[str] = []
        patch = False
        for key, (before, server, remote) in self.exception_changes().items():
            use_server = use_local(before, server, remote)
            patch |= use_server
            selected = server if use_server else remote
            entries.extend(
                f"{key} {kind} {value}".rstrip() for kind, value in selected.items()
            )
        for name in names - {"exceptions"}:
            left = local.properties.get(name, missing)
            right = incoming.properties.get(name, missing)
            if left == right:
                continue
            if (
                take_plan
                if name in linked
                else use_local(base.properties.get(name, missing), left, right)
            ):
                fields.add(name)
        if disputed and not choice:
            return None
        result = combine(
            incoming, local, fields, local.text if take_body else incoming.text
        )
        return changed(result, {"exceptions": entries}) if patch else result


def versions(
    db: Connection, key: TaskKey, current: Head, incoming: Task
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


def notice(
    db: Connection,
    key: TaskKey,
    pair: Versions,
    *,
    warning_at: datetime | None = None,
    occurrence: str = "",
) -> Notice:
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
        if warning_at:
            task = selected(task, occurrence, warning_at)
            due = local_due(task, warning_at)
            label = "Без срока"
            if due:
                label = due.strftime(
                    "%d.%m.%Y %H:%M" if isinstance(due, datetime) else "%d.%m.%Y"
                )
            state = (
                ""
                if task.status == "active"
                else task.card().partition("\n")[0] + " · "
            )
            return f"{state}{task_label(task, warning_at, label)}\n{task_title(task)[:280]}"
        names = pair.server.properties.keys() | pair.incoming.properties.keys()
        extra = ", ".join(
            f"{name} — {task.properties.get(name, 'удалено')}"
            for name in sorted(names - {"due", "timezone", "status"})
            if pair.server.properties.get(name) != pair.incoming.properties.get(name)
        )
        state = "Задача активна\n" if task.status == "active" else ""
        return f"{state}{task.card()[:1150]}\n{extra[:600]}".rstrip()

    text = (
        "⚠️ Конфликт правок\nВыберите версию.\n\n"
        f"Telegram\n{summary(pair.server)}\n\n"
        f"Obsidian\n{summary(pair.incoming)}"
    )
    if warning_at is None:
        text += f"\n\nСнимки /sync {key[2]}"
    return Notice(text, buttons, key, pair.fingerprint)


def conflict_notice(
    db: Connection,
    vault: Path,
    key: TaskKey,
    version: str,
    *,
    warning_at: datetime | None = None,
    occurrence: str = "",
) -> Notice | None:
    current = head(db, key)
    if current and current.conflict == version:
        for doc in documents(vault):
            if doc.task and doc.task.id == key[2]:
                pair = versions(db, key, current, doc.task)
                if pair and pair.fingerprint == version:
                    return notice(
                        db, key, pair, warning_at=warning_at, occurrence=occurrence
                    )
    return None


def record_prompt_rejection(database: str, prompt: Notice, retry_at: datetime) -> None:
    with psycopg.connect(database) as db:
        db.execute(
            """UPDATE task_heads SET prompt_retry=%s WHERE bot_id=%s AND owner_id=%s AND task_id=%s AND conflict=%s""",
            (retry_at, *prompt.key, prompt.fingerprint),
        )


def repeat_choice(
    database: str, vault: Path, bot_id: int, owner_id: int, text: str
) -> Notice | None:
    parts = text.split()
    if len(parts) != 2:
        return None
    try:
        key = (bot_id, owner_id, UUID(parts[1]))
    except ValueError:
        return None
    with psycopg.connect(database) as db:
        current = head(db, key)
        if current and current.conflict and current.conflict.startswith("choice:"):
            return conflict_notice(db, vault, key, current.conflict)
    return None


def dispute(
    db: Connection, key: TaskKey, pair: Versions, now: datetime
) -> Notice | None:
    db.execute(
        """UPDATE task_heads SET conflict=%s,prompt_retry=NULL
        WHERE bot_id=%s AND owner_id=%s AND task_id=%s""",
        (pair.fingerprint, *key),
    )
    prefs = read_preferences(db, *key[:2], at=now)
    disputed = pair.disputed_dates()
    deadlines: dict[str, list[datetime]] = {}
    for task in (pair.server, pair.incoming):
        for original in disputed or [""]:
            occurrence = ""
            due = task.schedule.due
            if original:
                occurrence = str(
                    OccurrenceKey(
                        UUID(str(task.properties["series_id"])),
                        task.schedule.zone,
                        original,
                    )
                )
                move = (
                    exception_map(task.properties)
                    .get(original, {})
                    .get("moved", original)
                )
                due = schedule({"due": move, "timezone": task.schedule.zone}).due
            if due is not None:
                deadlines.setdefault(occurrence, []).append(
                    due
                    if isinstance(due, datetime)
                    else datetime.combine(due, prefs.digest_time, ZoneInfo(prefs.zone))
                )
    db.execute(
        """DELETE FROM task_signals WHERE bot_id=%s AND owner_id=%s
        AND task_id=%s AND state='pending' AND (kind='conflict' OR %s OR occurrence=ANY(%s))""",
        (*key, not disputed, list(deadlines)),
    )
    db.execute(
        """DELETE FROM task_calendars WHERE bot_id=%s AND owner_id=%s
        AND task_id=%s""",
        key,
    )
    late = False
    for occurrence, dates in deadlines.items():
        earliest = min(dates)
        db.execute(
            """INSERT INTO task_signals(bot_id,owner_id,task_id,kind,at,path,version,deferred,occurrence)
        VALUES (%s,%s,%s,'conflict',%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (
                *key,
                earliest,
                str(pair.incoming.path),
                pair.fingerprint,
                earliest < now,
                occurrence,
            ),
        )
        late |= earliest <= now
    return None if late else notice(db, key, pair)
