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

from second_brain.delivery import Capture, MessageKey, register_capture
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
                answered=answered OR pending_text IS NOT NULL, pending_text=NULL,prompt=NULL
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

    async def recognize(self, bot: Bot, file_id: str, identifier: UUID) -> str:
        name = identifier.hex + ".ogg"
        with private_directory(self.directory) as folder:
            try:
                audio = await asyncio.to_thread(read_audio, folder, name)
            except FileNotFoundError:
                stream = await bot.download(file_id)
                if not stream or not (audio := stream.read()):
                    raise OSError("Voice download failed")
                await asyncio.to_thread(store_audio, folder, name, audio)
        transcript = await asyncio.to_thread(self.transcribe, audio)
        if not transcript.strip() or "\x00" in transcript:
            raise ValueError("Invalid transcript")
        return transcript


def register(
    database: str, vault: Path, key: MessageKey, payload: Capture, file_id: str
) -> bool:
    with psycopg.connect(database) as db:
        if register_capture(db, key, payload):
            return False
        try:
            private = not shareable(
                db, vault, key.bot_id, key.chat_id, payload.reply_to
            )
        except WriteFailure:
            private = True
        db.execute(
            """UPDATE telegram_captures SET voice_file=%s,private=private OR %s
        WHERE bot_id=%s AND chat_id=%s AND message_id=%s""",
            (file_id, private, *key),
        )
    return True


def attempt(
    database: str, bot_id: int, owner_id: int, request: int | UUID, now: datetime
) -> tuple[int, UUID, str, bool] | None:
    with psycopg.connect(database) as db:
        row = db.execute(
            """UPDATE telegram_captures SET voice_retry=NULL
        WHERE bot_id=%s AND chat_id=%s AND voice_file IS NOT NULL AND pending_text IS NOT NULL
        AND ((message_id=%s AND voice_retry IS NULL) OR voice_retry=%s)
        AND (voice_failed_at IS NULL OR voice_failed_at + interval '24 hours' > %s)
        RETURNING message_id,note_id,voice_file,pending_text=''""",
            (
                bot_id,
                owner_id,
                request if isinstance(request, int) else None,
                request if isinstance(request, UUID) else None,
                now,
            ),
        ).fetchone()
        if row:
            return row[0], row[1], row[2], row[3]
    return None


def interrupted_voice(database: str, bot_id: int, owner_id: int) -> list[int]:
    with psycopg.connect(database) as db:
        return [
            row[0]
            for row in db.execute(
                """SELECT message_id FROM telegram_captures
        WHERE bot_id=%s AND chat_id=%s AND pending_text='' AND voice_file IS NOT NULL
        AND voice_retry IS NULL""",
                (bot_id, owner_id),
            )
        ]


def failed(database: str, key: MessageKey, now: datetime) -> UUID | None:
    token = uuid4()
    with psycopg.connect(database) as db:
        result = db.execute(
            """UPDATE telegram_captures
        SET voice_failed_at=coalesce(voice_failed_at,%s),voice_retry=%s
        WHERE bot_id=%s AND chat_id=%s AND message_id=%s AND voice_file IS NOT NULL
        AND pending_text IS NOT NULL""",
            (now, token, *key),
        )
        return token if result.rowcount else None


async def warn(bot: Bot, database: str, key: MessageKey, now: datetime) -> None:
    token = await asyncio.to_thread(failed, database, key, now)
    if token:
        button = InlineKeyboardButton(
            text="Повторить", callback_data=f"voice:{token.hex}"
        )
        await bot.send_message(
            key.chat_id,
            "Не удалось обработать голосовое сообщение. Можно повторить без новой диктовки в течение 24 часов с первого сбоя.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button]]),
        )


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
