from datetime import UTC, datetime, timedelta
from typing import NamedTuple
from uuid import UUID, uuid4

import psycopg
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from second_brain.occurrences import occurrences
from second_brain.task_lists import active_tasks
from second_brain.task_versions import Connection, TaskSession
from second_brain.tasks import Task, duration


class MovedEvent(NamedTuple):
    task: Task
    peer: Task | None


class EventNotice(NamedTuple):
    text: str
    markup: InlineKeyboardMarkup | None = None


def overlap(first: Task, second: Task) -> timedelta:
    a, b = first.schedule, second.schedule
    if not (
        a.event_end
        and b.event_end
        and isinstance(a.due, datetime)
        and isinstance(b.due, datetime)
    ):
        return timedelta()
    return min(a.event_end, b.event_end).astimezone(UTC) - max(a.due, b.due).astimezone(
        UTC
    )


def pair_buttons(
    db: Connection, owner: tuple[int, int], actions: list[tuple[str, str, Task, Task]]
) -> InlineKeyboardMarkup:
    group = uuid4()
    rows = []
    for action, label, task, peer in actions:
        token = uuid4()
        db.execute(
            """INSERT INTO task_actions
        (token,bot_id,owner_id,task_id,path,version,action,decision,peer_id,peer_version,occurrence,peer_occurrence)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                token,
                *owner,
                task.id,
                str(task.path),
                task.version,
                action,
                group,
                peer.id,
                peer.version,
                task.occurrence,
                peer.occurrence,
            ),
        )
        rows.append(
            [InlineKeyboardButton(text=label, callback_data=f"act:{token.hex}")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def event_notices(
    session: TaskSession, changed: set[UUID], now: datetime
) -> list[EventNotice]:
    database, vault, bot_id, owner_id = session
    events = [
        t
        for source in active_tasks(vault, database, bot_id, owner_id)
        if source.schedule.event_end
        for t in occurrences(source, now)
        if t.status == "active" and t.schedule.event_end and t.schedule.event_end > now
    ]
    notices = []
    with psycopg.connect(database) as db:
        for task in events:
            if task.id not in changed:
                continue
            for other in events:
                if task.id == other.id or other.id in changed and task.id > other.id:
                    continue
                common = overlap(task, other)
                if common <= timedelta():
                    continue
                first, second = sorted(
                    (task, other),
                    key=lambda t: (
                        t.schedule.due
                        if isinstance(t.schedule.due, datetime)
                        else datetime.min.replace(tzinfo=UTC)
                    ),
                )
                text = f"Пересечение · {duration(common)}"
                for i, item in enumerate((first, second), 1):
                    text += f"\n\n{i}. {item.text[:280]}\n{item.schedule.event_label()}"
                markup = pair_buttons(
                    db,
                    (bot_id, owner_id),
                    [
                        ("keep", "Оставить оба", first, second),
                        ("move", "Перенести", first, second),
                    ],
                )
                notices.append(EventNotice(text, markup))
    return notices
