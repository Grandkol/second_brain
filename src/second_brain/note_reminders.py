"""Plan a separate one-off task against a verified note version."""

from datetime import datetime, time, timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import psycopg
from aiogram.types import InlineKeyboardMarkup, Message

from second_brain.article_documents import check_identity, source_link
from second_brain.article_paths import TASKS
from second_brain.dates import Clarify, local_time, parse_schedule
from second_brain.notes import Note, View, button, note_buttons, read_note
from second_brain.preferences import read_preferences
from second_brain.privacy import open_folder, privacy_mode
from second_brain.reminders import reconcile
from second_brain.task_actions import action_buttons
from second_brain.task_versions import Connection, TaskSession, remember
from second_brain.tasks import read_task, schedule
from second_brain.vault import publish_file, task_markdown


def initialize_reminders(db: Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS note_reminders (
        token uuid PRIMARY KEY, bot_id bigint NOT NULL, owner_id bigint NOT NULL,
        note_id uuid NOT NULL, version text NOT NULL, created timestamptz NOT NULL,
        zone text NOT NULL, private boolean NOT NULL, prompt_id bigint,
        state text NOT NULL DEFAULT 'choose', due timestamp, publication bytea
    )""")


def title(note: Note) -> str:
    subject = " ".join(note.text.split())[:120]
    return "Вернуться к заметке" + (" «" + subject + "»" if subject else "")


PROMPT = "Ответьте на это сообщение датой и временем. Например, «завтра в 14:30»."
STALE = View("Этот выбор закрыт. Проверьте /tasks.")


def remember_time(session: TaskSession, token: UUID, prompt: int) -> None:
    with psycopg.connect(session.database) as db:
        db.execute(
            "UPDATE note_reminders SET prompt_id=%s WHERE token=%s AND state='custom'",
            (prompt, token),
        )


def answer_time(
    db: Connection, session: TaskSession, message: Message, now: datetime, zone: str
) -> View | None:
    question = message.reply_to_message
    assert question is not None
    owner = session.bot_id, session.owner_id
    row = db.execute(
        """SELECT token,note_id,state,private FROM note_reminders
        WHERE bot_id=%s AND owner_id=%s AND prompt_id=%s FOR UPDATE""",
        (*owner, question.message_id),
    ).fetchone()
    if not row:
        return STALE if question.text == PROMPT else None
    token, note_id, state, private = row
    if (
        state != "custom"
        or not question.from_user
        or question.from_user.id != session.bot_id
        or question.chat.id != session.owner_id
        or question.chat.type != "private"
        or question.forward_origin
        or message.forward_origin
    ):
        return STALE
    prefs = read_preferences(db, *owner, zone, message.date, message.message_id)
    try:
        plan = parse_schedule(
            message.text or "",
            message.date,
            prefs.zone,
            now,
            next_week=prefs.next_week,
            clock=prefs.clock,
        )
        due = schedule(plan).due
        if not isinstance(due, datetime) or due <= now or plan.get("event_end"):
            raise Clarify()
    except (ValueError, OverflowError):
        return View("Уточните один будущий срок. Ответьте ещё раз на исходный вопрос.")
    note = read_note(db, session, note_id)
    enabled, once = privacy_mode(db, *owner)
    if once:
        db.execute(
            "UPDATE capture_privacy SET once=false WHERE bot_id=%s AND owner_id=%s AND last_command<%s",
            (*owner, message.message_id),
        )
    private = private or enabled or once or note.private
    db.execute(
        """UPDATE note_reminders SET state='review',zone=%s,due=%s,private=%s,version=%s WHERE token=%s""",
        (prefs.zone, due.replace(tzinfo=None), private, note.version, token),
    )
    return View(
        ("🔒 " if private else "")
        + f"{title(note)}\n\nСрок · {due:%d.%m.%Y %H:%M}\nНапоминание в срок",
        InlineKeyboardMarkup(
            inline_keyboard=[
                [button("Создать задачу", "confirm", token)],
                [button("Отмена", "abort", token)],
            ]
        ),
    )


def private_task(db: Connection, session: TaskSession, note: Note) -> bool:
    try:
        private_folder = not open_folder(session.vault, TASKS)
    except FileNotFoundError:
        private_folder = False
    return (
        note.private
        or private_folder
        or privacy_mode(db, session.bot_id, session.owner_id)[0]
    )


def reminder(
    db: Connection,
    session: TaskSession,
    identifier: UUID,
    action: str,
    now: datetime,
    zone: str,
) -> View:
    owner = session.bot_id, session.owner_id
    if action == "remind":
        note = read_note(db, session, identifier)
        zone = read_preferences(db, *owner, zone).zone
        token = uuid4()
        private = private_task(db, session, note)
        db.execute(
            """INSERT INTO note_reminders(token,bot_id,owner_id,note_id,version,created,zone,private)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (token, *owner, identifier, note.version, now, zone, private),
        )
        tomorrow = now.astimezone(ZoneInfo(zone)).date() + timedelta(days=1)
        return View(
            ("🔒 " if private else "")
            + f"{title(note)}\n\nСоздам отдельную задачу со ссылкой на заметку. Исходный текст сохранится без изменений.\n\nКогда напомнить? Завтра — {tomorrow:%d.%m.%Y}",
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [button("Завтра в 10:00", "morning", token)],
                    [button("Завтра в 18:00", "evening", token)],
                    [
                        button("Своё время", "custom", token),
                        button("Отмена", "abort", token),
                    ],
                ]
            ),
        )
    row = db.execute(
        """SELECT note_id,version,created,zone,state,due,private FROM note_reminders
        WHERE bot_id=%s AND owner_id=%s AND token=%s FOR UPDATE""",
        (*owner, identifier),
    ).fetchone()
    if not row or row[4] in ("closed", "saved", "publishing"):
        return STALE
    note_id, version, created, zone, state, due, private = row
    if action == "abort":
        db.execute(
            "UPDATE note_reminders SET state='closed' WHERE token=%s", (identifier,)
        )
        return View("Напоминание отменено.", note_buttons(note_id))
    if state != ("review" if action == "confirm" else "choose"):
        return STALE
    if action == "custom":
        db.execute(
            "UPDATE note_reminders SET state='custom' WHERE token=%s", (identifier,)
        )
        return View(
            PROMPT,
            InlineKeyboardMarkup(
                inline_keyboard=[[button("Отмена", "abort", identifier)]]
            ),
            reminder=identifier,
        )
    note = read_note(db, session, note_id)
    if note.version != version or (not private and private_task(db, session, note)):
        db.execute(
            "UPDATE note_reminders SET state='closed' WHERE token=%s", (identifier,)
        )
        return View(
            "Заметка изменилась. Сверьте текст и выберите срок заново.",
            note_buttons(note_id),
        )
    location = ZoneInfo(zone)
    if not due:
        day = created.astimezone(location).date()
        if day != now.astimezone(location).date():
            return View("День изменился. Выберите новый срок.", note_buttons(note_id))
        due = datetime.combine(
            day + timedelta(days=1), time(10 if action == "morning" else 18)
        )
    if local_time(due, location) <= now:
        return View("Время прошло. Выберите новый срок.", note_buttons(note_id))
    fields = {
        "id": str(identifier),
        "source": "telegram",
        "created": created.isoformat(),
        "type": "task",
        "status": "active",
        "private": private,
        "source_id": str(note_id),
        "source_link": source_link(session.vault, note.path),
        "due": due.isoformat(timespec="minutes"),
        "timezone": zone,
        "reminders": ["due"],
    }
    raw = task_markdown(fields, title(note)).encode()
    # Freeze the exact bytes before publishing. A restart can verify the same
    # file even if the click fell on the previous calendar day.
    db.execute(
        "UPDATE note_reminders SET state='publishing',publication=%s WHERE token=%s",
        (raw, identifier),
    )
    db.commit()
    return publish(db, session, identifier, now)


