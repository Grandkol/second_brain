"""Local Telegram search for the authenticated owner."""

import asyncio
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Literal, NamedTuple
from uuid import uuid4
from zoneinfo import ZoneInfo

import psycopg
from aiogram import Bot
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)
from aiogram.utils.formatting import Bold, Text, TextLink, as_list
from ruamel.yaml.error import YAMLError

from second_brain import (
    chat,
    chat_archive,
    graph_chat,
    graph_review,
    knowledge,
    knowledge_chat,
    mentions,
)
from second_brain.ai import AI, Provider
from second_brain.note_chat import navigate, propose
from second_brain.note_reminders import remember_time
from second_brain.search import (
    LABELS,
    LINKS,
    PAGE_SIZE,
    Ambiguity,
    Card,
    Filters,
    Location,
    State,
    available_values,
    opened,
    results,
    unchanged,
)
from second_brain.search_documents import Snapshot
from second_brain.task_versions import TaskSession
from second_brain.tasks import fit

PROMPT = "Поиск\n\nПришлите запрос в ответ на это сообщение."
TIME = "Напоминание из поиска. Ответьте датой и временем, например «завтра в 14:30»."
PERIOD = "Ответьте датой или периодом сохранения, например 04.10.2026 – 05.10.2026. Оба дня включены."
UNAVAILABLE = "Поиск временно недоступен. Нет соединения с базой данных."
EXPIRED = "Это действие устарело. Начните поиск заново."


class Action(NamedTuple):
    command: Literal[
        "cancel",
        "open",
        "knowledge",
        "remind",
        "related",
        "page",
        "query",
        "ask",
        "dialogues",
        "turn",
        "filters",
        "period",
        "kind",
        "tags",
        "entity",
        "categories",
    ]
    state: State
    location: Location | None = None
    offset: int = 0
    parent: Location | None = None
    reminder: str = ""
    field: str = ""


class Buttons(NamedTuple):
    expires: datetime
    choices: dict[str, Action]


def heading(cards: list[Card]) -> str:
    if len(cards) == 1:
        card = cards[0]
        if card.kind in LINKS and card.url:
            return "Найдена ссылка"
        if card.kind == "project":
            return "Найден проект"
        return "Найдена " + LABELS[card.kind].lower()
    return f"Найдено {len(cards)} " + (
        "результата" if len(cards) < 5 else "результатов"
    )


def result_block(item: Card, number: str) -> Text:
    assert item.location
    icon = {"task": "📅", "project": "📁", "forward": "↪️"}.get(item.kind, "📝")
    if item.kind in LINKS:
        icon = "🔗"
    lock = "🔒 " if item.location.private else ""
    lines: list[Text] = [Bold(f"{number}{lock}{icon} {item.title}")]
    if item.text:
        lines.append(Text(item.text))
    if item.url:
        # Keep the complete destination even if five long URLs share a page.
        lines.append(TextLink(fit(item.url, 240), url=item.url))
    return as_list(*lines)


