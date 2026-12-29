import asyncio
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from second_brain.delivery import (
    Capture,
    MessageKey,
    draft_reply,
    protect_draft,
    register_capture,
)
from second_brain.privacy import shareable
from second_brain.vault import WriteFailure, private_directory, read_audio, store_audio


@dataclass(frozen=True)
class Speech:
    directory: Path
    transcribe: Callable[[bytes], str]

    def validate(self, vault: Path) -> None:
        if self.directory.is_relative_to(vault) or vault.is_relative_to(self.directory):
            raise OSError("Audio cache overlaps Vault")
        with private_directory(self.directory):
            pass

    def clean(self, database: str, bot_id: int, owner_id: int, now: datetime) -> None:
        with psycopg.connect(database) as db:
            rows = db.execute(
                """UPDATE telegram_captures SET voice_file=NULL,voice_retry=NULL,
                answered=answered OR (pending_text IS NOT NULL AND (batch IS NULL OR plan IS NULL)),
                pending_text=CASE WHEN batch IS NOT NULL AND plan IS NOT NULL THEN pending_text END,
                batch=CASE WHEN plan IS NOT NULL THEN batch END,prompt=NULL
                WHERE bot_id=%s AND chat_id=%s AND voice_file IS NOT NULL AND
                (pending_text IS NULL OR voice_failed_at + interval '24 hours' <= %s)
                RETURNING note_id""",
                (bot_id, owner_id, now),
            )
            if rows.rowcount:
                with private_directory(self.directory) as folder:
                    for (identifier,) in rows:
                        try:
                            os.unlink(identifier.hex + ".ogg", dir_fd=folder)
                        except FileNotFoundError:
                            pass
                    os.fsync(folder)

    async def recognize(
        self,
        bot: Bot,
        file_id: str,
        identifier: UUID,
        database: str,
        clock: Callable[[], datetime],
    ) -> str | None:
        name = identifier.hex + ".ogg"
        with private_directory(self.directory) as folder:
            try:
                audio = await asyncio.to_thread(read_audio, folder, name)
            except FileNotFoundError:
                stream = await bot.download(file_id)
                if not stream or not (audio := stream.read()):
                    raise OSError("Voice download failed")

                def publish() -> bool:
                    with psycopg.connect(database) as db:
                        row = db.execute(
                            """SELECT voice_failed_at + interval '24 hours' FROM telegram_captures
                        WHERE note_id=%s AND voice_file=%s AND pending_text='' FOR UPDATE""",
                            (identifier, file_id),
                        ).fetchone()
                        if not row or (row[0] and clock() >= row[0]):
                            return False
                        store_audio(folder, name, audio)
                        return True

                if not await asyncio.to_thread(publish):
                    return None
        transcript = await asyncio.to_thread(self.transcribe, audio)
        if not transcript.strip() or "\x00" in transcript:
            raise ValueError("Invalid transcript")
        return transcript


def register(
    database: str, vault: Path, key: MessageKey, payload: Capture, file_id: str
) -> bool:
    with psycopg.connect(database) as db:
        if register_capture(
            db, key, payload, pending_speech=payload.classify and not payload.reply_to
        ):
            return bool(
                db.execute(
                    """SELECT 1 FROM telegram_captures WHERE bot_id=%s AND chat_id=%s AND message_id=%s
            AND voice_file IS NOT NULL AND voice_retry IS NOT NULL AND NOT voice_notified""",
                    key,
                ).fetchone()
            )
        reply = (
            draft_reply(db, key.bot_id, key.chat_id, payload.reply_to)
            if payload.classify and payload.reply_to is not None
            else None
        )
        # The bot's question is not a source document. Recheck the draft's real source.
        try:
            private = bool(reply and reply.private) or not shareable(
                db,
                vault,
                key.bot_id,
                key.chat_id,
                reply.source if reply and reply.token else payload.reply_to,
            )
        except WriteFailure:
            private = True
        stored = db.execute(
            """UPDATE telegram_captures c SET voice_file=%s,chat_private=private,private=private OR %s,
            chat_dialogue=(SELECT id FROM chat_dialogues d WHERE d.bot_id=c.bot_id
                AND d.owner_id=c.chat_id AND d.active AND d.private=c.private)
        WHERE bot_id=%s AND chat_id=%s AND message_id=%s RETURNING private""",
            (file_id, private, *key),
        ).fetchone()
        if reply and reply.token and stored and stored[0]:
            protect_draft(db, reply.token)
    return True


@dataclass(frozen=True)
class VoiceJob:
    message_id: int
    identifier: UUID
    file_id: str
    needs_transcript: bool
    created: datetime
    classify: bool
    reply_to: int | None


@dataclass(frozen=True)
class VoicePrompt:
    capture_id: int | None
    token: UUID | None
    resend: bool = False


def voice_prompt(
    database: str, bot_id: int, owner_id: int, prompt_id: int, identifier: UUID
) -> VoicePrompt | None:
    with psycopg.connect(database) as db:
        reply = draft_reply(db, bot_id, owner_id, prompt_id)
        if reply:
            if reply.token:
                return VoicePrompt(reply.message_id, reply.token)
            # A correction can have rotated the prompt just before a Telegram outage.
            preview = db.execute(
                """SELECT prompt FROM telegram_captures
                WHERE bot_id=%s AND chat_id=%s AND message_id=%s
                AND batch->>'voice_reply'=%s AND cardinality(prompt_ids)=0
                AND pending_text IS NOT NULL AND plan IS NULL AND prompt IS NOT NULL""",
                (bot_id, owner_id, reply.message_id, str(identifier)),
            ).fetchone()
            return (
                VoicePrompt(reply.message_id, preview[0], True)
                if preview
                else VoicePrompt(reply.message_id, None)
            )
        row = db.execute(
            """SELECT CASE WHEN NOT finished AND clicked IS NULL AND action IN ('prompt','apply') THEN token END
            FROM task_actions WHERE bot_id=%s AND owner_id=%s AND prompt_id=%s""",
            (bot_id, owner_id, prompt_id),
        ).fetchone()
        return VoicePrompt(None, row[0]) if row else None


