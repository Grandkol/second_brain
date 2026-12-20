from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb

from second_brain.dates import Clarify, has_deadline, keep_interval, with_known_part
from second_brain.intent import local_intent
from second_brain.personal_time import DEFAULT_CLOCK, PersonalClock
from second_brain.preferences import (
    initialize_preferences,
    read_preferences,
    reminder_preferences,
    voice_retention,
)
from second_brain.privacy import initialize_privacy, privacy_mode, shareable
from second_brain.recognition import (
    Fast,
    Proposal,
    confirm_time,
    needs_recognition,
    recognize,
    time_candidate,
)
from second_brain.reminder_rules import (
    ReminderQuestion,
    categories,
    correct_reminder,
    needs_hour,
    requested_rules,
    split_reminders,
)
from second_brain.reminders import initialize_queue, reconcile
from second_brain.series import parse_task_schedule
from second_brain.task_actions import initialize_actions
from second_brain.task_batches import (
    BatchReceipt,
    Entry,
    Planning,
    Progress,
    instructions,
    preview,
    publish,
)
from second_brain.task_context import initialize_context
from second_brain.task_versions import Connection, remember
from second_brain.tasks import DEFAULT_ZONE, InvalidTask, read_task, schedule
from second_brain.vault import (
    AmbiguousNote,
    DocumentKind,
    WriteFailure,
    attach_audio,
    note_markdown,
    read_document,
    save_document,
)


class MessageKey(NamedTuple):
    bot_id: int
    chat_id: int
    message_id: int


class Capture(NamedTuple):
    created: datetime
    text: str
    kind: DocumentKind
    zone: str = DEFAULT_ZONE
    classify: bool = False
    reply_to: int | None = None


def initialize(database: str) -> None:
    with psycopg.connect(database) as db:
        initialize_queue(db)
        initialize_actions(db)
        initialize_context(db)
        initialize_preferences(db)
        initialize_privacy(db)
        db.execute("""
            CREATE TABLE IF NOT EXISTS telegram_captures (
                bot_id bigint NOT NULL,
                chat_id bigint NOT NULL,
                message_id bigint NOT NULL,
                note_id uuid NOT NULL UNIQUE,
                created timestamptz NOT NULL,
                pending_text text,
                answered boolean NOT NULL DEFAULT false,
                PRIMARY KEY (bot_id, chat_id, message_id),
                CHECK (NOT answered OR pending_text IS NULL)
            )
        """)
        # Captures registered before /task always represent notes.
        db.execute("""
            ALTER TABLE telegram_captures
            ADD COLUMN IF NOT EXISTS voice_file text,
            ADD COLUMN IF NOT EXISTS voice_failed_at timestamptz,
            ADD COLUMN IF NOT EXISTS voice_retry uuid,
            ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'note'
            CHECK (kind IN ('note', 'task')),
            ADD COLUMN IF NOT EXISTS zone text NOT NULL DEFAULT 'Europe/Moscow',
            ADD COLUMN IF NOT EXISTS plan jsonb,
            ADD COLUMN IF NOT EXISTS batch jsonb,
            ADD COLUMN IF NOT EXISTS personal_clock jsonb NOT NULL DEFAULT '{}',
            ADD COLUMN IF NOT EXISTS category_plan jsonb,
            ADD COLUMN IF NOT EXISTS reminder_prompt jsonb,
            ADD COLUMN IF NOT EXISTS next_week boolean NOT NULL DEFAULT false,
            ADD COLUMN IF NOT EXISTS prompt uuid,
            ADD COLUMN IF NOT EXISTS known_part text,
            ADD COLUMN IF NOT EXISTS day_options text[] NOT NULL DEFAULT '{}',
            ADD COLUMN IF NOT EXISTS prompt_text text,
            ADD COLUMN IF NOT EXISTS previous_prompt_ids bigint[] NOT NULL DEFAULT '{}',
            ADD COLUMN IF NOT EXISTS prompt_ids bigint[] NOT NULL DEFAULT '{}',
            ADD COLUMN IF NOT EXISTS chosen_at timestamptz,
            ADD COLUMN IF NOT EXISTS classify boolean NOT NULL DEFAULT false,
            ADD COLUMN IF NOT EXISTS source_id uuid,
            ADD COLUMN IF NOT EXISTS source_name text,
            ADD COLUMN IF NOT EXISTS reply_to bigint,
            ADD COLUMN IF NOT EXISTS private boolean NOT NULL DEFAULT false
        """)