class SearchChat:
    def __init__(
        self, clock: Callable[[], datetime], zone: str, provider: Provider | None = None
    ) -> None:
        self.provider = provider
        self.clock = clock
        self.zone = zone
        self.actions: dict[int, Buttons] = {}

    async def send(
        self,
        bot: Bot,
        session: TaskSession,
        text: str | Text,
        rows: list[list[tuple[str, Action]]],
        graph_button: InlineKeyboardButton | None = None,
        location: Location | None = None,
        paths: tuple[InlineKeyboardButton, ...] = (),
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
        if paths:
            keyboard.append(list(paths))
        if graph_button:
            keyboard.append([graph_button])
        shortcut = None
        if location:
            shortcut = await asyncio.to_thread(
                graph_review.opened,
                session,
                location.id,
                location.version,
                location.private,
            )
            if shortcut:
                keyboard.extend(shortcut.rows)
        body, entities = text.render() if isinstance(text, Text) else (text, None)
        sent = await bot.send_message(
            session.owner_id,
            body,
            entities=entities,
            parse_mode=None,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard),
        )
        self.actions[sent.message_id] = Buttons(now + timedelta(minutes=15), choices)
        if graph_button:
            paths += (graph_button,)
        for path in paths:
            await asyncio.to_thread(graph_chat.bind, session, path, sent.message_id)
        if shortcut:
            await asyncio.to_thread(shortcut.bind, session, sent.message_id)
        return sent.message_id

    async def deliver(
        self,
        bot: Bot,
        session: TaskSession,
        state: State,
        snapshot: Snapshot,
        text: str,
        rows: list[list[tuple[str, Action]]],
        location: Location | None = None,
    ) -> bool:
        while text:
            raw = text.encode("utf-16-le")
            if not await asyncio.to_thread(unchanged, session, snapshot):
                await self.stale(bot, session, state)
                return False
            if len(raw) <= 8192:
                extra = (
                    await asyncio.to_thread(
                        graph_chat.entry, session, snapshot, location.id, state.private
                    )
                    if location
                    else None
                )
                await self.send(bot, session, text, rows, extra, location)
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
        if isinstance(result, Ambiguity):
            if not await asyncio.to_thread(unchanged, session, result.snapshot):
                await self.stale(bot, session, state)
                return
            if result.projects:
                rows = [
                    [(name, Action("page", state._replace(project=project, page=0)))]
                    for name, project in zip(result.names, result.projects)
                ]
                await self.send(bot, session, "Выберите проект.", rows)
                return
            rows = [
                [
                    (
                        name,
                        Action(
                            "page",
                            state._replace(
                                query=name,
                                page=0,
                                filters=state.filters._replace(tag=name),
                            ),
                        ),
                    )
                ]
                for name in result.names
            ]
            await self.send(
                bot, session, "Выберите основной тег для этого синонима.", rows
            )
            return
        cards, more, snapshot = result
        state = state._replace(previous=tuple(c.location for c in cards if c.location))
        if not state.previous:
            options = [("Изменить запрос", Action("query", state))]
            if not state.private:
                options.append(("Диалоги", Action("dialogues", state)))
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
        navigation = [
            ("Фильтры", Action("filters", state)),
            ("Спросить AI", Action("ask", state)),
        ]
        if state.page:
            navigation.append(
                ("Назад", Action("page", state._replace(page=state.page - 1)))
            )
        if more:
            navigation.append(
                ("Далее", Action("page", state._replace(page=state.page + 1)))
            )
        await self.send_results(bot, session, state, snapshot, cards, navigation)

    async def send_results(
        self,
        bot: Bot,
        session: TaskSession,
        state: State,
        snapshot: Snapshot,
        cards: list[Card],
        navigation: list[tuple[str, Action]],
        parent: Location | None = None,
    ) -> None:
        items = [c for c in cards if c.location]
        title = "Связанные заметки" if parent else heading(items)
        blocks: list[Text] = [Bold("🔎 " + title)]
        rows = []
        organizer = await asyncio.to_thread(knowledge_chat.available, session)
        for i, item in enumerate(items, 1):
            location = item.location
            assert location
            number = f"{i}. " if len(items) > 1 else ""
            blocks.append(result_block(item, number))
            choices = []
            if item.kind not in LINKS:
                label = "Задача" if item.kind == "task" else "Читать"
                choices.append(
                    (number + label, Action("open", state, location, parent=parent))
                )
            if item.task:
                label = "Задача" if number else "Открыть задачу"
                choices.append(
                    (number + label, Action("open", state, item.task, parent=location))
                )
            if item.remind:
                choices.append(
                    (
                        number + "Напомнить",
                        Action("remind", state, location, parent=parent),
                    )
                )
            if item.linked:
                label = "Связи" if number else "Связанные заметки"
                choices.append((number + label, Action("related", state, location)))
            if organizer and knowledge.eligible(snapshot.documents[location.id]):
                choices.append(
                    (
                        number + "Разметка",
                        Action("knowledge", state, location, parent=parent),
                    )
                )
            if choices:
                rows.append(choices)
        rows.append(navigation)
        blocks.extend(Text("⚠️ ", c.text) for c in cards if not c.location)
        paths = await asyncio.to_thread(
            graph_chat.paths, session, snapshot, items, state.private
        )
        if not await asyncio.to_thread(unchanged, session, snapshot):
            await self.stale(bot, session, state)
            return
        graph_button = None
        root = next((item.route[0] for item in items if item.route), None)
        location = (
            items[0].location
            if len(items) == 1
            else next(
                (
                    item.location
                    for item in items
                    if item.location and item.location.id == root
                ),
                None,
            )
        )
        if not parent and location:
            graph_button = await asyncio.to_thread(
                graph_chat.entry,
                session,
                snapshot,
                location.id,
                state.private,
            )
        await self.send(
            bot,
            session,
            as_list(*blocks, sep="\n\n"),
            rows,
            graph_button,
            location,
            paths,
        )

    async def filters(self, bot: Bot, session: TaskSession, action: Action) -> None:
        state = action.state
        filters = state.filters
        reset = state._replace(page=0, filters=Filters())
        choices = await asyncio.to_thread(
            available_values, session, state.private, state.previous
        )
        if choices is None:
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
        elif action.command == "entity" and not action.field:
            for field, kind_label in mentions.KINDS.items():
                if choices.get(field):
                    rows.append([(kind_label, action._replace(field=field))])
            title = "Выберите тип сущности" if rows else "Упоминаний пока нет."
        elif action.command in ("entity", "tags", "categories"):
            selected = action.field or action.command
            values = choices.get(selected, [])
            title = {"categories": "Выберите категорию", "tags": "Выберите тег"}.get(
                selected, "Выберите имя"
            )
            if not values:
                title = "Нет доступных значений."
            start = action.offset
            for value in values[start : start + 10]:
                if action.field:
                    updated = filters._replace(entity=(selected, value))
                elif selected == "categories":
                    updated = filters._replace(category=value)
                else:
                    updated = filters._replace(tag=value)
                rows.append(
                    [(value[:60], Action("page", reset._replace(filters=updated)))]
                )
            if start:
                rows.append([("Назад", action._replace(offset=start - 10))])
            if len(values) > start + 10:
                rows.append([("Далее", action._replace(offset=start + 10))])
        else:
            title = "Фильтры"
            if filters.kind:
                title += "\n" + LABELS[filters.kind]
            if filters.tag:
                title += "\nТег " + filters.tag[:120]
            if filters.category:
                title += "\nКатегория " + filters.category[:120]
            if filters.entity:
                field, name = filters.entity
                title += "\n" + mentions.KINDS[field] + " · " + name[:120]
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
            rows.append(
                [
                    ("Категория", Action("categories", state)),
                    ("Сущность", Action("entity", state)),
                ]
            )
            if not state.private:
                rows.append([("Диалоги", Action("dialogues", state))])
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
        if action.command == "knowledge":
            card = await asyncio.to_thread(
                knowledge_chat.card, session, details.snapshot.documents[location.id]
            )
            await card.send(bot, session)
            return
        if action.command == "remind" and details.remind:
            await self.remind(bot, session, action, reply)
            return
        back = ("К результатам", Action("page", state))
        if action.command == "related":
            start = action.offset
            page = details.related[start : start + PAGE_SIZE]
            if not page:
                await self.send(bot, session, "Связанные записи изменились.", [[back]])
                return
            navigation = [back]
            if start:
                navigation.append(("Назад", action._replace(offset=start - PAGE_SIZE)))
            if len(details.related) > start + PAGE_SIZE:
                navigation.append(("Далее", action._replace(offset=start + PAGE_SIZE)))
            await self.send_results(
                bot, session, state, details.snapshot, page, navigation, location
            )
            return
        rows = []
        if details.remind:
            rows.append([("Напомнить", action._replace(command="remind"))])
        if details.related:
            rows.append([("Связанные заметки", action._replace(command="related"))])
        if len(details.tasks) == 1:
            rows.append(
                [
                    (
                        "Открыть задачу",
                        Action("open", state, details.tasks[0], parent=location),
                    )
                ]
            )
        if details.back:
            rows.append([("К материалу", Action("open", state, details.back))])
        rows.append([back])
        await self.deliver(
            bot, session, state, details.snapshot, details.text, rows, location
        )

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
            elif action.command in ("dialogues", "turn"):
                ai = AI(session, self.provider, self.clock, self.zone)
                if action.command == "turn":
                    turn = await asyncio.to_thread(
                        chat_archive.open_turn, ai, action.field
                    )
                    if turn:
                        await chat.reopen(bot, ai, turn)
                    else:
                        await bot.send_message(session.owner_id, EXPIRED)
                    return
                hits, private, partial = await asyncio.to_thread(
                    chat_archive.search, ai, state.query
                )
                lines = [("🔒 " if private else "") + "Диалоги"]
                rows: list[list[tuple[str, Action]]] = []
                shown = None
                start = action.offset
                for n, hit in enumerate(hits[start : start + 5], start + 1):
                    if shown != hit.conversation:
                        lines.append(
                            f"Обсуждение · {hit.created.astimezone(ZoneInfo(self.zone)):%d.%m.%Y}"
                        )
                        shown = hit.conversation
                    lines.append(f"{n}. " + fit(chat_archive.text(hit), 350))
                    rows.append(
                        [(f"Реплика {n}", Action("turn", state, field=str(hit.id)))]
                    )
                if not hits:
                    lines.append("Совпадений нет.")
                if partial:
                    lines.append("Результаты неполные. Доступен поиск по словам.")
                if len(hits) > start + 5:
                    rows.append([("Далее", action._replace(offset=start + 5))])
                rows.append([("К материалам", Action("page", state))])
                await self.send(bot, session, "\n\n".join(lines), rows)
            elif action.command == "ask":
                del buttons.choices[data]
                await chat.prompt(bot, session, self.clock(), state.private)
            elif action.command == "query":
                await self.prompt(bot, session, state.private)
            elif action.command in (
                "filters",
                "period",
                "kind",
                "tags",
                "entity",
                "categories",
            ):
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
            and query.startswith("/")
            and (active := self.actions.get(reply.message_id))
            and active.expires > self.clock()
        ):
            reply = None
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
