import json
import os
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import NamedTuple, TypedDict
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import psycopg
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from psycopg.types.json import Jsonb

from second_brain.archive_tasks import enrolled, scheduled
from second_brain.dates import (
    EVENT,
    Clarify,
    has_deadline,
    keep_interval,
    local_time,
    option_label,
    parse_schedule,
    with_known_part,
)
from second_brain.event_choices import EventNotice, MovedEvent, pair_buttons
from second_brain.occurrences import (
    OccurrenceKey,
    change_occurrence,
    occurrence_key,
    selected,
)
from second_brain.personal_time import PersonalClock, normalized
from second_brain.preferences import read_preferences, reminder_preferences
from second_brain.reminder_rules import (
    ReminderQuestion,
    correct_reminder,
    needs_hour,
    requested_rules,
    split_reminders,
)
from second_brain.reminders import Signal, reconcile
from second_brain.series import (
    POLICIES,
    edit_series,
    pauses,
    series_choices,
    strings,
    within_series,
)
from second_brain.task_conflicts import conflict_notice, publish, versions
from second_brain.task_display import snooze_feedback
from second_brain.task_versions import (
    Connection,
    TaskKey,
    TaskSession,
    blocked,
    head,
    remember,
    snapshot,
)
from second_brain.task_write import changed, replace_document
from second_brain.tasks import (
    DEFAULT_ZONE,
    Task,
    parse_task,
    read_task,
    schedule,
    task_title,
)
from second_brain.vault import document_directory


