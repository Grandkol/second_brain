import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb

from second_brain.dates import NATURAL_DAY, Clarify, with_known_part
from second_brain.intent import ACTION, local_intent
from second_brain.personal_time import PersonalClock, normalized
from second_brain.reminder_rules import (
    categories,
    needs_hour,
    requested_rules,
    split_reminders,
)
from second_brain.reminders import reconcile
from second_brain.series import parse_task_schedule
from second_brain.task_versions import Connection, remember
from second_brain.tasks import InvalidTask, read_task, schedule
from second_brain.vault import AmbiguousNote, WriteFailure, save_document


def instructions(text: str) -> list[str]:
    # Require independent actions, so a list of objects, hours or reminders
    # cannot silently become a list of tasks.
    if not re.search(r"[,;\n]", text) or local_intent(text) != "task":
        return []
    parts = []
    start = 0
    for separator in re.finditer(r"[,;\n]+", text):
        following = re.split(r"[,;\n]", text[separator.end() :], maxsplit=1)[0]
        if not re.search(ACTION, normalized(following)) or re.match(
            r"напомни(?:ть)?\b", normalized(following)
        ):
            continue
        parts.append(text[start : separator.start()].strip())
        start = separator.end()
    if not parts or not re.search(ACTION, normalized(parts[0])):
        return []
    return [*parts, text[start:].strip()]


@dataclass
class Entry:
    original: str
    text: str
    plan: dict[str, object]
    warning: str = ""
    known: str | None = None


@dataclass(frozen=True)
class Planning:
    created: datetime
    zone: str
    now: datetime
    next_week: bool
    clock: PersonalClock
    defaults: dict[str, list[str]]

    def parse(self, text: str, day: str | None, correction: str | None = None) -> Entry:
        main, requested = split_reminders(text)
        try:
            plan = parse_task_schedule(
                with_known_part(correction or main, day),
                self.created,
                self.zone,
                self.now,
                next_week=self.next_week,
                clock=self.clock,
            )
            due = schedule(plan).due
            if requested:
                if not due:
                    raise Clarify()
                plan["reminders"] = requested_rules(
                    requested,
                    due,
                    self.created,
                    self.zone,
                    self.now,
                    next_week=self.next_week,
                    clock=self.clock,
                )
            elif due and plan.get("repeat") != "until_done":
                matches = (
                    ["крайний срок"]
                    if plan.get("due_kind") == "deadline"
                    else categories(main)
                )
                if len(matches) > 1:
                    raise Clarify(
                        prompt="Уточните категорию или перечислите напоминания в строке."
                    )
                if matches:
                    plan["reminders"] = [
                        rule
                        for rule in self.defaults[matches[0]]
                        if isinstance(due, datetime) or not needs_hour(rule)
                    ]
            schedule(plan)
            return Entry(
                text, text, plan, known=str(plan["due"])[:10] if "due" in plan else None
            )
        except Clarify as error:
            return Entry(text, text, {}, str(error), error.known or day)

    def edit(self, before: Entry, correction: str) -> Entry:
        if (
            not re.search(ACTION, normalized(correction))
            and not split_reminders(correction)[1]
        ):
            entry = self.parse(before.text, before.known, correction)
            if not entry.plan and not entry.warning:
                entry = self.parse(correction, before.known)
        else:
            entry = self.parse(correction, before.known)
        entry.original = before.original
        return entry

    def check_deadlines(self, entries: list[Entry]) -> None:
        for entry in entries:
            due = schedule(entry.plan).due
            if due and (
                due < self.now
                if isinstance(due, datetime)
                else due < self.now.astimezone(ZoneInfo(self.zone)).date()
            ):
                entry.warning = str(Clarify(due, past=True))

    def entries(self, parts: list[str]) -> list[Entry]:
        entries = []
        day = None
        for text in parts:
            entry = self.parse(text, day)
            if re.search(NATURAL_DAY, normalized(text)):
                day = entry.known
            entries.append(entry)
        return entries