def pending_reminders(session: TaskSession) -> list[UUID]:
    with psycopg.connect(session.database) as db:
        return [
            row[0]
            for row in db.execute(
                "SELECT token FROM note_reminders WHERE bot_id=%s AND owner_id=%s AND state='publishing'",
                (session.bot_id, session.owner_id),
            )
            if isinstance(row[0], UUID)
        ]


def publish(
    db: Connection, session: TaskSession, identifier: UUID, now: datetime
) -> View:
    owner = session.bot_id, session.owner_id
    row = db.execute(
        """SELECT note_id,version,private,publication FROM note_reminders
        WHERE bot_id=%s AND owner_id=%s AND token=%s AND state='publishing' FOR UPDATE""",
        (*owner, identifier),
    ).fetchone()
    if not row:
        return STALE
    note_id, version, private, raw = row
    note = read_note(db, session, note_id)
    if note.version != version or (not private and private_task(db, session, note)):
        return View(
            "Заметка или доступ изменились. Запись задачи не подтверждена. Сверьте файлы в Obsidian."
        )
    target = TASKS / f"Задача {identifier}.md"
    check_identity(session.vault, target, identifier)
    publish_file(session.vault, target, raw)
    task = read_task(session.vault, target)
    if (
        task.raw != raw
        or read_note(db, session, note_id).version != version
        or (not private and private_task(db, session, note))
    ):
        raise OSError("Unverified publication")
    remember(db, (*owner, identifier), task)
    reconcile(db, *owner, task, now)
    db.execute(
        "UPDATE note_reminders SET state='saved',publication=NULL WHERE token=%s",
        (identifier,),
    )
    return View(
        ("🔒 " if private else "")
        + "✅ Задача сохранена\n\n"
        + task.text
        + "\n"
        + f"Срок · {task.schedule.due:%d.%m.%Y %H:%M}\nНапоминание в срок",
        action_buttons(db, *owner, task, [("open", "Открыть задачу")]),
    )