def unanswered(database: str, bot_id: int, owner_id: int) -> list[int]:
    with psycopg.connect(database) as db:
        rows = db.execute(
            """
            SELECT message_id FROM telegram_captures
            WHERE bot_id = %s AND chat_id = %s AND NOT answered AND voice_retry IS NULL
              AND (voice_file IS NULL OR pending_text IS DISTINCT FROM '')
              AND (plan IS NOT NULL OR cardinality(prompt_ids)=0)
            ORDER BY message_id
            """,
            (bot_id, owner_id),
        )
        return [row[0] for row in rows]


class Cancelled:
    pass


class Question(NamedTuple):
    token: UUID
    text: str
    intent: bool = False
    categories: tuple[str, ...] = ()
    options: tuple[str, ...] = ()
    buttons: tuple[tuple[str, str], ...] = ()


def prompt_key(
    database: str, bot_id: int, owner_id: int, token: UUID
) -> MessageKey | None:
    with psycopg.connect(database) as db:
        row = db.execute(
            """SELECT message_id FROM telegram_captures
            WHERE bot_id=%s AND chat_id=%s AND prompt=%s""",
            (bot_id, owner_id, token),
        ).fetchone()
        return MessageKey(bot_id, owner_id, row[0]) if row else None


def reply_key(
    database: str, bot_id: int, owner_id: int, message_id: int
) -> tuple[int, UUID | None] | None:
    with psycopg.connect(database) as db:
        row = db.execute(
            """SELECT message_id,CASE WHEN %s=ANY(prompt_ids) THEN prompt END
            FROM telegram_captures WHERE bot_id=%s AND chat_id=%s AND NOT classify
            AND %s=ANY(prompt_ids || previous_prompt_ids)""",
            (message_id, bot_id, owner_id, message_id),
        ).fetchone()
        return (row[0], row[1]) if row else None


def mark_prompt(database: str, question: Question, message_id: int) -> None:
    with psycopg.connect(database) as db:
        db.execute(
            """UPDATE telegram_captures SET prompt_ids=array_append(prompt_ids,%s) WHERE prompt=%s AND plan IS NULL""",
            (message_id, question.token),
        )


class PartialPublication(Exception):
    def __init__(self, source_id: UUID, task_id: UUID) -> None:
        self.source_id = source_id
        self.task_id = task_id


def verify_source(
    vault: Path, name: str, source_id: UUID, created: datetime, text: str, private: bool
) -> None:
    try:
        if (
            read_document(vault, Path("Inbox") / name)
            == note_markdown(source_id, created, text, private).encode()
        ):
            return
    except OSError:
        pass
    raise AmbiguousNote(source_id)


class Publication(NamedTuple):
    document_id: UUID
    kind: DocumentKind
    name: str | None
    properties: dict[str, object]
    source_id: UUID | None
    source_name: str | None
    notice: str = ""


