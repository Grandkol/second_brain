"""A dispatcher owns its short-lived conversation, including in-memory speech."""

import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import psycopg
from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from second_brain import chat_memory, chat_model, chat_sources, chat_web
from second_brain.ai import AI, restricted
from second_brain.ai_provider import Object
from second_brain.chat_history import Turn
from second_brain.privacy import privacy_mode
from second_brain.task_versions import Connection
from second_brain.tasks import fit
from second_brain.voice import Speech

START = re.compile(r"(?i)(?:/temporary|не запоминай этот разговор[.!]?)")
ENDED = "Временный диалог завершён. Обычная история сохранена."
INTRO = "Временный диалог · реплики исчезнут после 30 минут бездействия или перезапуска. Обычный вопрос может уйти модели. Для локального режима включите 🔒 /private_on."
TTL = timedelta(minutes=30)


@dataclass
class Session:
    expires: datetime
    id: UUID = field(default_factory=uuid4)
    replies: dict[int, Turn | None] = field(default_factory=dict)
    previous: Turn | None = None
    pending: Turn | None = None
    timer: asyncio.TimerHandle | None = None


def claim(
    ai: AI, message: Message, start: bool, active: bool
) -> tuple[int, bool, bool] | None:
    with psycopg.connect(ai.session.database) as db:
        state = ai.lock(db) if active or start else None
        owner = ai.owner[:2]
        if not active and not start:
            if db.execute(
                """SELECT 1 FROM chat_receipts WHERE bot_id=%s AND owner_id=%s AND turn_id IS NULL
                AND ((message_id=%s AND NOT response) OR (message_id=%s AND response))""",
                (
                    *owner,
                    message.message_id,
                    message.reply_to_message.message_id
                    if message.reply_to_message
                    else None,
                ),
            ).fetchone():
                return None
            return (-1, False, False)
        mode, once = privacy_mode(db, *owner)
        if not db.execute(
            "INSERT INTO chat_receipts VALUES(%s,%s,%s,NULL) ON CONFLICT DO NOTHING",
            (*owner, message.message_id),
        ).rowcount:
            return None
        if once and not start:
            db.execute(
                "UPDATE capture_privacy SET once=false WHERE bot_id=%s AND owner_id=%s",
                owner,
            )
        assert state
        return state.revision, mode, mode or once or bool(message.external_reply)


