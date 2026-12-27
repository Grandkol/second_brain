"""Receive Telegram attachments without trusting the sender's file paths."""

import asyncio
from collections.abc import Buffer
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from uuid import UUID

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message
from aiohttp import ClientError

from second_brain.article_access import allowed
from second_brain.article_documents import Progress
from second_brain.article_http import Resource
from second_brain.article_images import FORMATS, extension
from second_brain.article_paths import TELEGRAM_FILES
from second_brain.privacy import privacy_mode
from second_brain.task_versions import Connection


def attachment(message: Message) -> dict[str, object] | None:
    if message.photo:
        media = max(message.photo, key=lambda p: p.width * p.height)
        return {
            "file_id": media.file_id,
            "size": media.file_size,
            "kind": "photo",
            "mime": "",
        }
    file = message.voice or message.audio or message.video or message.document
    if file:
        return {
            "file_id": file.file_id,
            "size": file.file_size,
            "kind": message.content_type,
            "mime": file.mime_type or "",
        }
    if not message.text:
        return {"kind": "unsupported"}
    return None


def suffix(data: bytes, kind: str, mime: str) -> str | None:
    if kind == "photo" or mime.startswith("image/"):
        for candidate in FORMATS:
            if ext := extension(Resource("", data, candidate, None)):
                return ext
        return None
    if data.startswith(b"%PDF-"):
        return "pdf"
    if data.startswith(b"OggS"):
        return "ogg"
    if data.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")):
        return "mp3"
    if data[4:8] == b"ftyp":
        return "m4a" if kind == "audio" else "mp4"
    if data.startswith(b"fLaC"):
        return "flac"
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return "wav"
    if mime == "text/plain" and b"\x00" not in data:
        return "txt"
    return None


MAX_FILE = 20 * 1024**2
MAX_POST = 50 * 1024**2
UNAVAILABLE = "Файл недоступен в Telegram."
TOO_LARGE = "Размер файла превышает 20 МиБ."
TOTAL = "Суммарный размер превышает 50 МиБ."
UNSAFE = "Формат файла не поддерживается или повреждён."


class Overflow(Exception):
    pass


class LimitedStream(BytesIO):
    def __init__(self, remaining: int) -> None:
        super().__init__()
        self.limit = min(MAX_FILE, remaining)

    def write(self, data: Buffer, /) -> int:
        if self.tell() + memoryview(data).nbytes > self.limit:
            raise Overflow
        return super().write(data)


async def download_file(
    bot: Bot, media: dict[str, object], remaining: int
) -> tuple[bytes, str, str]:
    if not media.get("file_id"):
        return b"", "", UNSAFE
    declared = media.get("size")
    limit = LimitedStream(remaining)
    if isinstance(declared, int) and declared > limit.limit:
        return b"", "", TOO_LARGE if declared > MAX_FILE else TOTAL
    try:
        async with asyncio.timeout(30):
            await bot.download(str(media["file_id"]), destination=limit)
        data = limit.getvalue()
        if not data or declared is not None and declared != len(data):
            return b"", "", UNAVAILABLE
        ext = await asyncio.to_thread(
            suffix, data, str(media["kind"]), str(media["mime"])
        )
        if ext:
            return data, ext, ""
        return b"", "", UNSAFE
    except Overflow:
        return b"", "", TOO_LARGE if limit.limit == MAX_FILE else TOTAL
    except (TelegramAPIError, ClientError, OSError, ValueError, TypeError):
        return b"", "", UNAVAILABLE


def can_receive(db: Connection, vault: Path, identifier: UUID) -> bool:
    row = db.execute(
        """SELECT private,previous,bot_id,chat_id FROM telegram_captures
        JOIN article_jobs USING(note_id) WHERE note_id=%s AND (path IS NOT NULL OR NOT notified)""",
        (identifier,),
    ).fetchone()
    if not row:
        return False
    private, previous, bot_id, owner_id = row
    if private:
        # Private Telegram attachments need no permission to visit a website.
        return not previous or privacy_mode(db, bot_id, owner_id)[0]
    return allowed(db, vault, identifier, bookmark=bool(previous))


async def receive(bot: Bot, db: Connection, vault: Path, identifier: UUID) -> None:
    rows = await asyncio.to_thread(
        lambda: db.execute(
            """SELECT message_id,attachment,path,size,reason FROM forward_parts
               WHERE note_id=%s AND attachment IS NOT NULL ORDER BY message_id""",
            (identifier,),
        ).fetchall()
    )
    remaining = MAX_POST - sum(row[3] or 0 for row in rows)
    for index, (message_id, media, path, _, reason) in enumerate(rows, 1):
        if path or reason:
            continue
        if index > 20:
            reason = "В публикации больше 20 файлов."
        elif remaining <= 0:
            reason = TOTAL
        elif not await asyncio.to_thread(can_receive, db, vault, identifier):
            reason = "Изменился доступ. Получение остановлено."
        else:
            # Unknown download outcome after interruption requires explicit owner retry.
            await asyncio.to_thread(
                db.execute,
                "UPDATE forward_parts SET reason=%s WHERE note_id=%s AND message_id=%s",
                (UNAVAILABLE, identifier, message_id),
            )
            data, ext, reason = await download_file(bot, media, remaining)
            if ext:
                await asyncio.to_thread(stage, db, identifier, message_id, ext, data)
                remaining -= len(data)
                continue
        await asyncio.to_thread(
            db.execute,
            "UPDATE forward_parts SET reason=%s WHERE note_id=%s AND message_id=%s",
            (reason, identifier, message_id),
        )


def stage(
    db: Connection, identifier: UUID, message_id: int, ext: str, data: bytes
) -> None:
    path = TELEGRAM_FILES / identifier.hex / f"{message_id}.{ext}"
    embed = ext in ("png", "jpg", "webp")
    with db.transaction():
        db.execute(
            "INSERT INTO article_images(note_id,path,data) VALUES (%s,%s,%b)",
            (identifier, str(path), data),
        )
        db.execute(
            "UPDATE forward_parts SET reason=NULL,path=%s,embed=%s,size=%s,digest=%s WHERE note_id=%s AND message_id=%s",
            (
                str(path),
                embed,
                len(data),
                sha256(data).hexdigest(),
                identifier,
                message_id,
            ),
        )


def publish_files(progress: Progress, private: bool) -> None:
    rows = progress.db.execute(
        "SELECT path,data FROM article_images WHERE note_id=%s",
        (progress.identifier,),
        binary=True,
    )
    for index, (path, data) in enumerate(rows):
        if not index and private:
            progress.publish(Path(path).parent / ".private", b"")
        progress.publish(Path(path), data)