def register_capture(db: Connection, key: MessageKey, payload: Capture | None) -> bool:
    """Return whether the original message was already registered."""
    resume = True
    if payload is not None:
        current = read_preferences(
            db, key.bot_id, key.chat_id, payload.zone, payload.created, key.message_id
        )
        payload = payload._replace(zone=current.zone)
        # Commit the original payload before any file operation.
        with db.transaction():
            enabled, once = privacy_mode(db, key.bot_id, key.chat_id)
            inserted = db.execute(
                """
                INSERT INTO telegram_captures
                    (bot_id, chat_id, message_id, note_id, created, pending_text, kind, zone, classify, reply_to, private, next_week, personal_clock)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (bot_id, chat_id, message_id) DO NOTHING
                """,
                (
                    *key,
                    uuid4(),
                    *payload,
                    enabled or once,
                    current.next_week,
                    Jsonb(current.clock._asdict()),
                ),
            )
            resume = inserted.rowcount == 0
            if once and not resume:
                db.execute(
                    "UPDATE capture_privacy SET once=false WHERE bot_id=%s AND owner_id=%s",
                    (key.bot_id, key.chat_id),
                )
    return resume


def choose_schedule(
    pending: str,
    created: datetime,
    zone: str,
    now: datetime,
    correction: str | None,
    proposal: Proposal | None,
    candidate: str | None,
    *,
    next_week: bool = False,
    clock: PersonalClock = DEFAULT_CLOCK,
) -> dict[str, object]:
    main, _ = split_reminders(pending)
    if candidate and not correction:
        raise confirm_time(
            main, candidate, proposal, created, zone, now, next_week, clock
        )
    if correction:
        correction = keep_interval(main, correction)
    properties = parse_task_schedule(
        main, created, zone, now, correction, next_week=next_week, clock=clock
    )
    if not properties and proposal and proposal.when:
        raise Clarify()
    if (
        correction
        and "due" in properties
        and "event_end" not in properties
        and has_deadline(main)
    ):
        properties["due_kind"] = "deadline"
    if correction and not properties:
        raise Clarify()
    return properties


