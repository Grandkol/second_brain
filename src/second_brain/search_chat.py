"""Local Telegram search for the authenticated owner."""

import asyncio
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Literal, NamedTuple
from uuid import uuid4

import psycopg
from aiogram import Bot
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)
from ruamel.yaml.error import YAMLError

from second_brain.note_chat import navigate, propose
from second_brain.note_reminders import remember_time
from second_brain.search import (
    LABELS,
    Filters,
    Location,
    State,
    available_tags,
    opened,
    results,
    unchanged,
)
from second_brain.search_documents import Snapshot
from second_brain.task_versions import TaskSession

PROMPT = "Поиск\n\nПришлите запрос в ответ на это сообщение."
TIME = "Напоминание из поиска. Ответьте датой и временем, например «завтра в 14:30»."
PERIOD = "Ответьте датой или периодом сохранения, например 04.10.2026 – 05.10.2026. Оба дня включены."
UNAVAILABLE = "Поиск временно недоступен. Нет соединения с базой данных."
EXPIRED = "Это действие устарело. Начните поиск заново."


class Action(NamedTuple):
    command: Literal[
        "cancel",
        "open",
        "remind",
        "related",
        "page",
        "query",
        "filters",
        "period",
        "kind",
        "tags",
    ]
    state: State
    location: Location | None = None
    offset: int = 0
    parent: Location | None = None
    reminder: str = ""


class Buttons(NamedTuple):
    expires: datetime
    choices: dict[str, Action]