def can_display(
    database: str, identifier: UUID, now: datetime, *, claim_reply: bool = False
) -> bool:
    with psycopg.connect(database) as db:
        return bool(
            db.execute(
                """UPDATE telegram_captures c SET progress_id=CASE WHEN %s THEN NULL ELSE progress_id END
            FROM capture_privacy p
            WHERE c.bot_id=p.bot_id AND c.chat_id=p.owner_id AND c.note_id=%s AND c.voice_file IS NOT NULL
            AND coalesce(c.voice_mode,c.private)=p.enabled AND c.pending_text=''
            AND (c.voice_failed_at IS NULL OR c.voice_failed_at + interval '24 hours' > %s) RETURNING 1""",
                (claim_reply, identifier, now),
            ).fetchone()
        )


def finish_reply(database: str, identifier: UUID) -> None:
    with psycopg.connect(database) as db:
        db.execute(
            """UPDATE telegram_captures SET pending_text=NULL,answered=true
          WHERE note_id=%s AND pending_text=''""",
            (identifier,),
        )


def attempt(
    database: str, bot_id: int, owner_id: int, request: int | UUID, now: datetime
) -> VoiceJob | UUID | None:
    with psycopg.connect(database) as db:
        row = db.execute(
            """UPDATE telegram_captures SET voice_retry=NULL
        WHERE bot_id=%s AND chat_id=%s AND voice_file IS NOT NULL AND pending_text IS NOT NULL
        AND ((message_id=%s AND voice_retry IS NULL) OR voice_retry=%s)
        AND (voice_failed_at IS NULL OR voice_failed_at + interval '24 hours' > %s)
        RETURNING message_id,note_id,voice_file,pending_text='',created,classify,reply_to""",
            (
                bot_id,
                owner_id,
                request if isinstance(request, int) else None,
                request if isinstance(request, UUID) else None,
                now,
            ),
        ).fetchone()
        if row:
            return VoiceJob(*row)
        if isinstance(request, int):
            retry = db.execute(
                """SELECT voice_retry FROM telegram_captures
            WHERE bot_id=%s AND chat_id=%s AND message_id=%s AND NOT voice_notified
            AND voice_failed_at + interval '24 hours' > %s""",
                (bot_id, owner_id, request, now),
            ).fetchone()
            if retry and isinstance(retry[0], UUID):
                return retry[0]
    return None


def interrupted_voice(database: str, bot_id: int, owner_id: int) -> list[int]:
    with psycopg.connect(database) as db:
        return [
            row[0]
            for row in db.execute(
                """SELECT message_id FROM telegram_captures
        WHERE bot_id=%s AND chat_id=%s AND voice_file IS NOT NULL
        AND ((pending_text='' AND voice_retry IS NULL) OR (voice_retry IS NOT NULL AND NOT voice_notified))""",
                (bot_id, owner_id),
            )
        ]


def failed(database: str, key: MessageKey, now: datetime) -> UUID | None:
    token = uuid4()
    with psycopg.connect(database) as db:
        result = db.execute(
            """UPDATE telegram_captures
        SET voice_failed_at=coalesce(voice_failed_at,%s),voice_retry=%s,voice_notified=false
        WHERE bot_id=%s AND chat_id=%s AND message_id=%s AND voice_file IS NOT NULL
        AND pending_text IS NOT NULL""",
            (now, token, *key),
        )
        return token if result.rowcount else None


async def warn(bot: Bot, database: str, key: MessageKey, now: datetime) -> None:
    token = await asyncio.to_thread(failed, database, key, now)
    if token:
        await retry_prompt(bot, database, key.chat_id, token)


async def retry_prompt(bot: Bot, database: str, owner_id: int, token: UUID) -> None:
    button = InlineKeyboardButton(text="Повторить", callback_data=f"voice:{token.hex}")
    await bot.send_message(
        owner_id,
        "Не удалось обработать голосовое сообщение. Можно повторить без новой диктовки в течение 24 часов с первого сбоя. Если меняли режим приватности, вернитесь к исходному. Для уточнения задачи можно ответить на исходный вопрос бота текстом.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button]]),
    )

    def mark_sent() -> None:
        with psycopg.connect(database) as db:
            db.execute(
                "UPDATE telegram_captures SET voice_notified=true WHERE voice_retry=%s",
                (token,),
            )

    await asyncio.to_thread(mark_sent)


def configured_speech() -> Speech | None:
    python = os.getenv("VOICE_PYTHON", "")
    model = os.getenv("VOICE_MODEL_DIR", "")
    spool = os.getenv("VOICE_SPOOL_DIR", "")
    if not any((python, model, spool)):
        return None
    if not all(Path(path).is_absolute() for path in (python, model, spool)):
        raise ValueError("Missing or relative voice path")

    def transcribe(data: bytes) -> str:
        process = subprocess.run(
            [python, "-I", str(Path(__file__).with_name("transcribe.py")), model],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=300,
            check=True,
            env={
                "HF_HUB_OFFLINE": "1",
                "OPENBLAS_NUM_THREADS": "1",
                "OMP_NUM_THREADS": "2",
            },
        )
        return process.stdout.decode("utf-8")

    return Speech(Path(spool), transcribe)
