import asyncio
from datetime import datetime
from math import ceil
from pathlib import Path
from time import monotonic
from unittest.mock import patch

from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import Chat, InlineKeyboardMarkup, Message, Update
from ruamel.yaml import YAML

from second_brain.ai import Provider
from second_brain.bot import create_dispatcher
from second_brain.recognition import Fast
from second_brain.voice import Speech
from tests.integration.automation import Result, results
from tests.test_capture import DATABASE, OWNER, TOKEN, incoming

DB = DATABASE + " dbname=recovery"


def visible(message: SendMessage) -> str:
    text = message.text
    if isinstance(message.reply_markup, InlineKeyboardMarkup):
        for row in message.reply_markup.inline_keyboard:
            for button in row:
                text += "\n" + button.text
    return text


class Scenario:
    def __init__(
        self,
        vault: Path,
        zone: str = "Europe/Moscow",
        *,
        provider: Provider | None = None,
        fast: Fast | None = None,
        speech: Speech | None = None,
    ) -> None:
        self.provider = provider
        self.fast = fast
        self.speech = speech
        self.zone = zone
        self.vault = vault
        self.bot = Bot(TOKEN)
        self.sent = datetime.fromisoformat("2026-10-05T23:30+03:00")
        self.now = datetime.fromisoformat("2026-10-06T00:30+03:00")
        self.messages: list[SendMessage] = []
        self.edits: list[int] = []
        self.attempted: dict[int, float] = {}
        self.ids: dict[int, int] = {}
        self.restart()

    def restart(self) -> None:
        self.dispatcher = create_dispatcher(
            OWNER,
            self.vault,
            DB,
            clock=lambda: self.now,
            zone=self.zone,
            fast=self.fast,
            provider=self.provider,
            speech=self.speech,
        )
        with patch.object(self.bot.session, "make_request", side_effect=self.exchange):
            asyncio.run(self.dispatcher.emit_startup(bot=self.bot))

    async def exchange(self, bot: Bot, method: object, **kwargs: object) -> object:
        attempted = monotonic()
        if isinstance(method, AnswerCallbackQuery):
            return True
        if isinstance(method, EditMessageText):
            assert method.message_id is not None and method.text is not None
            assert method.chat_id == OWNER and method.message_id in self.ids.values()
            message_id = method.message_id
            self.edits.append(message_id)
            method = SendMessage(
                chat_id=OWNER,
                text=method.text,
                entities=method.entities,
                link_preview_options=method.link_preview_options,
                reply_markup=method.reply_markup,
            )
        else:
            assert isinstance(method, SendMessage) and method.chat_id == OWNER
            message_id = 101 + len(self.messages)
        self.attempted[id(method)] = attempted
        self.ids[id(method)] = message_id
        self.messages.append(method)
        return Message(
            message_id=message_id,
            date=self.now,
            chat=Chat(id=OWNER, type="private"),
            text=method.text,
        )

    def verified(
        self,
        number: str,
        started: float,
        first: SendMessage,
        final: SendMessage,
        *,
        actions: int = 0,
        cents: int = 0,
    ) -> None:
        first_ms = ceil((self.attempted[id(first)] - started) * 1000)
        final_ms = ceil((self.attempted[id(final)] - started) * 1000)
        assert 0 <= first_ms <= 1000 and first_ms <= final_ms
        assert int(number) not in results
        results[int(number)] = Result(first_ms, final_ms, actions, cents)

    def click(
        self,
        reply: SendMessage,
        label: str,
        *,
        sender: int = OWNER,
        group: bool = False,
        query: str = "q",
    ) -> None:
        assert isinstance(reply.reply_markup, InlineKeyboardMarkup)
        (data,) = [
            button.callback_data
            for row in reply.reply_markup.inline_keyboard
            for button in row
            if button.text == label
        ]
        message = incoming(
            message_id=self.ids.get(id(reply), 101),
            reply_markup=reply.reply_markup,
            text=reply.text,
            chat={"id": OWNER, "type": "group" if group else "private"},
        ).message
        self.feed(
            Update.model_validate(
                {
                    "update_id": 5,
                    "callback_query": {
                        "id": query,
                        "from": {"id": sender, "is_bot": False, "first_name": "Test"},
                        "message": message,
                        "data": data,
                        "chat_instance": "test",
                    },
                }
            )
        )

    def feed(self, update: Update) -> None:
        with patch.object(self.bot.session, "make_request", side_effect=self.exchange):
            asyncio.run(self.dispatcher.feed_update(self.bot, update))

    def message(self, text: str, message_id: int = 2) -> SendMessage:
        self.feed(incoming(text=text, message_id=message_id, date=self.sent))
        return self.messages[-1]

    def open_task(self, listing: SendMessage, number: int = 1) -> SendMessage:
        assert isinstance(listing.reply_markup, InlineKeyboardMarkup)
        labels = [
            button.text
            for row in listing.reply_markup.inline_keyboard
            for button in row
            if button.callback_data and "/open_" in button.callback_data
        ]
        self.click(listing, labels[number - 1])
        return self.messages[-1]

    def reschedule(self, card: SendMessage, choice: str) -> None:
        self.click(card, "Перенести срок")
        self.click(self.messages[-1], choice)

    def close_from_alarm(self, alarm: SendMessage, button: str) -> None:
        if button == "Выполнено":
            self.click(alarm, "Готово")
        else:
            self.click(alarm, "Открыть задачу")
            self.click(self.messages[-1], button)
            self.click(self.messages[-1], "Подтвердить отмену")

    def read(self) -> dict[str, object]:
        (task,) = self.vault.rglob("*.md")
        header, body = task.read_text()[4:].split("\n---\n", 1)
        return {**YAML(typ="safe").load(header), "body": body}

    def tick(self, at: str, workers: int = 1) -> list[SendMessage]:
        from second_brain.reminders import send_due

        self.now = datetime.fromisoformat(at)
        start = len(self.messages)

        async def run() -> None:
            await asyncio.gather(
                *(
                    send_due(self.bot, OWNER, self.vault, DB, self.now)
                    for _ in range(workers)
                )
            )

        with patch.object(self.bot.session, "make_request", side_effect=self.exchange):
            asyncio.run(run())
        return self.messages[start:]