def preview(
    db: Connection,
    identifier: UUID,
    rows: list[Entry],
    private: bool,
    now: datetime,
    editing: int | None,
    mode: bool,
) -> tuple[UUID, str, list[tuple[str, str]]]:
    token = uuid4()
    db.execute(
        """UPDATE telegram_captures SET batch=%s,private=%s,prompt=%s,
           classify=false,kind='task',previous_prompt_ids=previous_prompt_ids || prompt_ids,
           prompt_ids='{}' WHERE note_id=%s""",
        (
            Jsonb(
                {
                    "items": [asdict(row) for row in rows],
                    "editing": editing,
                    "mode": mode,
                }
            ),
            private,
            token,
            identifier,
        ),
    )
    lock = "🔒 " if private else ""
    if editing is not None:
        return (
            token,
            (
                f"{lock}Строка {editing} · {rows[editing - 1].text}\n\n"
                "Ответьте на это сообщение новой формулировкой поручения вместе со сроком."
            ),
            [("abort", "Отмена")],
        )
    lines = [lock + "Проверьте список задач"]
    buttons = []
    for index, entry in enumerate(rows, 1):
        details = entry.warning or schedule(entry.plan).describe(now)
        lines.append(f"{index}. {entry.text}\n{details}")
        buttons.append((f"edit{index}", f"Изменить {index}"))
    if not any(row.warning for row in rows):
        buttons.append(("create", "Создать все"))
    buttons.append(("abort", "Отмена"))
    return token, "\n\n".join(lines), buttons


@dataclass(frozen=True)
class BatchReceipt:
    identifier: UUID
    text: str
    complete: bool
    partial: bool = False


@dataclass
class Progress:
    ids: list[str]
    saved: int = 0

    def receipt(self, identifier: UUID, private: bool) -> BatchReceipt:
        complete = self.saved == len(self.ids)
        lines = [
            ("🔒 " if private else "")
            + ("Задачи сохранены" if complete else "Список сохранён частично")
        ]
        for index, task_id in enumerate(self.ids, 1):
            if index <= self.saved:
                status = "сохранена"
            elif index == self.saved + 1:
                status = "запись не подтверждена"
            else:
                status = "ожидает"
            lines.append(f"{index}. {status} · {task_id}")
        if not complete:
            lines.append(
                "Проверьте хранилище и подключение к базе данных. Сохраните все версии и перезапустите бота."
            )
        return BatchReceipt(
            identifier, "\n".join(lines), complete, partial=not complete
        )


def publish(
    db: Connection,
    vault: Path,
    owner: tuple[int, int],
    identifier: UUID,
    original: str,
    rows: list[Entry],
    private: bool,
    created: datetime,
    now: datetime,
    progress: Progress | None,
    original_audio: Callable[[bool], str | None],
) -> BatchReceipt:
    resume = progress is not None
    if not progress:
        # Commit all identities before the first file, including pending rows.
        progress = Progress([str(uuid4()) for _ in rows])
        db.execute(
            """UPDATE telegram_captures SET plan=%s,private=%s,prompt=NULL,chosen_at=%s,
            previous_prompt_ids=previous_prompt_ids || prompt_ids,prompt_ids='{}' WHERE note_id=%s""",
            (Jsonb(asdict(progress)), private, now, identifier),
        )
    audio_link = original_audio(False)
    for index in range(progress.saved, len(rows)):
        entry = rows[index]
        task_id = UUID(progress.ids[index])
        properties = dict(
            entry.plan,
            batch_id=str(identifier),
            original_message=original,
            original_text=entry.original,
        )
        if audio_link:
            properties["audio_link"] = audio_link
        if private:
            properties["private"] = True
        try:
            name = save_document(
                vault,
                created,
                entry.text,
                task_id,
                kind="task",
                properties=properties,
                resume=resume,
            )
            task = read_task(vault, Path("Inbox") / name)
            if (
                task.id != task_id
                or task.status != "active"
                or task.text != entry.text.replace("\r\n", "\n")
                or task.schedule != schedule(entry.plan)
                or any(task.properties.get(k) != v for k, v in properties.items())
            ):
                raise AmbiguousNote(task_id)
            with db.transaction():
                remember(db, (*owner, task_id), task)
                reconcile(db, *owner, task, now)
                db.execute(
                    """UPDATE telegram_captures SET plan=jsonb_set(plan,'{saved}',to_jsonb(%s::int)),
                    pending_text=CASE WHEN %s THEN NULL ELSE pending_text END WHERE note_id=%s""",
                    (index + 1, index + 1 == len(rows), identifier),
                )
            progress.saved += 1
        except (WriteFailure, AmbiguousNote, InvalidTask, OSError, psycopg.Error):
            break
    return progress.receipt(identifier, private)
