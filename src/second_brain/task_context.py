"""Owner-only, local previews of edits to existing tasks."""

import os
import re
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import NamedTuple
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import psycopg
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from psycopg.types.json import Jsonb
from ruamel.yaml.error import YAMLError

from second_brain.archive_tasks import scheduled
from second_brain.dates import Clarify, parse_schedule, with_known_part
from second_brain.occurrences import change_occurrence, occurrences
from second_brain.preferences import Preferences, read_preferences
from second_brain.privacy import open_folder, open_sources, privacy_mode
from second_brain.series import (
    DAYS,
    WEEKDAY,
    edit_series,
    pauses,
    series_choices,
    series_hint,
    strings,
)
from second_brain.task_actions import finish_action, move_event
from second_brain.task_versions import Connection, TaskSession, archive, blocked, head
from second_brain.task_write import changed, replace_document
from second_brain.tasks import Task, read_task, schedule
from second_brain.vault import document_directory


def initialize_context(db: Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS task_requests (
            bot_id bigint, owner_id bigint, message_id bigint,
            epoch bigint NOT NULL, sent timestamptz NOT NULL,
            token uuid UNIQUE, operation text, timing text, targets jsonb, choices text[],
            PRIMARY KEY(bot_id,owner_id,message_id)
        )
    """)


class Reply(NamedTuple):
    text: str
    markup: InlineKeyboardMarkup | None = None
    events: tuple[UUID, ...] = ()


def buttons(token: UUID, options: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=f"ctx:{token.hex}:{value}")]
            for value, label in [*options, ("cancel", "Отмена")]
        ]
    )


class Intent(NamedTuple):
    operation: str
    name: str = ""
    timing: str = ""
    rule: str = ""

    def encoded(self) -> str:
        return f"rule:{self.rule}" if self.operation == "rule" else self.operation

    @classmethod
    def from_choice(cls, value: str, timing: str) -> "Intent":
        operation, _, rule = value.partition(":")
        return cls(operation, timing=timing, rule=rule)


def parse_request(text: str) -> Intent | None:
    value = " ".join(text.lower().replace("ё", "е").split()).rstrip(".!?")
    if match := re.fullmatch(
        r"перенеси все (?:невыполненное|незавершенное|невыполненные задачи) на (.+)",
        value,
    ):
        return Intent("group", timing=match[1])
    if match := re.fullmatch(r"лучше (.+)", value):
        return Intent("move", timing=match[1])
    if match := re.fullmatch(
        r"(?:(?:я )?уже (?:оплатил[аи]?|выполнил[аи]?|сделал[аи]?)|заверши|закрой)(?: задачу)? (.+)",
        value,
    ):
        return Intent("done", match[1])
    if match := re.fullmatch(r"напомни (?:об? )?(.+?) еще раз (.+)", value):
        return Intent("remind", match[1], match[2])
    if match := re.fullmatch(
        r"поставь (?:серию )?(?:(.+?) )?на паузу(?: до (.+))?", value
    ):
        return Intent("pause", match[1] or "", match[2] or "")
    if match := re.fullmatch(r"возобнови серию(?: (.+))?", value):
        return Intent("resume", match[1] or "")
    if match := re.fullmatch(
        r"(?:измени|поменяй) (?:правило )?(?:серии|серию) (.+?) с (.+?) (?:на )?((?:по |кажд|ежедневно).*)",
        value,
    ):
        rule = match[3]
        code = next(
            (
                key
                for key, pattern in zip(DAYS, WEEKDAY, strict=True)
                if re.fullmatch(r"(?:по|кажд(?:ый|ую|ое)) " + pattern, rule)
            ),
            None,
        )
        if rule in ("каждый день", "ежедневно"):
            code = "daily"
        if rule == "по будням":
            code = "workdays"
        if code:
            return Intent("rule", match[1], match[2], code)
    if match := re.fullmatch(
        r"перенеси (?:задачу |серию )?(.+?) (?:на |(?=через |в ))(.+)", value
    ):
        return Intent("move", match[1], match[2])
    if re.match(
        r"(?:перенеси|лучше|поставь .*паузу|возобнови серию|(?:измени|поменяй) .*сери|напомни .*еще раз)(?: |$)",
        value,
    ):
        return Intent("clarify")
    return None


def matches(task: Task, name: str) -> bool:
    words = re.findall(r"\w+", task.text.lower().replace("ё", "е"))
    terms = re.findall(r"\w+", name)
    return bool(terms) and all(
        word in words
        or (len(word) > 3 and word.endswith("е") and word[:-1] in words)
        or (
            len(word) > 3
            and word.endswith(("у", "ю"))
            and word[:-1] + ("а" if word.endswith("у") else "я") in words
        )
        for word in terms
    )


def find(
    db: Connection,
    session: TaskSession,
    request: Intent,
    epoch: int,
    message_id: int,
    sent: datetime,
    private: bool,
) -> list[UUID]:
    _database, vault, bot_id, owner_id = session
    if request.name or request.operation == "group":
        tasks = [
            doc.task
            for doc in scheduled(db, vault, (bot_id, owner_id))
            if doc.task
            and doc.task.status == "active"
            and (request.operation == "group" or matches(doc.task, request.name))
        ]
        return [
            task.id for task in sorted(tasks, key=lambda task: str(task.schedule.due))
        ]
    # A newer note, ambiguous selection or group breaks the single-task context.
    latest = db.execute(
        """SELECT created, message_id, CASE WHEN kind='task' AND answered AND private=%s
               THEN note_id END FROM telegram_captures
            WHERE bot_id=%s AND chat_id=%s AND message_id>%s AND message_id<%s
            AND NOT EXISTS (SELECT 1 FROM task_requests r WHERE r.bot_id=telegram_captures.bot_id
              AND r.owner_id=telegram_captures.chat_id AND r.message_id=telegram_captures.message_id)
            UNION ALL
            SELECT sent, message_id, CASE WHEN operation <> 'group' AND jsonb_array_length(targets)=1
               THEN (targets->0->>'id')::uuid END FROM task_requests
            WHERE bot_id=%s AND owner_id=%s AND epoch=%s AND message_id<%s
            ORDER BY message_id DESC LIMIT 1""",
        (
            private,
            bot_id,
            owner_id,
            epoch,
            message_id,
            bot_id,
            owner_id,
            epoch,
            message_id,
        ),
    ).fetchone()
    if (
        not latest
        or not latest[2]
        or not timedelta() <= sent - latest[0] <= timedelta(minutes=30)
    ):
        return []
    return [latest[2]]


def relevant(
    task: Task, operation: str, now: datetime, sent: datetime, prefs: Preferences
) -> list[Task]:
    if "series_id" not in task.properties:
        return [task] if operation in ("move", "group", "done", "remind") else []
    if operation in ("pause", "resume", "rule"):
        if not task.properties.get("missed_policy") or task.properties["repeat"] in (
            "completion",
            "until_done",
        ):
            return []
        return [task]
    active = [item for item in occurrences(task, now) if item.status == "active"]
    if operation == "group":
        zone = ZoneInfo(prefs.zone)
        return [
            item
            for item in active
            if item.schedule.due
            and (
                item.schedule.due.astimezone(zone).date()
                if isinstance(item.schedule.due, datetime)
                else item.schedule.due
            )
            <= sent.astimezone(zone).date()
        ]
    if operation in ("move", "single", "done", "future"):
        return active[:1]
    return []


def rule_start(
    timing: str, sent: datetime, zone: str, now: datetime, prefs: Preferences
) -> date:
    plan = parse_schedule(
        timing, sent, zone, now, clock=prefs.clock, next_week=prefs.next_week
    )
    start = date.fromisoformat(str(plan.get("due"))[:10])
    if start <= now.astimezone(ZoneInfo(zone)).date():
        raise Clarify()
    return start


def prepare(
    task: Task,
    request: Intent,
    sent: datetime,
    now: datetime,
    prefs: Preferences,
) -> tuple[Task, str]:
    operation, timing = request.operation, request.timing
    if operation == "done" and task.occurrence:
        return changed(
            task, change_occurrence(task, "completed", {}, now)
        ), "Завершить только этот экземпляр и отключить его напоминания"
    if operation == "done":
        return changed(
            task,
            {"status": "completed", "completed_at": now.astimezone(UTC).isoformat()},
        ), "Отметить выполненной и отключить напоминания"
    due = task.schedule.due
    zone = task.schedule.zone if "timezone" in task.properties else prefs.zone
    if operation == "rule":
        code = request.rule
        start = rule_start(timing, sent, zone, now, prefs)
        choices = rule_choices(task)
        if code not in choices:
            raise Clarify()
        updates = edit_series(
            task.properties,
            "MO" if code == "workdays" else code,
            start - timedelta(days=1),
        )
        if code == "workdays":
            updates["weekdays"] = list(DAYS[:5])
        return (
            changed(task, updates),
            f"Этот и последующие · с {start:%d.%m.%Y} · {choices[code]}. Сохранятся час, история, исключения и режим пропусков.",
        )
    if operation in ("pause", "resume"):
        local = now.astimezone(ZoneInfo(zone)).replace(tzinfo=None, microsecond=0)
        if operation == "pause":
            if timing:
                day = parse_schedule(
                    timing,
                    sent,
                    zone,
                    now,
                    clock=prefs.clock,
                    next_week=prefs.next_week,
                ).get("due")
                if not day or "T" in str(day):
                    raise Clarify()
                end = date.fromisoformat(str(day))
            else:
                end = sent.astimezone(ZoneInfo(zone)).date() + timedelta(days=7)
            if end <= local.date():
                raise Clarify()
            beginning = (
                local.isoformat()
                if isinstance(due, datetime)
                else local.date().isoformat()
            )
            periods = [*strings(task.properties, "pauses"), f"{beginning} {end}"]
            description = f"Пауза с подтверждения до начала {end:%d.%m.%Y}. Без сигналов и новых долгов."
        else:
            if not any(end > local for _, end in pauses(task.properties)):
                raise Clarify()
            periods = [
                f"{a.isoformat()} {min(b, local).isoformat()}"
                for a, b in pauses(task.properties)
                if a < local
            ]
            description = "Возобновить с подтверждения и снять будущие паузы. Прошедшие даты паузы не станут долгами."
        return changed(task, {"pauses": periods}), description
    if operation == "remind":
        plan = parse_schedule(
            timing, sent, zone, now, clock=prefs.clock, next_week=prefs.next_week
        )
        if "T" not in str(plan.get("due")):
            raise Clarify()
        moment = datetime.fromisoformat(str(plan["due"])).replace(tzinfo=ZoneInfo(zone))
        rules = list(
            dict.fromkeys(
                (*task.schedule.reminders, moment.astimezone(UTC).isoformat())
            )
        )
        result = changed(task, {"reminders": rules, "timezone": zone})
        return (
            result,
            "Добавить напоминание без переноса срока\n" + result.schedule.describe(now),
        )
    value = with_known_part(timing, due.isoformat()[:10] if due else None)
    changes = parse_schedule(
        value, sent, zone, now, clock=prefs.clock, next_week=prefs.next_week
    )
    if "due" not in changes:
        raise Clarify()
    if (
        operation == "group"
        and isinstance(due, datetime)
        and "T" not in str(changes["due"])
    ):
        changes["due"] = f"{changes['due']}T{due:%H:%M}"
    move_event(task, changes)
    if "reminders" in task.properties:
        changes["reminders"] = list(task.schedule.reminders)
    for field in ("snoozed_until", "snoozed_from"):
        if field in task.properties:
            changes[field] = None
    if task.occurrence:
        if changes.get("event_end") and not task.schedule.event_end:
            raise Clarify()
        moved = changed(task, change_occurrence(task, "apply", changes, now))
        proposed = schedule({**changes, "reminders": list(task.schedule.reminders)})
        return moved, "Перенести только этот экземпляр\n" + proposed.describe(now)
    result = changed(task, changes)
    return result, "Перенести\n" + result.schedule.describe(now)


def rule_choices(task: Task) -> dict[str, str]:
    choices = {
        k: v
        for k, v in series_choices(task.properties).items()
        if k in DAYS or k == "daily" or k.startswith("hours")
    }
    if "daily" in choices:
        choices["workdays"] = "По будням"
    return choices


def visible(db: Connection, session: TaskSession, task: Task) -> bool:
    try:
        if task.properties.get("private", False) is not False or not open_folder(
            session.vault, task.path.parent
        ):
            return False
        if "source_id" not in task.properties:
            return "source_link" not in task.properties
        return open_sources(
            session.vault,
            {UUID(str(task.properties["source_id"]))},
            db,
            (session.bot_id, session.owner_id),
        )
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        YAMLError,
        RecursionError,
        OverflowError,
    ):
        return False


def writable(session: TaskSession, task: Task) -> bool:
    with document_directory(session.vault, task.path) as directory:
        info = os.stat(task.path.name, dir_fd=directory, follow_symlinks=False)
        return bool(
            info.st_nlink == 1
            and info.st_mode & 0o222
            and os.fstat(directory).st_mode & 0o222
            and os.access(
                task.path.name, os.W_OK, dir_fd=directory, follow_symlinks=False
            )
            and os.access(".", os.W_OK, dir_fd=directory)
            and read_task(session.vault, task.path).raw == task.raw
        )


def journal_edits(
    session: TaskSession,
    files: dict[UUID, Task],
    edits: dict[UUID, Task],
    now: datetime,
) -> dict[UUID, UUID]:
    # The outer transaction holds the task locks and may roll back after rename.
    # Record hashes durably so startup can reconcile only files actually published.
    tokens = {key: uuid4() for key in edits}
    with psycopg.connect(session.database) as journal:
        for key, token in tokens.items():
            task = files[key]
            archive(journal, (session.bot_id, session.owner_id, key), task.raw)
            journal.execute(
                """INSERT INTO task_actions
                (token,bot_id,owner_id,task_id,path,version,action,clicked,target)
                VALUES (%s,%s,%s,%s,%s,%s,'context',%s,%s)""",
                (
                    token,
                    session.bot_id,
                    session.owner_id,
                    key,
                    str(task.path),
                    task.version,
                    now,
                    edits[key].version,
                ),
            )
    return tokens


def context_request(
    session: TaskSession,
    now: datetime,
    zone: str,
    *,
    text: str = "",
    message_id: int = 0,
    sent: datetime | None = None,
    callback: str = "",
    voice: bool = False,
) -> Reply | None:
    request = parse_request(text)
    if not callback and not request:
        return None
    database, vault, bot_id, owner_id = session
    owner = bot_id, owner_id
    clarify = Reply("Уточните задачу и срок. Откройте /tasks.")
    stale = Reply("Выбор устарел. Повторите запрос.")
    with psycopg.connect(database) as db:
        enabled, once = privacy_mode(db, *owner)
        mode = db.execute(
            "SELECT last_command FROM capture_privacy WHERE bot_id=%s AND owner_id=%s",
            owner,
        ).fetchone()
        assert mode
        epoch = mode[0]
        if request:
            assert sent
            registered = db.execute(
                """INSERT INTO task_requests(bot_id,owner_id,message_id,epoch,sent)
                  VALUES (%s,%s,%s,%s,%s)
                  ON CONFLICT (bot_id,owner_id,message_id) DO UPDATE SET token=NULL
                  WHERE %s AND task_requests.token IS NOT NULL AND task_requests.epoch=excluded.epoch""",
                (*owner, message_id, epoch, sent, voice),
            )
            if not registered.rowcount or message_id <= epoch:
                return stale
            if request.operation == "clarify":
                return clarify
            operation, timing = request.operation, request.timing
            ids = find(db, session, request, epoch, message_id, sent, enabled or once)
            previous = []
            action = ""
        else:
            _, identifier, action = callback.split(":", 2)
            row = db.execute(
                """UPDATE task_requests SET token=NULL
                  WHERE bot_id=%s AND owner_id=%s AND token=%s AND epoch=%s AND %s=ANY(choices)
                  RETURNING message_id,sent,operation,timing,targets""",
                (*owner, UUID(identifier), epoch, action),
            ).fetchone()
            if not row:
                return stale
            if action == "cancel":
                return Reply("Изменения отменены.")
            message_id, sent, operation, timing, previous = row
            if action in ("single", "future") or action.startswith("rule:"):
                operation = action
            request = Intent.from_choice(operation, timing)
            operation = request.operation
            if action.isdigit():
                if operation == "group" or len(previous) < 2:
                    return stale
                index = int(action) - 1
                if not 0 <= index < len(previous):
                    return stale
                previous = [previous[index]]
            ids = [UUID(item["id"]) for item in previous]
        assert sent
        prefs = read_preferences(db, *owner, zone, sent, message_id)
        for key in sorted(ids):
            db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (str(key),)
            )
        files = {
            doc.task.id: doc.task
            for doc in scheduled(db, vault, (bot_id, owner_id))
            if doc.task
        }
        targets = []
        tasks = []
        lines = []
        for key in ids:
            task = files.get(key)
            current = head(db, (*owner, key))
            if (
                not task
                or task.status != "active"
                or not current
                or blocked(current, task)
            ):
                if previous:
                    return stale
                continue
            if not enabled and not visible(db, session, task):
                if previous:
                    return stale
                continue
            candidates = relevant(task, operation, now, sent, prefs)
            if not candidates:
                if previous:
                    return stale
                continue
            targets.append(
                {
                    "id": str(key),
                    "version": task.version,
                    "path": str(task.path),
                    "occurrences": [item.occurrence for item in candidates],
                }
            )
            tasks.extend(candidates)
        if not tasks:
            return clarify
        edits: dict[UUID, Task] = {}
        choosing = len(tasks) > 1 and operation != "group"
        options = []
        for i, task in enumerate(tasks, 1):
            if choosing:
                lines.append(f"{i}. {task.text[:220]}\n{task.schedule.describe(now)}")
                options.append((str(i), f"Выбрать {i}"))
                continue
            if (
                operation == "move"
                and task.occurrence
                and task.properties.get("missed_policy")
                and task.properties["repeat"] not in ("completion", "until_done")
            ):
                lines.append(
                    f"{task.text[:220]}\n{task.schedule.describe(now)}\nПеренести этот экземпляр или выбрать правило для будущих дат?"
                )
                options = [
                    ("single", "Этот экземпляр"),
                    ("future", "Этот и последующие"),
                ]
                continue
            if operation == "future":
                try:
                    start = rule_start(timing, sent, task.schedule.zone, now, prefs)
                except ValueError:
                    return Reply("Укажите будущую дату изменения правила серии.")
                lines.append(
                    f"{task.text[:220]}\nНовое правило с {start:%d.%m.%Y}. Час серии сохранится."
                )
                options = [
                    ("rule:" + code, label)
                    for code, label in rule_choices(task).items()
                ]
                continue
            if task.id in edits:
                pending = edits[task.id]
                task = replace(task, raw=pending.raw, properties=pending.properties)
            updated, description = prepare(task, request, sent, now, prefs)
            edits[task.id] = updated
            lines.append(
                f"{task.text[:220]}\nСейчас · {task.schedule.describe(now)}{series_hint(task.properties)}\n{description}"
            )
        if action == "yes" and not options and targets == previous:
            if any(not writable(session, files[key]) for key in edits):
                return Reply("Проверьте права и версии файлов. Изменения не внесены.")
            tokens = journal_edits(session, files, edits, now)
            report = []
            failed = False
            remaining = []
            for task_id, updated in edits.items():
                task = files[task_id]
                try:
                    replace_document(vault, task.path, task.raw, updated.raw)
                    if read_task(vault, task.path).raw != updated.raw:
                        raise OSError("Concurrent task edit")
                except (OSError, ValueError, YAMLError):
                    failed = True
                    # An interrupted rename may already have published the new
                    # version. Only offer a retry for an intact original.
                    try:
                        intact = read_task(vault, task.path).raw == task.raw
                    except (OSError, ValueError, YAMLError):
                        intact = False
                    if intact:
                        remaining.append(str(task_id))
                    status = "без изменений" if intact else "сверьте версию"
                else:
                    finish_action(db, *owner, tokens[task_id], updated, now)
                    status = "сохранено"
                report.append(f"{task.text[:150]} · {status}")
            if failed:
                retry = uuid4()
                remaining_targets = [row for row in targets if row["id"] in remaining]
                db.execute(
                    """UPDATE task_requests SET targets=%s,token=%s,choices=ARRAY['retry','cancel']
                    WHERE bot_id=%s AND owner_id=%s AND message_id=%s""",
                    (Jsonb(remaining_targets), retry, *owner, message_id),
                )
                return Reply(
                    "Изменения внесены частично.\n" + "\n".join(report),
                    buttons(retry, [("retry", "Повторить оставшиеся")])
                    if remaining_targets
                    else None,
                )
            return Reply(
                "Изменения сохранены.",
                events=tuple(t.id for t in edits.values() if t.schedule.event_end),
            )
        token = uuid4()
        if not options:
            options = [("yes", "Подтвердить")]
        db.execute(
            """UPDATE task_requests SET operation=%s,timing=%s,targets=%s,token=%s,choices=%s
                WHERE bot_id=%s AND owner_id=%s AND message_id=%s""",
            (
                request.encoded(),
                timing,
                Jsonb(targets),
                token,
                ["cancel", *(code for code, _ in options)],
                *owner,
                message_id,
            ),
        )
        title = (
            "Задачи изменились. Проверьте заново."
            if action == "yes"
            else "Выберите задачу."
            if choosing
            else "Проверьте изменения."
        )
        if operation == "group":
            title += f"\nАктивные разовые задачи и открытые экземпляры до {sent.astimezone(ZoneInfo(prefs.zone)):%d.%m.%Y} включительно. Без пауз и спорных версий."
            if not enabled:
                title += " Только открытые для внешней обработки задачи."
        return Reply(
            ("🔒 " if enabled else "") + title + "\n\n" + "\n\n".join(lines),
            buttons(token, options),
        )
