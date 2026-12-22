import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb

from second_brain.dates import (
    NATURAL_DAY,
    Clarify,
    with_known_part,
)
from second_brain.intent import ACTION
from second_brain.personal_time import normalized
from second_brain.recognition import confirm_time, time_candidate
from second_brain.reminder_rules import (
    split_reminders,
)
from second_brain.reminders import reconcile
from second_brain.task_planning import TaskTiming
from second_brain.task_versions import Connection, remember
from second_brain.tasks import InvalidTask, read_task, schedule
from second_brain.vault import AmbiguousNote, WriteFailure, save_document


def instructions(text: str) -> list[str]:
    # Require independent actions, so a list of objects, hours or reminders
    # cannot silently become a list of tasks.
    if not re.search(r"[,;\n]", text):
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
    timing: TaskTiming
    defaults: dict[str, list[str]]

    def parse(self, text: str, day: str | None, correction: str | None = None) -> Entry:
        main, requested = split_reminders(text)
        try:
            if not correction and (candidate := time_candidate(main)):
                raise confirm_time(main, candidate, None, self.timing)
            plan = self.timing.plan(
                with_known_part(main, day),
                with_known_part(correction, day) if correction else None,
            )
            if self.timing.apply_reminders(plan, main, requested, self.defaults):
                raise Clarify(
                    prompt="Уточните категорию или перечислите напоминания в строке."
                )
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
            if (
                before.plan.get("event_end")
                and not entry.plan.get("event_end")
                and not entry.warning
            ):
                try:
                    if (
                        "due" not in entry.plan
                        or "T" not in str(entry.plan["due"])
                        or entry.plan.get("due_kind")
                    ):
                        raise Clarify()
                    moved = datetime.fromisoformat(str(entry.plan["due"]))
                    finish = schedule(before.plan).event_finish(moved)
                    entry.plan["event_end"] = finish.isoformat(timespec="minutes")
                except Clarify as error:
                    entry.warning = str(error)
            if entry.warning:
                entry.plan = before.plan
            elif not entry.plan:
                entry = self.parse(correction, before.known)
        else:
            entry = self.parse(correction, before.known)
        entry.original = before.original
        return entry

    def check_deadlines(self, entries: list[Entry]) -> None:
        for entry in entries:
            due = schedule(entry.plan).due
            if due and (
                due < self.timing.now
                if isinstance(due, datetime)
                else due < self.timing.now.astimezone(ZoneInfo(self.timing.zone)).date()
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
    voice_reply: UUID | None,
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
                    "voice_reply": str(voice_reply) if voice_reply else None,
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
                "Ответьте на любую часть этого вопроса. Укажите только время или новую формулировку поручения со сроком."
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
    events: tuple[UUID, ...] = ()


@dataclass
class Progress:
    ids: list[str]
    saved: int = 0
    audio_link: str | None = None

    def receipt(
        self, identifier: UUID, private: bool, *, notify: bool = True
    ) -> BatchReceipt:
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
            identifier,
            "\n".join(lines),
            complete,
            partial=not complete,
            events=tuple(UUID(value) for value in self.ids)
            if complete and notify
            else (),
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
    if not progress.audio_link and (link := original_audio(False)):
        progress.audio_link = link
        db.execute(
            "UPDATE telegram_captures SET plan=%s WHERE note_id=%s",
            (Jsonb(asdict(progress)), identifier),
        )
    for index in range(progress.saved, len(rows)):
        entry = rows[index]
        task_id = UUID(progress.ids[index])
        properties = dict(
            entry.plan,
            batch_id=str(identifier),
            original_message=original,
            original_text=entry.original,
        )
        if progress.audio_link:
            properties["audio_link"] = progress.audio_link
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
                    batch=CASE WHEN %s THEN 'true'::jsonb ELSE batch END,
                    pending_text=CASE WHEN %s THEN NULL ELSE pending_text END,voice_retry=NULL WHERE note_id=%s""",
                    (
                        index + 1,
                        index + 1 == len(rows),
                        index + 1 == len(rows),
                        identifier,
                    ),
                )
            progress.saved += 1
        except (WriteFailure, AmbiguousNote, InvalidTask, OSError, psycopg.Error):
            break
    return progress.receipt(identifier, private)