class SearchChat:
    def __init__(self, clock: Callable[[], datetime], zone: str) -> None:
        self.clock = clock
        self.zone = zone
        self.actions: dict[int, Buttons] = {}

    async def send(
        self,
        bot: Bot,
        session: TaskSession,
        text: str,
        rows: list[list[tuple[str, Action]]],
    ) -> int:
        now = self.clock()
        self.actions = {k: v for k, v in self.actions.items() if v.expires > now}
        choices = {}
        keyboard = []
        for row in rows:
            buttons = []
            for label, action in row:
                token = f"search:{uuid4().hex}"
                choices[token] = action
                buttons.append(InlineKeyboardButton(text=label, callback_data=token))
            keyboard.append(buttons)
        sent = await bot.send_message(
            session.owner_id,
            text,
            parse_mode=None,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard),
        )
        self.actions[sent.message_id] = Buttons(now + timedelta(minutes=15), choices)
        return sent.message_id

    async def deliver(
        self,
        bot: Bot,
        session: TaskSession,
        state: State,
        snapshot: Snapshot,
        text: str,
        rows: list[list[tuple[str, Action]]],
    ) -> bool:
        while text:
            raw = text.encode("utf-16-le")
            if not await asyncio.to_thread(unchanged, session, snapshot):
                await self.stale(bot, session, state)
                return False
            if len(raw) <= 8192:
                await self.send(bot, session, text, rows)
                break
            # Keep the address intact whenever it fits in its own message.
            part = raw[:8192].decode("utf-16-le", errors="ignore")
            split = part.rfind("\n")
            if split <= 0:
                split = 2 if part.startswith("🔗 ") else len(part)
            await bot.send_message(
                session.owner_id,
                text[:split],
                parse_mode=None,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            text = text[split:].lstrip("\n")
        return True

    async def prompt(self, bot: Bot, session: TaskSession, private: bool) -> None:
        await self.send(
            bot,
            session,
            ("🔒 " if private else "") + PROMPT,
            [[("Отмена", Action("cancel", State(private)))]],
        )

    async def page(self, bot: Bot, session: TaskSession, state: State) -> None:
        result = await asyncio.to_thread(
            results,
            session,
            state,
            self.zone,
        )
        if result is None:
            await self.stale(bot, session, state)
            return
        cards, more, snapshot = result
        state = state._replace(previous=tuple(c.location for c in cards if c.location))
        last = len(state.previous) - 1
        if last < 0:
            options = [("Изменить запрос", Action("query", state))]
            if state.filters != Filters():
                options.append(
                    (
                        "Сбросить фильтры",
                        Action("page", State(state.private, state.query)),
                    )
                )
            text = (
                "\n".join(c.text for c in cards)
                if cards
                else "Совпадений нет. Измените запрос."
            )
            if cards:
                text += "\nСреди проверенных записей совпадений нет."
            await self.send(bot, session, text, [options])
            return
        for index, card in enumerate(cards):
            if not card.location:
                await bot.send_message(session.owner_id, card.text)
                continue
            rows = [[("Открыть", Action("open", state, card.location))]]
            if card.remind:
                rows[0].append(("Напомнить", Action("remind", state, card.location)))
            if card.linked:
                rows.append(
                    [("Связанные заметки", Action("related", state, card.location))]
                )
            if index == last:
                navigation = [("Фильтры", Action("filters", state))]
                if state.page:
                    navigation.append(
                        ("Назад", Action("page", state._replace(page=state.page - 1)))
                    )
                if more:
                    navigation.append(
                        ("Далее", Action("page", state._replace(page=state.page + 1)))
                    )
                rows.append(navigation)
            if not await self.deliver(bot, session, state, snapshot, card.text, rows):
                return

    async def filters(self, bot: Bot, session: TaskSession, action: Action) -> None:
        state = action.state
        filters = state.filters
        reset = state._replace(page=0, filters=Filters())
        tags = await asyncio.to_thread(
            available_tags, session, state.private, state.previous
        )
        if tags is None:
            await self.stale(bot, session, state)
            return
        back = ("К результатам", Action("page", state))
        rows: list[list[tuple[str, Action]]] = []
        if action.command == "period":
            await self.send(
                bot,
                session,
                ("🔒 " if state.private else "") + PERIOD,
                [[("Отмена", Action("cancel", state))]],
            )
            return
        if action.command == "kind":
            title = "Выберите тип записи"
            for kind, label in LABELS.items():
                rows.append(
                    [
                        (
                            label,
                            Action(
                                "page",
                                reset._replace(filters=filters._replace(kind=kind)),
                            ),
                        )
                    ]
                )
        elif action.command == "tags":
            title = "Выберите тег" if tags else "Тегов пока нет."
            start = action.offset
            for tag in tags[start : start + 10]:
                rows.append(
                    [
                        (
                            tag[:60],
                            Action(
                                "page",
                                reset._replace(filters=filters._replace(tag=tag)),
                            ),
                        )
                    ]
                )
            if start:
                rows.append([("Назад", action._replace(offset=start - 10))])
            if len(tags) > start + 10:
                rows.append([("Далее", action._replace(offset=start + 10))])
        else:
            title = "Фильтры"
            if filters.kind:
                title += "\n" + LABELS[filters.kind]
            if filters.tag:
                title += "\nТег " + filters.tag[:120]
            if filters.period:
                title += (
                    f"\n{filters.period[0]:%d.%m.%Y} – {filters.period[1]:%d.%m.%Y}"
                )
            rows.append(
                [
                    ("Тип", Action("kind", state)),
                    ("Тег", Action("tags", state)),
                    ("Период", Action("period", state)),
                ]
            )
            rows.append([("Сбросить фильтры", Action("page", reset))])
        rows.append([back])
        await self.send(bot, session, ("🔒 " if state.private else "") + title, rows)

    async def remind(
        self, bot: Bot, session: TaskSession, action: Action, reply: Message | None
    ) -> None:
        assert action.location
        now = self.clock()
        try:
            if reply:
                view = await asyncio.to_thread(propose, session, reply, now, self.zone)
            else:
                data = action.reminder or f"n:remind:{action.location.id.hex}"
                view = await asyncio.to_thread(navigate, session, data, now, self.zone)
        except (
            ValueError,
            TypeError,
            KeyError,
            YAMLError,
            RecursionError,
            OverflowError,
            OSError,
        ):
            view = None
        if not view:
            await bot.send_message(session.owner_id, EXPIRED)
            return
        # Keep each step of the standard picker bound to the same search scope.
        rows = []
        if isinstance(view.markup, InlineKeyboardMarkup):
            for row in view.markup.inline_keyboard:
                choices = []
                for button in row:
                    token = button.callback_data
                    if token and token.startswith(
                        (
                            "n:morning:",
                            "n:evening:",
                            "n:custom:",
                            "n:abort:",
                            "n:confirm:",
                        )
                    ):
                        choices.append((button.text, action._replace(reminder=token)))
                if choices:
                    rows.append(choices)
        if not view.reminder:
            rows.append([("К результатам", Action("page", action.state))])
        sent = await self.send(bot, session, TIME if view.reminder else view.text, rows)
        if view.reminder:
            await asyncio.to_thread(remember_time, session, view.reminder, sent)

    async def stale(self, bot: Bot, session: TaskSession, state: State) -> None:
        await self.send(
            bot,
            session,
            "Результаты устарели. Обновите выдачу.",
            [[("Обновить", Action("page", state._replace(page=0, previous=())))]],
        )

    async def open(
        self,
        bot: Bot,
        session: TaskSession,
        action: Action,
        reply: Message | None = None,
    ) -> None:
        state, location = action.state, action.location
        assert location
        details = await asyncio.to_thread(
            opened, session, location, state.private, action.parent
        )
        if not details:
            await self.stale(bot, session, state)
            return
        if action.command == "remind" and details.remind:
            await self.remind(bot, session, action, reply)
            return
        back = ("К результатам", Action("page", state))
        if action.command == "related":
            start = action.offset
            for index, card in enumerate(details.related[start : start + 5], start):
                rows = [
                    [("Открыть", Action("open", state, card.location, parent=location))]
                ]
                if index == start and start:
                    rows.append([("Назад", action._replace(offset=start - 5))])
                if index == start + 4 and len(details.related) > index + 1:
                    rows.append([("Далее", action._replace(offset=start + 5))])
                rows.append([back])
                if not await self.deliver(
                    bot, session, state, details.snapshot, card.text, rows
                ):
                    return
            if not details.related[start:]:
                await self.send(bot, session, "Связанные записи изменились.", [[back]])
            return
        rows = []
        if details.remind:
            rows.append([("Напомнить", action._replace(command="remind"))])
        if details.related:
            rows.append([("Связанные заметки", Action("related", state, location))])
        if len(details.tasks) == 1:
            rows.append(
                [
                    (
                        "Открыть задачу",
                        Action("open", state, details.tasks[0], parent=location),
                    )
                ]
            )
        if action.parent:
            rows.append([("К материалу", Action("open", state, action.parent))])
        rows.append([back])
        await self.deliver(bot, session, state, details.snapshot, details.text, rows)

    async def choose(
        self, bot: Bot, session: TaskSession, message_id: int, data: str
    ) -> None:
        if data == "search":
            await self.prompt(bot, session, False)
            return
        buttons = self.actions.get(message_id)
        if (
            not buttons
            or buttons.expires <= self.clock()
            or data not in buttons.choices
        ):
            await bot.send_message(session.owner_id, EXPIRED)
            return
        action = buttons.choices[data]
        state = action.state
        try:
            if action.command == "remind" and not action.reminder:
                del buttons.choices[data]
            if action.location:
                await self.open(bot, session, action)
            elif action.command == "page":
                await self.page(bot, session, state)
            elif action.command == "query":
                await self.prompt(bot, session, state.private)
            elif action.command in ("filters", "period", "kind", "tags"):
                await self.filters(bot, session, action)
            elif action.command == "cancel":
                del self.actions[message_id]
                await bot.send_message(session.owner_id, "Поиск отменён.")
        except psycopg.Error:
            await bot.send_message(session.owner_id, UNAVAILABLE)
        except OSError:
            await bot.send_message(session.owner_id, EXPIRED)

    async def message(self, bot: Bot, session: TaskSession, message: Message) -> bool:
        try:
            return await self.handle_message(bot, session, message)
        except psycopg.Error:
            await bot.send_message(session.owner_id, UNAVAILABLE)
        except OSError:
            await bot.send_message(
                session.owner_id, "Обход не завершён. Проверьте доступ к хранилищу."
            )
        return True

    async def handle_message(
        self, bot: Bot, session: TaskSession, message: Message
    ) -> bool:
        query = (message.text or "").strip()
        previous: tuple[Location, ...] = ()
        filters = Filters()
        reply = message.reply_to_message
        if (
            reply
            and reply.from_user
            and reply.from_user.id == bot.id
            and reply.text == TIME
        ):
            choices = self.actions.get(reply.message_id)
            if not choices or choices.expires <= self.clock():
                await bot.send_message(session.owner_id, EXPIRED)
                return True
            action = next(iter(choices.choices.values()))
            await self.open(bot, session, action, message)
            return True
        if (
            reply
            and reply.from_user
            and reply.from_user.id == bot.id
            and reply.text in (PROMPT, "🔒 " + PROMPT, PERIOD, "🔒 " + PERIOD)
        ):
            buttons = self.actions.pop(reply.message_id, None)
            if not buttons or buttons.expires <= self.clock():
                await bot.send_message(session.owner_id, EXPIRED)
                return True
            state = next(iter(buttons.choices.values())).state
            private = state.private
            if state.query:
                try:
                    parts = re.split(r"\s*[-–—]\s*", query, maxsplit=1)
                    start = datetime.strptime(parts[0], "%d.%m.%Y").date()
                    end = datetime.strptime(parts[-1], "%d.%m.%Y").date()
                    if end < start:
                        raise ValueError("Reversed range")
                except ValueError:
                    await self.filters(bot, session, Action("period", state))
                    return True
                filters = state.filters._replace(period=(start, end))
                previous = state.previous
                query = state.query
        elif message.forward_origin or message.forward_date:
            return False
        elif command := re.match(r"/(search|private)(?:@\w+)?(?:\s+|$)", query):
            private = command[1] == "private"
            query = query[command.end() :]
        else:
            return False
        if not query:
            await self.prompt(bot, session, private)
            return True
        await self.page(
            bot, session, State(private, query, filters=filters, previous=previous)
        )
        return True
