import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import psycopg
from aiogram import Bot

from second_brain.delivery import Capture, MessageKey, register_capture
from second_brain.privacy import shareable


@dataclass(frozen=True)
class Speech:
    directory: Path
    transcribe: Callable[[bytes], str]

    async def recognize(self, bot: Bot, file_id:str) -> str:
        stream=await bot.download(file_id)
        if not stream:
            raise OSError("Voice download failed")
        return await asyncio.to_thread(self.transcribe, stream.read())


def register(database:str, vault:Path,key:MessageKey,payload:Capture,file_id:str)->bool:
    with psycopg.connect(database) as db:
        if register_capture(db,key,payload):
            return False
        private=not shareable(db,vault,key.bot_id,key.chat_id,payload.reply_to)
        db.execute("""UPDATE telegram_captures SET voice_file=%s,private=private OR %s
        WHERE bot_id=%s AND chat_id=%s AND message_id=%s""",(file_id,private,*key))
    return True