def initialize_actions(db: psycopg.Connection[tuple[object, ...]]) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS task_actions (
            token uuid PRIMARY KEY, bot_id bigint NOT NULL, owner_id bigint NOT NULL,
            task_id uuid NOT NULL, path text NOT NULL, version text NOT NULL,
            action text NOT NULL, signal_id bigint, prompt_id bigint, proposal text, zone text,
            previous bytea, target text, clicked timestamptz, finished boolean NOT NULL DEFAULT false
        )
    """)
    db.execute(
        "ALTER TABLE task_actions ADD COLUMN IF NOT EXISTS occurrence text NOT NULL DEFAULT '',"
        " ADD COLUMN IF NOT EXISTS panel uuid,"
        " ADD COLUMN IF NOT EXISTS back_route text,"
        " ADD COLUMN IF NOT EXISTS personal_clock jsonb,"
        " ADD COLUMN IF NOT EXISTS next_week boolean,"
        " ADD COLUMN IF NOT EXISTS move_plan jsonb,"
        " ADD COLUMN IF NOT EXISTS decision uuid,"
        " ADD COLUMN IF NOT EXISTS peer_id uuid,"
        " ADD COLUMN IF NOT EXISTS peer_version text,"
        " ADD COLUMN IF NOT EXISTS peer_occurrence text NOT NULL DEFAULT '',"
        " ADD COLUMN IF NOT EXISTS day_options text[] NOT NULL DEFAULT '{}'"
    )

    # Older cards cancelled immediately. Preserve actions already being replayed.
    db.execute("""UPDATE task_actions SET action='confirm_cancel'
        WHERE action='cancelled' AND panel IS NULL AND clicked IS NULL AND NOT finished""")


class OpenedTask(NamedTuple):
    task: Task
    signal_id: int | None
    feedback: str = ""
    discussion: bool = False


def card_buttons(
    database: str,
    bot_id: int,
    owner_id: int,
    task: Task,
    signal: Signal | None = None,
    *,
    signal_id: int | None = None,
) -> InlineKeyboardMarkup | None:
    with psycopg.connect(database) as db:
        if signal:
            return action_buttons(
                db,
                bot_id,
                owner_id,
                task,
                [
                    ("completed", "Готово"),
                    ("open", "Открыть задачу"),
                    ("snooze", "Напомнить через час"),
                ],
                signal.id,
            )
        resume = ("resume", "Возобновить")
        if task.status == "paused":
            return action_buttons(db, bot_id, owner_id, task, [resume])
        if task.status != "active":
            if task.occurrence and not task.properties.get("missed_policy"):
                return action_buttons(
                    db, bot_id, owner_id, task, list(POLICIES.items())
                )
            return None
        actions = [
            ("completed", "Выполнено"),
            ("reschedule", "Перенести срок"),
        ]
        if "series_id" in task.properties and not task.properties.get("missed_policy"):
            actions.extend(POLICIES.items())
        if (
            "series_id" in task.properties
            and task.properties.get("missed_policy")
            and task.properties["repeat"]
            not in (
                "completion",
                "until_done",
            )
        ):
            actions.extend(
                [
                    ("single", "Этот экземпляр"),
                    ("future", "Этот и последующие"),
                    ("series", "Вся серия"),
                    ("pause", "Пауза"),
                ]
            )
            if task.properties.get("pauses"):
                actions.append(resume)
        if task.schedule.due and "series_id" not in task.properties:
            actions.append(("reminders", "Напоминания"))
        if signal_id is not None:
            actions[1:1] = [
                ("snooze15", "Напомнить через 15 минут"),
                ("snooze", "Напомнить через час"),
            ]
        if source := task.properties.get("source_id"):
            article = db.execute(
                "SELECT scope FROM article_jobs WHERE note_id::text=%s", (str(source),)
            ).fetchone()
            if not article or article[0] == "forward":
                actions.append(
                    ("source", "Читать материал" if article else "Читать заметку")
                )
        actions.append(("confirm_cancel", "Отменить задачу"))
        return action_buttons(db, bot_id, owner_id, task, actions, signal_id)


def action_buttons(
    db: psycopg.Connection[tuple[object, ...]],
    bot_id: int,
    owner_id: int,
    task: Task,
    actions: list[tuple[str, str]],
    signal_id: int | None = None,
    panel: UUID | None = None,
    exit_label: str = "Выйти",
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if task.properties.get("chat_turn_ids") and any(
        a == "completed" for a, _ in actions
    ):
        actions = [*actions, ("discussion", "К обсуждению")]
    for action, label in actions:
        token = uuid4()
        db.execute(
            """INSERT INTO task_actions (token,bot_id,owner_id,task_id,path,version,action,signal_id,occurrence,panel)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                token,
                bot_id,
                owner_id,
                task.id,
                str(task.path),
                task.version,
                "open" if action == "source" else action,
                signal_id,
                occurrence_key(task),
                panel,
            ),
        )
        prefix = "n:read" if action == "source" else "act"
        button = InlineKeyboardButton(text=label, callback_data=f"{prefix}:{token.hex}")
        if rows and action in ("open", "choose"):
            rows[-1].append(button)
        else:
            rows.append([button])
    if panel:
        rows.append(
            [InlineKeyboardButton(text=exit_label, callback_data=f"exit:{panel.hex}")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


class DatePrompt(NamedTuple):
    token: UUID
    text: str
    markup: InlineKeyboardMarkup


def prompt_route(session: TaskSession, token: UUID | int) -> str:
    with psycopg.connect(session.database) as db:
        row = db.execute(
            """SELECT back_route FROM task_actions WHERE bot_id=%s AND owner_id=%s
            AND (prompt_id=%s OR token=%s)""",
            (
                session.bot_id,
                session.owner_id,
                token if isinstance(token, int) else None,
                token if isinstance(token, UUID) else None,
            ),
        ).fetchone()
        return str(row[0]) if row and row[0] else ""


def remember_prompt(database: str, token: UUID, message_id: int, back: str) -> None:
    with psycopg.connect(database) as db:
        db.execute(
            "UPDATE task_actions SET prompt_id=%s,back_route=%s WHERE token=%s",
            (message_id, back, token),
        )


def move_event(task: Task, changes: dict[str, object]) -> None:
    start = task.schedule.due
    end = task.schedule.event_end
    if "event_end" in changes:
        if task.schedule.deadline or task.occurrence:
            raise Clarify()
        return
    if not end or not isinstance(start, datetime):
        return
    value = str(changes["due"])
    if "T" not in value:
        value += f"T{start:%H:%M}"
        changes["due"] = value
    moved = datetime.fromisoformat(value)
    finish = task.schedule.event_finish(moved)
    if changes.get("due_kind") == "deadline":
        raise Clarify(
            moved.date(), reason="Укажите начало и конец в пределах одного дня. "
        )
    changes["event_end"] = finish.isoformat(
        timespec="seconds" if finish.second else "minutes"
    )


class MoveContext(TypedDict, total=False):
    requested: str
    reminders: list[str]
    event: str
    deadline: bool
    items: list[str]
    index: int
    due: str
    sent: str


def date_prompt(
    db: psycopg.Connection[tuple[object, ...]],
    bot_id: int,
    owner_id: int,
    task: Task,
    previous: UUID,
    now: datetime,
    text: str | None,
    proposal: str | None,
    zone: str,
    sent: datetime | None = None,
    clock: PersonalClock | None = None,
    next_week: bool = False,
    context: MoveContext | None = None,
) -> DatePrompt:
    token = uuid4()
    suggestion = ""
    props: dict[str, object] = {}
    selected = None
    options: tuple[str, ...] = ()
    buttons = [InlineKeyboardButton(text="Выйти", callback_data=f"exit:{token.hex}")]
    if clock is None:
        current = read_preferences(db, bot_id, owner_id, zone, at=sent or now)
        clock, next_week = current.clock, current.next_week
    if not proposal and task.schedule.due:
        proposal = task.schedule.due.isoformat()[:10]
    if text is not None:
        main, requested = split_reminders(text)
        context = context or {}
        if "items" in context:
            requested = correct_reminder(context["items"], context["index"], text)
            main = context["due"].replace("T", " ")
        else:
            requested = requested or context.get("requested", "")
        if "sent" in context:
            sent = datetime.fromisoformat(context["sent"])
        value = keep_interval(context.get("event", ""), with_known_part(main, proposal))
        try:
            props = parse_schedule(
                value, sent or now, zone, now, next_week=next_week, clock=clock
            )
            if "due" not in props:
                raise Clarify()
            move_event(task, props)
            if task.schedule.deadline or (
                context.get("deadline") and "event_end" not in props
            ):
                props["due_kind"] = "deadline"
            selected = str(props["due"])
            due = schedule(props).due
            if requested and due:
                if task.occurrence:
                    raise Clarify()
                props["reminders"] = requested_rules(
                    requested,
                    due,
                    sent or now,
                    zone,
                    now,
                    next_week=next_week,
                    clock=clock,
                )
            elif "reminders" in context:
                props["reminders"] = context["reminders"]
            elif "reminders" in task.properties:
                props["reminders"] = list(task.schedule.reminders)
            elif props.get("due_kind") == "deadline" and not task.schedule.deadline:
                defaults = reminder_preferences(
                    db, bot_id, owner_id, sent or now, 2**63 - 1
                )
                props["reminders"] = [
                    rule
                    for rule in defaults["крайний срок"]
                    if isinstance(due, datetime) or not needs_hour(rule)
                ]
            suggestion = (
                f"Новый срок пока не применён\n\n{schedule(props).describe(now)}\n\n"
            )
            buttons.insert(
                0,
                InlineKeyboardButton(
                    text="Применить", callback_data=f"act:{token.hex}"
                ),
            )
        except Clarify as error:
            selected = None
            retained = context.get("reminders")
            context = {
                "requested": requested,
                "deadline": not task.schedule.event_end
                and bool(context.get("deadline") or has_deadline(value)),
            }
            if retained is not None:
                context["reminders"] = retained
            if isinstance(error, ReminderQuestion):
                context["items"] = error.items
                context["index"] = error.index
                context["due"] = str(props["due"])
            if error.choices or isinstance(error, ReminderQuestion):
                context["sent"] = (sent or now).isoformat()
                if event := re.search(EVENT, normalized(value)):
                    context["event"] = event[0]
            suggestion = f"{error}. "
            options = error.choices
            if error.known:
                proposal = error.known
    with db.transaction():
        db.execute(
            "UPDATE task_actions SET finished=true WHERE token=%s OR decision=(SELECT decision FROM task_actions WHERE token=%s)",
            (previous, previous),
        )
        db.execute(
            """INSERT INTO task_actions
        (token,bot_id,owner_id,task_id,path,version,action,proposal,zone,occurrence,day_options,personal_clock,next_week)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                token,
                bot_id,
                owner_id,
                task.id,
                str(task.path),
                task.version,
                "apply" if selected else "prompt",
                selected or proposal,
                zone,
                task.occurrence,
                list(options),
                Jsonb(clock._asdict()),
                next_week,
            ),
        )
        db.execute(
            """UPDATE task_actions AS new SET signal_id=old.signal_id,decision=old.decision,peer_id=old.peer_id,peer_version=old.peer_version,peer_occurrence=old.peer_occurrence,move_plan=%s
        FROM task_actions AS old WHERE new.token=%s AND old.token=%s""",
            (Jsonb(props if selected else context), token, previous),
        )
    if task.schedule.event_end:
        suggestion = (
            f"{task.text[:280]}\n{task.schedule.event_label()}\n\n" + suggestion
        )
    question = "Ответьте новым сроком, например «28 числа в 12» или ГГГГ-ММ-ДД ЧЧ:ММ."
    if not selected and context and "items" in context:
        question = "Ответьте временем напоминания, например «в 11:00»."
    elif selected or proposal and len(proposal) >= 10:
        question += (
            "\nЧтобы оставить день, пришлите только время, например «в 7» или «18:00»."
        )
    if zone != DEFAULT_ZONE:
        question += f" Другой пояс · {zone}"
    rows = [
        [
            InlineKeyboardButton(
                text=option_label(value), callback_data=f"move{i}:{token.hex}"
            )
        ]
        for i, value in enumerate(options)
    ]
    return DatePrompt(
        token,
        suggestion + question,
        InlineKeyboardMarkup(inline_keyboard=[*rows, buttons]),
    )


def pending_actions(database: str, bot_id: int, owner_id: int) -> list[UUID]:
    with psycopg.connect(database) as db:
        return [
            row[0]
            for row in db.execute(
                """SELECT token FROM task_actions WHERE bot_id=%s AND owner_id=%s
            AND clicked IS NOT NULL AND NOT finished ORDER BY clicked""",
                (bot_id, owner_id),
            )
        ]


def finish_action(
    db: psycopg.Connection[tuple[object, ...]],
    bot_id: int,
    owner_id: int,
    token: UUID,
    saved: Task,
    now: datetime,
) -> Task:
    with db.transaction():
        remember(db, (bot_id, owner_id, saved.id), saved, local_edit=True)
        reconcile(db, bot_id, owner_id, saved, now)
        db.execute(
            """UPDATE task_actions SET finished=true
            WHERE token=%s OR decision=(SELECT decision FROM task_actions WHERE token=%s)""",
            (token, token),
        )
    return saved


def resolve_choice(
    db: Connection,
    vault: Path,
    key_task: TaskKey,
    task: Task,
    token: UUID,
    action: str,
    version: str,
    clicked: datetime | None,
    target: str | None,
    now: datetime,
) -> Task:
    bot_id, owner_id, _ = key_task
    current = head(db, key_task)
    choice, _, fingerprint = action.partition(":")
    if not current or current.conflict != fingerprint:
        raise OSError("Stale conflict")
    previous = snapshot(db, key_task, version)
    if not previous:
        raise OSError("Missing variant")
    pair = versions(db, key_task, current, parse_task(task.path, previous))
    if not pair or pair.fingerprint != fingerprint:
        raise OSError("Changed versions")
    merged = pair.merge(choice)
    if not merged or (target and target != merged.version):
        raise OSError("Unresolved choice")
    if task.version == version:
        if not clicked:
            db.execute(
                """UPDATE task_actions SET previous=%s,clicked=%s,target=%s WHERE token=%s""",
                (task.raw, now, merged.version, token),
            )
        publish(vault, task, merged, explicit=True)
    elif clicked and task.version == target:
        with document_directory(vault, task.path) as directory:
            os.fsync(directory)
        publish(vault, task, merged)
    else:
        raise OSError("Changed versions")
    with db.transaction():
        db.execute(
            """UPDATE task_heads SET conflict=NULL
        WHERE bot_id=%s AND owner_id=%s AND task_id=%s""",
            key_task,
        )
        return finish_action(db, bot_id, owner_id, token, merged, now)


def apply_action(
    session: TaskSession,
    token: UUID | int,
    now: datetime,
    *,
    text: str | None = None,
    sent: datetime | None = None,
    day_index: int | None = None,
    cancel: bool = False,
    default_zone: str,
) -> Task | DatePrompt | EventNotice | MovedEvent | OpenedTask | None:
    database, vault, bot_id, owner_id = session
    with psycopg.connect(database, autocommit=True) as db:
        if isinstance(token, int):
            prompt = db.execute(
                """SELECT token FROM task_actions
                WHERE bot_id=%s AND owner_id=%s AND prompt_id=%s""",
                (bot_id, owner_id, token),
            ).fetchone()
            if not prompt:
                return None
            token = prompt[0]
        key = (token, bot_id, owner_id)
        row = db.execute(
            """SELECT task_id,path,version,action,proposal,occurrence,day_options,personal_clock,next_week,decision,peer_id,peer_version,peer_occurrence,move_plan,signal_id FROM task_actions
            WHERE token=%s AND bot_id=%s AND owner_id=%s""",
            key,
        ).fetchone()
        if not row:
            return None
        (
            task_id,
            path,
            version,
            action,
            proposal,
            occurrence,
            options,
            personal_clock,
            next_week,
            decision,
            peer_id,
            peer_version,
            peer_occurrence,
            move_plan,
            signal_id,
        ) = row
        if day_index is not None:
            if not 0 <= day_index < len(options):
                return None
            text = options[day_index]
        for identifier in sorted([task_id, peer_id] if peer_id else [task_id]):
            db.execute(
                "SELECT pg_advisory_lock(hashtextextended(%s,0))", (str(identifier),)
            )
        state = db.execute(
            "SELECT finished,clicked,target,zone FROM task_actions WHERE token=%s",
            (token,),
        ).fetchone()
        if not state:
            return None
        finished, clicked, target, zone = state
        if action == "context":
            # Never initiate a write or replay private cards during recovery.
            if finished or not clicked:
                return None
            current = head(db, (bot_id, owner_id, task_id))
            task = next(
                (
                    doc.task
                    for doc in scheduled(db, vault, (bot_id, owner_id))
                    if doc.identifier == task_id
                ),
                None,
            )
            if (
                task
                and task.version == target
                and current
                and not current.conflict
                and current.version in (version, target)
            ):
                with document_directory(vault, task.path) as directory:
                    os.fsync(directory)
                if read_task(vault, task.path).version != target:
                    raise OSError("Task changed")
                finish_action(db, bot_id, owner_id, token, task, clicked)
            else:
                db.execute(
                    "UPDATE task_actions SET finished=true WHERE token=%s", (token,)
                )
            return None
        if decision:
            if cancel and not clicked:
                closed = db.execute(
                    """UPDATE task_actions SET finished=true
                    WHERE decision=%s AND NOT finished AND clicked IS NULL
                    AND EXISTS (SELECT 1 FROM task_actions WHERE decision=%s
                        AND NOT finished AND (token=%s OR panel=%s))""",
                    (decision, decision, token, token),
                )
                if closed.rowcount:
                    return EventNotice("Оба события оставлены без изменений.")
            if finished:
                return EventNotice("Выбор устарел. Откройте /tasks.")
            pair = {
                doc.task.id: doc.task
                for doc in scheduled(db, vault, (bot_id, owner_id))
                if doc.task and doc.task.id in (task_id, peer_id)
            }
            if not clicked:
                for identifier, expected, key_part in (
                    (task_id, version, occurrence),
                    (peer_id, peer_version, peer_occurrence),
                ):
                    item = pair.get(identifier)
                    current_head = head(db, (bot_id, owner_id, identifier))
                    if (
                        not item
                        or item.version != expected
                        or not current_head
                        or current_head.version != expected
                        or blocked(current_head, item)
                    ):
                        return EventNotice("События изменились. Откройте /tasks.")
                    item = selected(item, key_part, now)
                    if (
                        item.status != "active"
                        or not item.schedule.event_end
                        or occurrence_key(item) != key_part
                    ):
                        return EventNotice("События изменились. Откройте /tasks.")
                    pair[identifier] = item
            if action == "scope":
                first, second = pair[task_id], pair[peer_id]
                actions = [("choose", "Этот экземпляр", first, second)]
                if first.properties.get("missed_policy") and first.properties[
                    "repeat"
                ] not in ("completion", "until_done"):
                    actions.append(("future", "Этот и последующие", first, second))
                actions.append(("keep", "Оставить оба", first, second))
                with db.transaction():
                    db.execute(
                        "UPDATE task_actions SET finished=true WHERE decision=%s",
                        (decision,),
                    )
                    markup = pair_buttons(db, (bot_id, owner_id), actions)
                return EventNotice(
                    f"{first.schedule.event_label()}\nМожно перенести один экземпляр или изменить правило будущих дат в настроенной серии.",
                    markup,
                )
            if action == "move":
                first, second = pair[task_id], pair[peer_id]
                with db.transaction():
                    db.execute(
                        "UPDATE task_actions SET finished=true WHERE decision=%s",
                        (decision,),
                    )
                    markup = pair_buttons(
                        db,
                        (bot_id, owner_id),
                        [
                            (
                                "scope" if first.occurrence else "choose",
                                "Событие 1",
                                first,
                                second,
                            ),
                            (
                                "scope" if second.occurrence else "choose",
                                "Событие 2",
                                second,
                                first,
                            ),
                            ("keep", "Оставить оба", first, second),
                        ],
                    )
                return EventNotice(
                    f"Какое событие перенести?\n\n1. {first.text[:280]}\n{first.schedule.event_label()}\n\n2. {second.text[:280]}\n{second.schedule.event_label()}",
                    markup,
                )
            if action == "keep":
                db.execute(
                    "UPDATE task_actions SET finished=true WHERE decision=%s",
                    (decision,),
                )
                return EventNotice("Оба события оставлены без изменений.")
        current = head(db, (bot_id, owner_id, task_id))
        if current and current.path != path and not current.conflict:
            moved = next(
                (
                    doc.task
                    for doc in scheduled(db, vault, (bot_id, owner_id))
                    if doc.identifier == task_id
                ),
                None,
            )
            if not moved or blocked(current, moved):
                raise OSError("Unverified move")
            db.execute("UPDATE task_actions SET finished=true WHERE token=%s", (token,))
            return selected(moved, occurrence, now)
        task = enrolled(db, (bot_id, owner_id), read_task(vault, Path(path)))
        if task.id != task_id:
            raise OSError("Wrong task")
        if current and current.conflict and ":choice:" not in action:
            prompt = conflict_notice(
                db, vault, (bot_id, owner_id, task.id), current.conflict
            )
            if prompt:
                return EventNotice(prompt.text, prompt.markup)
        if ":choice:" in action:
            if not current or not current.conflict:
                return selected(task, occurrence, now)
            if finished or text or cancel:
                return None
            return resolve_choice(
                db,
                vault,
                (bot_id, owner_id, task.id),
                task,
                token,
                action,
                version,
                clicked,
                target,
                now,
            )
        if finished:
            if cancel:
                db.execute(
                    "UPDATE task_actions SET finished=true WHERE panel=%s AND clicked IS NULL",
                    (token,),
                )
            task = selected(task, occurrence, now)
            if cancel and signal_id and task.version == version:
                return OpenedTask(task, signal_id)
            return task
        now = clicked or now
        task = selected(task, occurrence, now)
        if clicked is not None and task.version == target:
            # Publication succeeded but fsync or the schedule transaction failed.
            with document_directory(vault, task.path) as directory:
                os.fsync(directory)
            if read_task(vault, task.path).version != target:
                raise OSError("Task changed")
            return selected(
                finish_action(
                    db, bot_id, owner_id, token, read_task(vault, task.path), now
                ),
                occurrence,
                now,
            )
        if blocked(head(db, (bot_id, owner_id, task.id)), task):
            raise OSError("Unresolved task versions")
        pending_policy = (
            occurrence
            and action in POLICIES
            and not task.properties.get("missed_policy")
        )
        if (
            (
                task.status != "active"
                and not pending_policy
                and not (task.status == "paused" and action in ("resume", "resumed"))
            )
            or task.version != version
            or cancel
        ):
            db.execute("UPDATE task_actions SET finished=true WHERE token=%s", (token,))
            if (
                cancel
                and signal_id
                and task.version == version
                and task.status == "active"
            ):
                return OpenedTask(task, signal_id)
            return task
        if action in ("open", "discussion"):
            return OpenedTask(task, signal_id, discussion=action == "discussion")
        if action in ("reschedule", "confirm_cancel"):
            subject = "этот экземпляр" if occurrence else "задачу"
            if action == "reschedule":
                question = f"На когда перенести {subject}?"
                choices = [("tomorrow", "На завтра"), ("choose", "Выбрать дату")]
            else:
                question = f"Отменить {subject}? Напоминания прекратятся."
                choices = [("cancelled", "Подтвердить отмену")]
            with db.transaction():
                db.execute(
                    "UPDATE task_actions SET finished=true WHERE token=%s", (token,)
                )
                markup = action_buttons(
                    db,
                    bot_id,
                    owner_id,
                    task,
                    choices,
                    signal_id,
                    panel=token,
                    exit_label="Назад",
                )
            return EventNotice(
                f"{question}\n\n{task_title(task)[:280]}\n{task.schedule.describe(now)}",
                markup,
            )
        if not zone:
            zone = read_preferences(db, bot_id, owner_id, default_zone, at=now).zone
            if occurrence or action != "tomorrow" and "timezone" in task.properties:
                zone = task.schedule.zone
        local = now.astimezone(ZoneInfo(zone)).replace(tzinfo=None, microsecond=0)
        if action in (
            "series",
            "single",
            "pause",
            "resume",
            "future",
        ) or action.startswith("preview "):
            choices = list(series_choices(task.properties).items())
            description = "Вся серия. Выберите новое правило или режим для будущих дат с завтрашнего дня. История, переносы и открытые долги сохранятся. Можно продолжить без новых долгов, оставить один самый ранний или накопить все."
            if action == "future":
                original = OccurrenceKey.parse(occurrence).original
                day = max(
                    date.fromisoformat(original[:10]), local.date() + timedelta(days=1)
                )
                description = f"Изменить правило с {day:%d.%m.%Y}. История, исключения и открытые долги сохранятся."
                choices = [(f"preview {day} {key}", label) for key, label in choices]
            if action.startswith("preview "):
                _, start, rule = action.split()
                label = series_choices(task.properties)[rule]
                description = f"{label} с {date.fromisoformat(start):%d.%m.%Y}. История, исключения и открытые долги сохранятся."
                choices = [(f"change {start} {rule}", "Подтвердить")]
            if action == "resume":
                description = f"Возобновить с {local:%d.%m.%Y %H:%M}? Прошедшие даты паузы не станут долгами. Будущие паузы будут сняты."
                choices = [("resumed", "Подтвердить")]
            if action == "pause":
                day = max(
                    local.date(),
                    datetime.fromisoformat(str(task.schedule.due)).date(),
                )
                begin = (
                    "момента подтверждения"
                    if day == local.date() and isinstance(task.schedule.due, datetime)
                    else f"{day:%d.%m.%Y}"
                )
                description = f"Пауза с {begin} до начала выбранного дня. Не будет сигналов и новых долгов. Потом расписание продолжится."
                choices = []
                for length in (1, 3, 7):
                    until = day + timedelta(days=length)
                    choices.append((f"pause {day} {until}", f"До {until:%d.%m.%Y}"))
            if action == "single":
                description = f"Этот экземпляр · {task.schedule.due:%d.%m.%Y}. Перенос или пропуск изменит только его, остальные даты сохранятся."
                choices = [
                    ("skipped", "Пропустить экземпляр"),
                    ("choose", "Выбрать дату"),
                    ("tomorrow", "На завтра"),
                ]
            with db.transaction():
                db.execute(
                    """UPDATE task_actions SET finished=true WHERE token=%s
                    OR (decision=%s AND action <> 'keep')""",
                    (token, decision),
                )
                markup = action_buttons(
                    db, bot_id, owner_id, task, choices, signal_id, panel=token
                )
                if decision:
                    db.execute(
                        """UPDATE task_actions SET decision=%s,peer_id=%s,peer_version=%s,
                        peer_occurrence=%s WHERE panel=%s""",
                        (decision, peer_id, peer_version, peer_occurrence, token),
                    )
            return DatePrompt(token, description, markup)
        if action == "choose" or (text is not None and action != "reminders"):
            context: MoveContext | None = move_plan if action == "prompt" else None
            if action == "apply" and move_plan:
                context = {"deadline": move_plan.get("due_kind") == "deadline"}
                if "reminders" in move_plan:
                    context["reminders"] = move_plan["reminders"]
            return date_prompt(
                db,
                bot_id,
                owner_id,
                task,
                token,
                now,
                text,
                proposal,
                zone,
                sent,
                PersonalClock(**personal_clock) if personal_clock else None,
                bool(next_week),
                context,
            )
        if action == "prompt":
            return task
        changes: dict[str, object] = {}
        series_edit = bool(occurrence and action in series_choices(task.properties))
        if action == "reminders" and task.schedule.due:
            if clicked:
                changes["reminders"] = json.loads(proposal)
            elif text and text.strip().lower() == "отключить":
                changes["reminders"] = []
            else:
                try:
                    if not text:
                        raise Clarify()
                    current_preferences = read_preferences(
                        db, bot_id, owner_id, zone, at=sent or now
                    )
                    changes["reminders"] = requested_rules(
                        text.strip(),
                        task.schedule.due,
                        sent or now,
                        zone,
                        now,
                        next_week=current_preferences.next_week,
                        clock=current_preferences.clock,
                    )
                    schedule({**task.properties, **changes})
                except Clarify:
                    hint = "Проверьте время напоминаний. " if text else ""
                    buttons = [
                        InlineKeyboardButton(
                            text="Отключить", callback_data=f"mute:{token.hex}"
                        ),
                        InlineKeyboardButton(
                            text="Выйти", callback_data=f"exit:{token.hex}"
                        ),
                    ]
                    return DatePrompt(
                        token,
                        hint
                        + "Ответьте новым списком напоминаний, например «за час и в 14:30» или «накануне и в день срока». Срок не изменится.",
                        InlineKeyboardMarkup(inline_keyboard=[buttons]),
                    )
            proposal = json.dumps(changes["reminders"])
        elif action == "resumed":
            series_edit = True
            changes["pauses"] = [
                f"{start.isoformat()} {min(end, local).isoformat()}"
                for start, end in pauses(task.properties)
                if start < local
            ]
        elif action.startswith("pause "):
            _, beginning, end = action.split()
            if beginning < local.date().isoformat():
                return task
            if beginning == local.date().isoformat() and isinstance(
                task.schedule.due, datetime
            ):
                beginning = local.isoformat()
            period = f"{beginning} {end}"
            series_edit = True
            changes["pauses"] = [*strings(task.properties, "pauses"), period]
        elif action.startswith("change "):
            _, start, rule = action.split()
            through = date.fromisoformat(start) - timedelta(days=1)
            if through < local.date():
                return task
            series_edit = True
            changes = edit_series(task.properties, rule, through)
        elif series_edit:
            changes = edit_series(task.properties, action, local.date())
        elif action == "apply":
            value = proposal.replace("T", " ")
            try:
                parse_schedule(value, now, zone, now)
            except Clarify:
                return date_prompt(
                    db, bot_id, owner_id, task, token, now, value, proposal, zone
                )
            if move_plan:
                changes.update(move_plan)
            changes["due"] = proposal
            changes["timezone"] = zone
            if (
                "reminders" not in changes
                and "reminders" not in task.properties
                and "T" in proposal
            ):
                changes["reminders"] = ["due"]
        elif action == "tomorrow":
            day = now.astimezone(ZoneInfo(zone)).date() + timedelta(days=1)
            if "timezone" not in task.properties:
                changes["timezone"] = zone
            due = task.schedule.due
            if isinstance(due, datetime):
                moment = datetime.combine(day, due.time())
                try:
                    local_time(moment, ZoneInfo(zone))
                except Clarify:
                    return date_prompt(
                        db,
                        bot_id,
                        owner_id,
                        task,
                        token,
                        now,
                        f"{moment:%Y-%m-%d %H:%M}",
                        day.isoformat(),
                        zone,
                    )
                changes["due"] = moment.isoformat(
                    timespec="seconds" if moment.second else "minutes"
                )
            else:
                changes["due"] = day.isoformat()
            try:
                move_event(task, changes)
            except Clarify:
                return date_prompt(
                    db, bot_id, owner_id, task, token, now, None, None, zone
                )
        elif action in ("snooze", "snooze15"):
            source = db.execute(
                "SELECT kind,at FROM task_signals JOIN task_actions ON signal_id=id WHERE token=%s",
                (token,),
            ).fetchone()
            if source and source[0] == "separate":
                changes["snoozed_from"] = source[1].astimezone(UTC).isoformat()
            elif source and source[0] == "due" and task.schedule.snoozed_from:
                changes["snoozed_from"] = None
            changes["snoozed_until"] = (
                now.astimezone(UTC)
                + timedelta(minutes=15 if action == "snooze15" else 60)
            ).isoformat()
        else:
            changes["status"] = action
            if action == "completed":
                changes["completed_at"] = now.astimezone(UTC).isoformat()
        if task.properties.get("repeat") == "hourly" and (
            "due" in changes or changes.get("snoozed_until")
        ):
            target_time = str(changes.get("due") or changes.get("snoozed_until"))
            moved_at = datetime.fromisoformat(target_time)
            if moved_at.tzinfo:
                moved_at = moved_at.astimezone(ZoneInfo(zone))
            if "T" not in target_time or not within_series(task.properties, moved_at):
                db.execute(
                    "UPDATE task_actions SET finished=true WHERE token=%s", (token,)
                )
                return DatePrompt(
                    token,
                    "Выберите время в границах серии. Изменения не сохранены.",
                    action_buttons(
                        db,
                        bot_id,
                        owner_id,
                        task,
                        [("choose", "Выбрать дату")],
                        signal_id,
                        panel=token,
                    ),
                )
        if (
            not series_edit
            and "snoozed_until" not in changes
            and task.schedule.snoozed_until
        ):
            changes["snoozed_until"] = None
            if task.schedule.snoozed_from:
                changes["snoozed_from"] = None
        if not any(
            doc.task and doc.path == task.path and doc.raw == task.raw
            for doc in scheduled(db, vault, (bot_id, owner_id))
        ):
            raise OSError("Ambiguous task")
        event_change = "due" in changes or series_edit
        if occurrence and not series_edit:
            changes = change_occurrence(task, action, changes, now)
        updated = changed(task, changes)
        if clicked is None:
            db.execute(
                "UPDATE task_actions SET previous=%s,clicked=%s,target=%s,zone=%s,proposal=%s WHERE token=%s",
                (task.raw, now, updated.version, zone, proposal, token),
            )
        elif target != updated.version:
            raise OSError("Unexpected update")
        replace_document(vault, task.path, task.raw, updated.raw)
        saved = enrolled(db, (bot_id, owner_id), read_task(vault, task.path))
        if saved.raw != updated.raw:
            raise OSError("Task changed")
        result = selected(
            finish_action(db, bot_id, owner_id, token, saved, now), occurrence, now
        )
        if action in ("snooze", "snooze15"):
            prefs = read_preferences(db, bot_id, owner_id, default_zone, at=now)
            return OpenedTask(
                result,
                signal_id,
                snooze_feedback(result, now.astimezone(ZoneInfo(prefs.zone))),
            )
        if result.schedule.event_end and event_change:
            return MovedEvent(result, pair.get(peer_id) if decision else None)
        return result