class Temporary:
    def __init__(self) -> None:
        self.active: Session | None = None

    def stop(self) -> None:
        if self.active and self.active.timer:
            self.active.timer.cancel()
        self.active = None

    def live(self, ai: AI, session: Session) -> bool:
        return self.active is session and ai.clock() < session.expires

    async def show(
        self,
        bot: Bot,
        ai: AI,
        session: Session,
        text: str,
        progress: int | None = None,
        *,
        approval: bool = False,
    ) -> int:
        rows = [
            [
                InlineKeyboardButton(
                    text="Завершить", callback_data="temp:end:" + session.id.hex
                )
            ]
        ]
        if approval and session.pending:
            rows.insert(
                0,
                [
                    InlineKeyboardButton(
                        text="Продолжить",
                        callback_data="temp:pay:" + session.pending.id.hex,
                    )
                ],
            )
        markup = InlineKeyboardMarkup(inline_keyboard=rows)
        if progress is not None:
            await bot.edit_message_text(
                text,
                chat_id=ai.session.owner_id,
                message_id=progress,
                reply_markup=markup,
            )
            return progress
        sent = await bot.send_message(ai.session.owner_id, text, reply_markup=markup)
        session.replies[sent.message_id] = None

        def bind() -> None:
            with psycopg.connect(ai.session.database) as db:
                db.execute(
                    "INSERT INTO chat_receipts VALUES(%s,%s,%s,NULL,true) ON CONFLICT DO NOTHING",
                    (*ai.owner[:2], sent.message_id),
                )

        await asyncio.to_thread(bind)
        return sent.message_id

    async def handle(
        self,
        bot: Bot,
        ai: AI,
        message: Message,
        speech: Speech | None,
        registered: Callable[[], None] | None,
    ) -> bool:
        text = (message.text or "").strip()
        if not self.active and (message.forward_origin or message.forward_date):
            return False
        command = text.split(maxsplit=1)[0] if text else ""
        start = bool(START.fullmatch(text))
        if self.active and not self.live(ai, self.active):
            self.stop()
            if not start and (not text.startswith("/") or command == "/ask"):
                await bot.send_message(ai.session.owner_id, ENDED)
                return True
        if (
            self.active
            and text.startswith("/")
            and not start
            and not chat_model.ASK.fullmatch(text)
        ):
            if text == "/new":
                self.stop()
            elif command in ("/note", "/task", "/save_chat"):
                await bot.send_message(
                    ai.session.owner_id,
                    "Чтобы сохранить отдельный результат, завершите временный диалог и пришлите /note с выбранным текстом.",
                )
                return True
            return False
        decision = await asyncio.to_thread(
            claim, ai, message, start, self.active is not None
        )
        if not decision:
            return True
        revision, mode, private = decision
        if revision < 0:
            return False
        if start:
            self.stop()
            self.active = Session(ai.clock() + TTL)
        session = self.active
        if not session:
            return True
        session.expires = ai.clock() + TTL
        if session.timer:
            session.timer.cancel()
        session.timer = asyncio.get_running_loop().call_later(
            TTL.total_seconds(), self.stop
        )
        session.pending = None
        if start:
            await self.show(bot, ai, session, ("🔒 " if mode else "") + INTRO)
            return True
        if registered:
            registered()
        progress = await self.show(
            bot,
            ai,
            session,
            "Временный диалог · "
            + ("Принял голосовое…" if message.voice else "Думаю…"),
        )
        if message.voice and speech:
            try:
                stream = await bot.download(message.voice.file_id)
                text = (
                    await asyncio.to_thread(speech.transcribe, stream.read())
                    if stream
                    else ""
                )
            except (OSError, ValueError, RuntimeError):
                text = ""
        if not self.live(ai, session):
            return True
        if ask := chat_model.ASK.fullmatch(text):
            text = ask[1]
        if (
            not text
            or message.forward_date
            or message.forward_origin
            or chat_web.quoted(message)
            or restricted(text)
            or chat_sources.SECRET.search(text)
        ):
            await self.show(
                bot,
                ai,
                session,
                "Пришлите вопрос текстом без секретов и пересылок.",
                progress,
            )
            return True
        kind, question = chat_model.model_kind(text)
        previous = session.previous
        private = private or bool(chat_memory.PREFERENCE.fullmatch(question))
        follow = bool(
            re.match(r"(?i)^(?:а |почему|подробнее|объясни подробнее)", question)
        )
        if message.reply_to_message:
            previous = session.replies.get(message.reply_to_message.message_id)
            follow = True
            private = private or previous is None or previous.mode != mode
        if previous and previous.mode == mode and follow:
            private = private or previous.private
        content: Object = {
            "kind": kind,
            "revision": revision,
            "test": ai.owner[2],
            "refs": [],
            "intent": chat_sources.intent(question),
            "partial": False,
        }
        if (
            follow
            and previous
            and previous.mode == mode
            and previous.private == private
        ):
            content["bases"] = (
                previous.content.get("bases", []) + previous.content["refs"]
            )
            content["summary"] = "Тема · " + fit(previous.question, 220)
            content["previous"] = fit(previous.question, 220)
        turn = Turn(
            uuid4(),
            session.id,
            ai.clock(),
            message.message_id,
            question,
            private,
            mode,
            "pending",
            progress,
            content,
        )
        content.update(
            await asyncio.to_thread(chat_sources.select, ai, turn, temporary=True)
        )
        await self.respond(bot, ai, session, turn)
        return True

    async def respond(
        self, bot: Bot, ai: AI, session: Session, turn: Turn, *, approved: bool = False
    ) -> None:
        def active(db: Connection) -> bool:
            return (
                self.live(ai, session)
                and privacy_mode(db, *ai.owner[:2])[0] == turn.mode
            )

        content = {k: v for k, v in turn.content.items() if k != "approval"}
        result = await asyncio.to_thread(
            chat_model.generate, ai, turn, content, approved=approved, temporary=active
        )
        if not self.live(ai, session):
            return

        def resolve() -> list[str] | None:
            with psycopg.connect(ai.session.database) as db:
                state = ai.lock(db)
                if not active(db) or state.revision != turn.content["revision"]:
                    return None
                docs = chat_sources.current(db, ai, result)
                if docs is None:
                    return None
                return [
                    ("🔒 " if r["private"] else "")
                    + fit(docs[UUID(r["id"])].title, 80)
                    + " · "
                    + fit(chat_sources.fragment(docs[UUID(r["id"])], r), 220)
                    for r in result["refs"][:5]
                ]

        excerpts = await asyncio.to_thread(resolve)
        if not self.live(ai, session):
            return
        assert turn.progress
        if excerpts is None:
            await self.show(
                bot,
                ai,
                session,
                "Источники или доступ изменились. Задайте вопрос заново.",
                turn.progress,
            )
            return
        title = ("🔒 " if turn.private else "") + "Временный диалог"
        if "approval" in result:
            session.pending = replace(turn, content=result)
            await self.show(
                bot,
                ai,
                session,
                f"{title} · Максимум ${result['approval']['maximum']} · Остаток ${result['remaining']}",
                turn.progress,
                approval=True,
            )
            return
        session.previous = replace(
            turn,
            private=turn.private or any(r["private"] for r in result["refs"]),
            content=result,
        )
        session.replies[turn.progress] = session.previous
        body = "\n".join(
            str(result[k])
            for k in ("summary", "answer", "notice", "cost")
            if result.get(k)
        )
        body = "\n".join([body, *excerpts])
        await self.show(
            bot,
            ai,
            session,
            title + "\n" + fit(body or "В доступных материалах ответа нет.", 3200),
            turn.progress,
        )

    async def choose(self, bot: Bot, ai: AI, message_id: int, data: str) -> None:
        session = self.active
        if session and self.live(ai, session) and message_id in session.replies:
            if (
                session.pending
                and message_id == session.pending.progress
                and data == "temp:pay:" + session.pending.id.hex
            ):
                turn, session.pending = session.pending, None
                await self.respond(bot, ai, session, turn, approved=True)
                return
            if data == "temp:end:" + session.id.hex:
                self.stop()
                await bot.send_message(ai.session.owner_id, ENDED)
                return
        await bot.send_message(ai.session.owner_id, "Действие устарело.")