def capture_message(
    database: str,
    vault: Path,
    key: MessageKey,
    payload: Capture | None,
    now: datetime,
    token: UUID | None = None,
    correction: str | None = None,
    choice: str | None = None,
    fast: Fast | None = None,
    transcript: str | None = None,
    spool: Path | None = None,
) -> Publication | BatchReceipt | Question | Cancelled | None:
    with psycopg.connect(database, autocommit=True) as db:
        # Session close releases the lock, including on failure. Hash collisions
        # only serialize unrelated messages. The complete key identifies each row.
        db.execute(
            "SELECT pg_advisory_lock(hashtextextended(%s, 0))",
            (f"{key.bot_id}:{key.chat_id}:{key.message_id}",),
        )
        resume = register_capture(db, key, payload)
        if transcript is not None:
            resume = not db.execute(
                """UPDATE telegram_captures SET pending_text=%s
               WHERE bot_id=%s AND chat_id=%s AND message_id=%s
               AND voice_file IS NOT NULL AND pending_text=''""",
                (transcript, *key),
            ).rowcount
        row = db.execute(
            """
            SELECT note_id, created, pending_text, kind, zone,plan,prompt,prompt_text,classify,source_id,source_name,private,reply_to,category_plan,next_week,day_options,personal_clock,known_part,reminder_prompt,batch,prompt_ids,voice_file,voice_retry,voice_failed_at FROM telegram_captures
            WHERE bot_id = %s AND chat_id = %s AND message_id = %s
            """,
            key,
        ).fetchone()
        if row is None:
            raise psycopg.DatabaseError("Missing capture")
        (
            document_id,
            created,
            pending,
            kind,
            zone,
            plan,
            prompt,
            prompt_text,
            classify,
            source_id,
            source_name,
            private,
            reply_to,
            category_plan,
            next_week,
            options,
            personal_clock,
            known_part,
            reminder_prompt,
            batch,
            prompt_ids,
            voice_file,
            voice_retry,
            voice_failed_at,
        ) = row
        if transcript is not None and resume:
            return None
        if voice_retry or (
            voice_file
            and (
                not spool
                or pending == ""
                or (voice_failed_at and now - voice_failed_at >= timedelta(hours=24))
            )
        ):
            return None

        def original(note: bool) -> str | None:
            if not voice_file:
                return None
            retention = voice_retention(
                db, key.bot_id, key.chat_id, created, key.message_id
            )
            if retention == "всегда" or (note and retention == "заметки"):
                return attach_audio(vault, spool, document_id)
            return None

        clock = PersonalClock(**personal_clock)
        if (
            token
            and token == prompt
            and choice == "abort"
            and plan is None
            and pending is not None
        ):
            db.execute(
                """UPDATE telegram_captures
                SET pending_text=NULL,prompt=NULL,batch=NULL,answered=true,category_plan=NULL,reminder_prompt=NULL
                WHERE note_id=%s""",
                (document_id,),
            )
            return Cancelled()
        parts = (
            instructions(pending)
            if pending
            and (classify or kind == "task")
            and not prompt
            and plan is None
            and source_id is None
            else []
        )
        if batch or parts:
            if (token and token != prompt) or (not token and prompt_ids):
                return None
            if plan and pending is None:
                return Progress(**plan).receipt(document_id, private)
            mode, _ = privacy_mode(db, key.bot_id, key.chat_id)
            if batch and not plan and mode != batch["mode"]:
                return BatchReceipt(
                    document_id,
                    "Для работы со списком вернитесь в прежний режим приватности.",
                    False,
                )
            private = private or not shareable(
                db, vault, key.bot_id, key.chat_id, reply_to
            )
            planning = Planning(
                created,
                zone,
                now,
                next_week,
                clock,
                reminder_preferences(
                    db, key.bot_id, key.chat_id, created, key.message_id
                ),
            )
            entries = (
                [Entry(**item) for item in batch["items"]]
                if batch
                else planning.entries(parts)
            )
            if not plan:
                planning.check_deadlines(entries)
            editing = batch["editing"] if batch else None
            if choice and choice.startswith("edit"):
                editing = int(choice[4:])
                if not 1 <= editing <= len(entries):
                    return None
            elif correction and editing is not None:
                entries[editing - 1] = planning.edit(entries[editing - 1], correction)
                editing = None
            elif plan or (
                choice == "create"
                and editing is None
                and not any(row.warning for row in entries)
            ):
                return publish(
                    db,
                    vault,
                    (key.bot_id, key.chat_id),
                    document_id,
                    pending,
                    entries,
                    private,
                    created,
                    now,
                    Progress(**plan) if plan else None,
                    original,
                )
            elif token and choice != "create":
                return None
            prompt, text, buttons = preview(
                db, document_id, entries, private, now, editing, mode
            )
            return Question(prompt, text, buttons=tuple(buttons))
        if choice and (choice.startswith("edit") or choice == "create"):
            return None
        if token and choice and choice.startswith("day"):
            index = int(choice[3:])
            if not 0 <= index < len(options):
                return None
            correction, choice = options[index], None
        if token and (
            token != prompt or plan is not None or classify != (choice is not None)
        ):
            return None
        if pending is None:
            if classify or kind == "task" and plan is None:
                return None
            return Publication(
                document_id, kind, None, {"private": private}, source_id, source_name
            )

        def allowed() -> bool:
            return shareable(db, vault, key.bot_id, key.chat_id, reply_to)

        local_kind = local_intent(pending) if classify else kind
        candidate = (
            time_candidate(split_reminders(pending)[0])
            if fast and (classify or kind == "task")
            else None
        )
        if candidate and classify and local_kind == "note":
            local_kind = local_intent(candidate)
        notice = ""
        proposal = None
        if not private:
            if (
                fast
                and not resume
                and (classify or kind == "task")
                and needs_recognition(pending, local_kind, candidate)
            ):
                proposal, notice = recognize(
                    fast, pending, created, zone, now, allowed, next_week, clock
                )
            if not allowed():
                proposal = None
                private = True
                db.execute(
                    "UPDATE telegram_captures SET private=true WHERE note_id=%s",
                    (document_id,),
                )
        lock = "🔒 " if private else ""
        if classify:
            kind = choice or (None if prompt else local_kind)
            if proposal and local_kind == "note":
                kind = None if proposal.kind == "unclear" else proposal.kind
            if kind is None:
                if not prompt:
                    prompt = uuid4()
                    db.execute(
                        "UPDATE telegram_captures SET prompt=%s WHERE note_id=%s",
                        (prompt, document_id),
                    )
                return Question(
                    prompt, lock + notice + "Что сделать с сообщением?", intent=True
                )
            if kind == "both":
                kind = "task"
                source_id = uuid4()
            db.execute(
                """UPDATE telegram_captures SET classify=false, kind=%s, source_id=%s,
                prompt=NULL, prompt_ids='{}' WHERE note_id=%s""",
                (kind, source_id, document_id),
            )
            prompt = token = None
        properties: dict[str, object] = plan or {}
        if kind == "task" and plan is None:
            if token is None or correction is not None:
                if prompt and token is None and category_plan is None:
                    return Question(prompt, prompt_text, options=tuple(options))
                try:
                    main, requested = split_reminders(pending)
                    if reminder_prompt and correction:
                        requested = correct_reminder(
                            reminder_prompt["items"],
                            reminder_prompt["index"],
                            correction,
                        )
                        properties = reminder_prompt["plan"]
                    elif correction and known_part and not category_plan:
                        correction = with_known_part(correction, known_part)
                    properties = (
                        properties
                        or category_plan
                        or choose_schedule(
                            pending,
                            created,
                            zone,
                            now,
                            correction,
                            proposal,
                            candidate,
                            next_week=next_week,
                            clock=clock,
                        )
                    )
                    matches = (
                        ["крайний срок"]
                        if properties.get("due_kind") == "deadline"
                        else categories(main)
                    )
                    if category_plan or reminder_prompt:
                        saved_due = schedule(properties).due
                        if isinstance(saved_due, datetime) and saved_due < now:
                            raise Clarify(saved_due.date(), past=True)
                        if (
                            saved_due
                            and not isinstance(saved_due, datetime)
                            and saved_due < now.astimezone(ZoneInfo(zone)).date()
                        ):
                            raise Clarify(saved_due, past=True)
                    if requested:
                        due = schedule(properties).due
                        if not due:
                            raise Clarify()
                        properties["reminders"] = requested_rules(
                            requested,
                            due,
                            created,
                            zone,
                            now,
                            next_week=next_week,
                            clock=clock,
                        )
                    elif (
                        "due" in properties
                        and matches
                        and properties.get("repeat") != "until_done"
                    ):
                        category = matches[0]
                        if len(matches) > 1:
                            category = (
                                (correction or "").strip().lower()
                                if category_plan
                                else ""
                            )
                            if category not in matches:
                                question = Question(
                                    prompt if category_plan else uuid4(),
                                    lock + "Выберите категорию напоминаний",
                                    categories=tuple(matches),
                                )
                                db.execute(
                                    """UPDATE telegram_captures SET prompt=%s,prompt_text=%s,
                                    category_plan=%s,day_options='{}',previous_prompt_ids=previous_prompt_ids || prompt_ids,prompt_ids='{}' WHERE note_id=%s""",
                                    (
                                        question.token,
                                        question.text,
                                        Jsonb(properties),
                                        document_id,
                                    ),
                                )
                                return question
                        defaults = reminder_preferences(
                            db, key.bot_id, key.chat_id, created, key.message_id
                        )
                        exact = isinstance(schedule(properties).due, datetime)
                        properties["reminders"] = [
                            rule
                            for rule in defaults[category]
                            if exact or not needs_hour(rule)
                        ]
                    schedule(properties)
                    if proposal and "series_id" in properties:
                        notice += proposal.suggestion()
                except Clarify as error:
                    question = Question(
                        uuid4(),
                        f"{lock}{notice}{error}"
                        + (f" · {zone}" if zone != DEFAULT_ZONE else "")
                        + (
                            "\n\nОтветьте временем напоминания, например «в 11:00»."
                            if isinstance(error, ReminderQuestion)
                            else "\n\nДля другой даты ответьте «28 числа» или ГГГГ-ММ-ДД. Если день известен, ответьте только временем, например «в 7» или «18:00»."
                        ),
                        options=error.choices,
                    )
                    db.execute(
                        """UPDATE telegram_captures SET prompt=%s,prompt_text=%s,
                        category_plan=NULL,reminder_prompt=%s,known_part=%s,day_options=%s,previous_prompt_ids=previous_prompt_ids || prompt_ids,
                        prompt_ids='{}' WHERE note_id=%s""",
                        (
                            question.token,
                            question.text,
                            Jsonb(
                                {
                                    "plan": properties,
                                    "items": error.items,
                                    "index": error.index,
                                }
                            )
                            if isinstance(error, ReminderQuestion)
                            else None,
                            error.known or known_part,
                            list(question.options),
                            document_id,
                        ),
                    )
                    return question
            # Preserve the selected schedule across a crash between file and database commits.
            db.execute(
                """UPDATE telegram_captures SET plan=%s,category_plan=NULL,reminder_prompt=NULL,chosen_at=%s WHERE note_id=%s""",
                (Jsonb(properties), now, document_id),
            )
        if private:
            properties["private"] = True
        audio = original(kind == "note" or source_id is not None)
        if audio:
            if kind == "task":
                properties["audio_link"] = audio
            if kind == "note":
                pending += f"\n\n!{audio}"
        source_text = pending + (f"\n\n!{audio}" if audio and source_id else "")
        if source_id:
            if source_name is None:
                source_name = save_document(
                    vault,
                    created,
                    source_text,
                    source_id,
                    resume=resume,
                    properties=properties,
                )
                try:
                    db.execute(
                        "UPDATE telegram_captures SET source_name=%s WHERE note_id=%s",
                        (source_name, document_id),
                    )
                except psycopg.Error as error:
                    raise PartialPublication(source_id, document_id) from error
            else:
                verify_source(
                    vault, source_name, source_id, created, source_text, private
                )
            properties["source_id"] = str(source_id)
            properties["source_link"] = f"[[Inbox/{Path(source_name).stem}]]"
        try:
            name = save_document(
                vault,
                created,
                pending,
                document_id,
                kind=kind,
                resume=resume,
                properties=properties,
            )
            try:
                task = (
                    read_task(vault, Path("Inbox") / name) if kind == "task" else None
                )
            except (InvalidTask, OSError):
                raise AmbiguousNote(document_id) from None
            if task and (
                task.id != document_id
                or task.status != "active"
                or task.properties.get("private", False) is not private
                or task.text != pending.replace("\r\n", "\n")
                or task.schedule != schedule(properties)
                or task.properties.get("source_id") != properties.get("source_id")
                or task.properties.get("source_link") != properties.get("source_link")
            ):
                raise AmbiguousNote(document_id)
            if source_id:
                verify_source(
                    vault, source_name, source_id, created, source_text, private
                )
            with db.transaction():
                if task:
                    remember(db, (key.bot_id, key.chat_id, task.id), task)
                    reconcile(db, key.bot_id, key.chat_id, task, now)
                db.execute(
                    "UPDATE telegram_captures SET pending_text = NULL WHERE note_id = %s",
                    (document_id,),
                )
        except (WriteFailure, psycopg.Error, AmbiguousNote) as error:
            if source_id and not (
                isinstance(error, AmbiguousNote) and error.note_id == source_id
            ):
                raise PartialPublication(source_id, document_id) from error
            raise
        return Publication(
            document_id, kind, name, properties, source_id, source_name, notice
        )


def mark_answered(database: str, document_id: UUID) -> None:
    with psycopg.connect(database) as db:
        db.execute(
            "UPDATE telegram_captures SET answered = true WHERE note_id = %s",
            (document_id,),
        )
