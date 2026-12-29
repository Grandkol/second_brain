"""Owner-scoped conversation lists and versioned Telegram controls."""

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import psycopg
from aiogram import Bot
from aiogram.types import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup

from second_brain import chat_policy
from second_brain.ai import AI
from second_brain.privacy import privacy_mode
from second_brain.task_versions import Connection
from second_brain.tasks import fit

RENAME = "Ответьте на это сообщение новым названием диалога."
STALE = "Действие устарело. Откройте /chats заново."


def initialize(db: Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS chat_dialogues(
          id uuid PRIMARY KEY, bot_id bigint NOT NULL,owner_id bigint NOT NULL,
          private boolean NOT NULL,title text,active boolean NOT NULL DEFAULT true,
          pinned boolean NOT NULL DEFAULT false,updated timestamptz NOT NULL,
          revision bigint NOT NULL DEFAULT 0, position bigint GENERATED ALWAYS AS IDENTITY);
        ALTER TABLE chat_dialogues ADD COLUMN IF NOT EXISTS personalize boolean NOT NULL DEFAULT true;
        ALTER TABLE chat_dialogues ADD COLUMN IF NOT EXISTS memory_revision bigint NOT NULL DEFAULT 0;
        CREATE TABLE IF NOT EXISTS chat_grants(
          bot_id bigint,owner_id bigint,category text,PRIMARY KEY(bot_id,owner_id,category));
        CREATE UNIQUE INDEX IF NOT EXISTS active_dialogue ON chat_dialogues(bot_id,owner_id,private) WHERE active;
        CREATE TABLE IF NOT EXISTS chat_controls(
          token uuid PRIMARY KEY, conversation uuid REFERENCES chat_dialogues(id) ON DELETE CASCADE,
          revision bigint NOT NULL, action text NOT NULL, message_id bigint, expires timestamptz NOT NULL);
        CREATE TABLE IF NOT EXISTS chat_receipts(
          bot_id bigint,owner_id bigint,message_id bigint,
          turn_id uuid REFERENCES chat_turns(id) ON DELETE SET NULL,
          response boolean NOT NULL DEFAULT false,
          PRIMARY KEY(bot_id,owner_id,message_id,response));
    """)


def activate(
    db: Connection, ai: AI, private: bool, identifier: UUID | None = None
) -> UUID:
    db.execute(
        "UPDATE chat_dialogues SET active=false WHERE bot_id=%s AND owner_id=%s AND private=%s AND active",
        (*ai.owner[:2], private),
    )
    if identifier:
        db.execute(
            "UPDATE chat_dialogues SET active=true WHERE id=%s AND bot_id=%s AND owner_id=%s AND private=%s",
            (identifier, *ai.owner[:2], private),
        )
    else:
        identifier = uuid4()
        db.execute(
            "INSERT INTO chat_dialogues(id,bot_id,owner_id,private,updated) VALUES (%s,%s,%s,%s,%s)",
            (identifier, *ai.owner[:2], private, ai.clock()),
        )
    return identifier


def current(db: Connection, ai: AI, private: bool) -> UUID | None:
    row = db.execute(
        "SELECT id FROM chat_dialogues WHERE bot_id=%s AND owner_id=%s AND private=%s AND active",
        (*ai.owner[:2], private),
    ).fetchone()
    return row[0] if row else None


def start(ai: AI, message_id: int) -> str | None:
    with psycopg.connect(ai.session.database) as db:
        mode, _ = privacy_mode(db, *ai.owner[:2])
        if db.execute(
            "INSERT INTO chat_receipts VALUES (%s,%s,%s,NULL) ON CONFLICT DO NOTHING",
            (*ai.owner[:2], message_id),
        ).rowcount:
            activate(db, ai, mode)
            return ("🔒 " if mode else "") + "Новый диалог. Пришлите вопрос."
    return None


@dataclass
class Panel:
    text: str
    rows: list[list[InlineKeyboardButton]] = field(default_factory=list)
    tokens: list[UUID] = field(default_factory=list)
    turn: UUID | None = None

    def add(
        self,
        db: Connection,
        ai: AI,
        identifier: UUID,
        revision: int,
        *buttons: tuple[str, str],
    ) -> None:
        row = []
        for label, action in buttons:
            token = uuid4()
            self.tokens.append(token)
            db.execute(
                "INSERT INTO chat_controls VALUES (%s,%s,%s,%s,NULL,%s)",
                (
                    token,
                    identifier,
                    revision,
                    action,
                    ai.clock() + timedelta(minutes=15),
                ),
            )
            if action != "title":
                row.append(
                    InlineKeyboardButton(
                        text=label, callback_data=f"dialogue:{token.hex}"
                    )
                )
        if row:
            self.rows.append(row)

    async def send(self, bot: Bot, ai: AI) -> None:
        markup = (
            ForceReply(force_reply=True)
            if self.text == RENAME
            else InlineKeyboardMarkup(inline_keyboard=self.rows)
            if self.rows
            else None
        )
        sent = await bot.send_message(
            ai.session.owner_id, self.text, reply_markup=markup
        )

        def bind() -> None:
            with psycopg.connect(ai.session.database) as db:
                db.execute(
                    "UPDATE chat_controls SET message_id=%s WHERE token=ANY(%s::uuid[])",
                    (sent.message_id, self.tokens),
                )

        if self.tokens:
            await asyncio.to_thread(bind)


def listing(ai: AI, offset: int = 0) -> Panel:
    with psycopg.connect(ai.session.database) as db:
        mode, _ = privacy_mode(db, *ai.owner[:2])
        if not chat_policy.ready(db, ai):
            return Panel(chat_policy.PAUSED)
        rows = db.execute(
            """SELECT id,title,pinned,updated,active,revision FROM chat_dialogues
            WHERE bot_id=%s AND owner_id=%s AND private=%s
            ORDER BY pinned DESC,updated DESC,position DESC LIMIT 6 OFFSET %s""",
            (*ai.owner[:2], mode, offset),
        ).fetchall()
        excluded = chat_policy.roots(db, ai)
        panel = Panel("🔒 Диалоги" if mode else "Диалоги")
        if not rows:
            panel.text += "\nВ этом режиме ещё нет диалога. Задайте вопрос через /ask."
        for number, (identifier, title, pinned, stamp, active, revision) in enumerate(
            rows[:5], offset + 1
        ):
            suffix = f" {number}" if len(rows) > 1 or offset else ""
            date = stamp.astimezone(ZoneInfo(ai.zone))
            hidden = identifier in excluded
            panel.text += (
                f"\n{number}. {'📌 ' if pinned else ''}{title or 'Новый диалог'} · {date:%d.%m.%Y}"
                + (" · текущий" if active else "")
                + (" · Не используется" if hidden else "")
            )
            panel.add(
                db,
                ai,
                identifier,
                revision,
                (
                    ("Просмотреть" if hidden else "Продолжить") + suffix,
                    "view:0" if hidden else "open",
                ),
                ("Переименовать" + suffix, "rename"),
            )
            panel.add(
                db,
                ai,
                identifier,
                revision,
                (("Открепить" if pinned else "Закрепить") + suffix, "pin"),
                (
                    ("Вернуть" if hidden else "Забыть") + suffix,
                    "restore" if hidden else "forget",
                ),
                ("Удалить" + suffix, "delete"),
            )
            if active:
                last = db.execute(
                    "SELECT id FROM chat_turns WHERE conversation=%s ORDER BY message_id DESC LIMIT 1",
                    (identifier,),
                ).fetchone()
                if last:
                    panel.turn = last[0]
        if len(rows) > 5:
            panel.add(db, ai, rows[0][0], rows[0][5], ("Ещё", f"page:{offset + 5}"))
        return panel


def remove(db: Connection, identifier: UUID, ai: AI) -> None:
    chat_policy.erase(db, ai, [identifier])
    db.execute(
        "UPDATE chat_journal SET erased=array_append(erased,%s) WHERE bot_id=%s AND owner_id=%s",
        (identifier, *ai.owner[:2]),
    )
    chat_policy.save(db, ai)


def choose(
    ai: AI, message_id: int, token: UUID | None = None, title: str = ""
) -> Panel | int:
    with psycopg.connect(ai.session.database) as db:
        ai.lock(db)
        mode, _ = privacy_mode(db, *ai.owner[:2])
        if not chat_policy.ready(db, ai):
            return Panel(chat_policy.PAUSED)
        row = db.execute(
            """SELECT d.id,d.title,d.revision,c.action FROM chat_controls c
            JOIN chat_dialogues d ON d.id=c.conversation AND c.revision=d.revision
            WHERE c.message_id=%s AND c.expires>%s AND d.bot_id=%s AND d.owner_id=%s
            AND d.private=%s AND (c.token=%s OR (%s AND action='title')) FOR UPDATE""",
            (message_id, ai.clock(), *ai.owner[:2], mode, token, token is None),
        ).fetchone()
        if not row:
            return Panel(STALE)
        identifier, name, revision, action = row
        db.execute(
            "DELETE FROM chat_controls WHERE message_id=%s AND conversation=%s",
            (message_id, identifier),
        )
        if action.startswith("memory:"):
            from second_brain import chat_memory

            return chat_memory.choose(db, ai, mode, identifier, action)
        if action.startswith("page:"):
            return int(action.split(":")[1])
        if action == "rename":
            panel = Panel(RENAME)
            panel.add(db, ai, identifier, revision, ("", "title"))
            return panel
        if action == "title":
            db.execute(
                "UPDATE chat_dialogues SET title=%s,revision=revision+1 WHERE id=%s",
                (fit(" ".join(title.split()), 60), identifier),
            )
            return Panel("Название изменено. Открыть /chats.")
        if action == "pin":
            db.execute(
                "UPDATE chat_dialogues SET pinned=NOT pinned,revision=revision+1 WHERE id=%s",
                (identifier,),
            )
            return 0
        if action in ("forget", "restore"):
            chat_policy.update(db, ai, [identifier], restore=action == "restore")
            return Panel(
                "Диалог снова используется."
                if action == "restore"
                else "Не используется. Переписка доступна в /chats."
            )
        if action.startswith("view:"):
            return originals(db, ai, identifier, revision, int(action.split(":")[1]))
        if action == "delete":
            return deletion(db, ai, identifier, name, revision)
        if action == "confirm":
            remove(db, identifier, ai)
            return Panel("Диалог удалён. Открыть /chats.")
        if action == "cancel":
            return Panel("Удаление отменено.")
        activate(db, ai, mode, identifier)
        turns = db.execute(
            "SELECT id FROM chat_turns WHERE conversation=%s ORDER BY message_id DESC LIMIT 1",
            (identifier,),
        ).fetchone()
        return Panel(
            "Текущий диалог · " + (name or "Новый диалог"),
            turn=turns[0] if turns else None,
        )


def originals(
    db: Connection, ai: AI, identifier: UUID, revision: int, offset: int
) -> Panel:
    view = Panel("Не используется · исходная переписка")
    rows = db.execute(
        "SELECT question,content FROM chat_turns WHERE conversation=%s ORDER BY message_id DESC LIMIT 2 OFFSET %s",
        (identifier, offset),
    ).fetchall()
    if rows:
        question, content = rows[0]
        view.text += "\n" + fit(question, 2100)
        if answer := content.get("answer"):
            view.text += "\nAI · " + fit(answer, 1400)
    if len(rows) > 1:
        view.add(db, ai, identifier, revision, ("Ранее", f"view:{offset + 1}"))
    if offset:
        view.add(db, ai, identifier, revision, ("Позже", f"view:{offset - 1}"))
    return view


def deletion(
    db: Connection, ai: AI, identifier: UUID, name: str | None, revision: int
) -> Panel:
    from second_brain.search_documents import scan

    panel = Panel(
        f"Удалить диалог «{name or 'Новый диалог'}»? История, связанные ответы и служебные копии исчезнут. Отдельные заметки, напоминания и расходы сохранятся. Сообщения Telegram и данные у провайдера остаются, резервные копии уходят по ротации."
    )
    ids = {str(k) for k in chat_policy.dependents(db, ai, {identifier})}
    for doc in scan(db, ai.session).documents.values():
        linked = doc.fields.get("chat_turn_ids")
        if isinstance(linked, list) and any(str(k) in ids for k in linked):
            panel.text += "\nОстанется · " + fit(doc.title, 120)
            if len(panel.text) > 3100:
                panel.text += "\nСписок сокращён."
                break
    panel.add(
        db,
        ai,
        identifier,
        revision,
        ("Подтвердить удаление", "confirm"),
        ("Отмена", "cancel"),
    )
    return panel
