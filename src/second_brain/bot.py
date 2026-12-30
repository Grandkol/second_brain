import asyncio
import logging
import os
import re
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Never
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg
from aiogram import Bot, Dispatcher, loggers
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ContentType
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.types import (
    CallbackQuery,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
)

from second_brain import (
    chat,
    chat_archive,
    chat_bulk,
    chat_history,
    chat_input,
    chat_temporary,
    diagnostics,
    graph_chat,
    knowledge,
    knowledge_ai,
    knowledge_chat,
    material_policy,
    progress,
    versions,
)
from second_brain.ai import AI, BudgetWarning, Provider
from second_brain.ai_menu import ai_menu
from second_brain.ai_provider import configured_provider
from second_brain.article_documents import Receipt, pending_standalone, standalone
from second_brain.article_plans import (
    PlanStatus,
    ReviewInput,
    answer_plan,
    article_input,
    choose_plan,
    forward_plan,
    pending_previews,
    send_plan,
    start_plan,
)
from second_brain.article_retry import choose as choose_article
from second_brain.articles import (
    accept,
    pending_acceptance,
    process_article,
    register_article,
)
from second_brain.calendar_series import choice_label
from second_brain.capture_reports import panel, send_reports
from second_brain.delivery import (
    Cancelled,
    Capture,
    MessageKey,
    PartialPublication,
    Question,
    capture_message,
    initialize,
    mark_answered,
    mark_prompt,
    prompt_key,
    reply_key,
    unanswered,
)
from second_brain.digest_file import update_file
from second_brain.digests import refresh_digest_file
from second_brain.event_choices import EventNotice, MovedEvent, event_notices
from second_brain.forwards import choose_attachment, register_forward
from second_brain.link_collections import Links, page_result
from second_brain.material_actions import material_action
from second_brain.material_card import material_choice
from second_brain.note_chat import SAVED, show_note
from second_brain.note_reminders import pending_reminders
from second_brain.notes import button, note_buttons, task_source_url
from second_brain.notifications import heading
from second_brain.outages import delivery_status, record_restart, request_retry
from second_brain.preferences import preferences, settings
from second_brain.privacy import privacy_command
from second_brain.receiver import Receiver, lease
from second_brain.recognition import Fast
from second_brain.reminder_rules import CATEGORIES
from second_brain.reminders import interrupted, send_due
from second_brain.search import State
from second_brain.search_chat import SearchChat
from second_brain.search_index import refresh as refresh_search
from second_brain.series import series_hint
from second_brain.source_matches import choose_match
from second_brain.source_revisions import choose_revision
from second_brain.summaries import configure_summaries, summary_menu
from second_brain.summary_pages import Entry, read_page
from second_brain.summary_quality import clarification, quality_menu
from second_brain.task_actions import (
    DatePrompt,
    OpenedTask,
    apply_action,
    card_buttons,
    pending_actions,
    prompt_route,
    remember_prompt,
)
from second_brain.task_batches import BatchReceipt
from second_brain.task_batches import details as batch_details
from second_brain.task_conflicts import repeat_choice
from second_brain.task_context import context_request
from second_brain.task_lists import (
    OPEN,
    VIEWS,
    active_tasks,
    open_command,
    views,
)
from second_brain.task_sync import synchronize
from second_brain.task_versions import TaskSession, confirm_common
from second_brain.task_views import NAV, display, list_page, return_to
from second_brain.tasks import (
    DEFAULT_ZONE,
    Clock,
    InvalidTask,
    Task,
    read_task,
    schedule,
    task_title,
    utc_now,
)
from second_brain.telegram_menu import PROMPTS, menu, prompted_kind, register_commands
from second_brain.undo import expire_trash, pending_undo, undo
from second_brain.vault import AmbiguousNote, DocumentKind, WriteFailure, save_document
from second_brain.voice import (
    Speech,
    attempt,
    can_display,
    configured_speech,
    finish_reply,
    interrupted_voice,
    register,
    retry_prompt,
    voice_prompt,
    warn,
)
from second_brain.voice_corrections import spoken_correction

NON_TEXT_INPUT = {
    ContentType.ANIMATION,
    ContentType.AUDIO,
    ContentType.CHECKLIST,
    ContentType.CONTACT,
    ContentType.DICE,
    ContentType.DOCUMENT,
    ContentType.GAME,
    ContentType.INVOICE,
    ContentType.LIVE_PHOTO,
    ContentType.LOCATION,
    ContentType.PAID_MEDIA,
    ContentType.PHOTO,
    ContentType.POLL,
    ContentType.RICH_MESSAGE,
    ContentType.STICKER,
    ContentType.STORY,
    ContentType.VENUE,
    ContentType.VIDEO,
    ContentType.VIDEO_NOTE,
    ContentType.VOICE,
    ContentType.WIDGET,
}


class RegistrationError(Exception):
    pass


def create_dispatcher(
    owner_id: int,
    vault: Path,
    database: str | None = None,
    *,
    clock: Clock = utc_now,
    zone: str = DEFAULT_ZONE,
    fast: Fast | None = None,
    provider: Provider | None = None,
    speech: Speech | None = None,
) -> Dispatcher:
    if database is not None:
        initialize(database)
    if speech:
        speech.validate(vault)
    dispatcher = Dispatcher(disable_fsm=True)
    temporary = chat_temporary.Temporary()
    search = SearchChat(clock, zone, provider)
    categories = tuple(
        name.strip()
        for name in os.getenv("MATERIAL_CATEGORIES", "").split(",")
        if name.strip()
    )

    @dispatcher.message()
    async def capture(
        message: Message, bot: Bot, after_registration: Callable[[], None] | None = None
    ) -> None:
        received = asyncio.get_running_loop().time()
        if (
            message.chat.type != "private"
            or message.chat.id != owner_id
            or message.from_user is None
            or message.from_user.id != owner_id
            or message.sender_chat is not None
        ):
            return
        diagnostic = (message.text or "").strip()
        if (
            database
            and diagnostic in diagnostics.COMMANDS
            and not (message.forward_origin or message.forward_date)
        ):
            try:
                report = await asyncio.to_thread(
                    diagnostics.inspect,
                    TaskSession(database, vault, bot.id, owner_id),
                    clock(),
                )
                answer = report.render(diagnostic)
            except (psycopg.Error, OSError):
                answer = "Не удалось получить состояние. Проверьте подключение к базе."
            with suppress(TelegramAPIError, OSError):
                await message.answer(answer)
            return
        try:
            if (
                database
                and not temporary.active
                and await search.message(
                    bot, TaskSession(database, vault, bot.id, owner_id), message
                )
            ):
                return
            if database and await temporary.handle(
                bot,
                AI(
                    TaskSession(database, vault, bot.id, owner_id),
                    provider,
                    clock,
                    zone,
                ),
                message,
                speech,
                after_registration,
            ):
                return
            if database and await chat.message(
                bot,
                AI(
                    TaskSession(database, vault, bot.id, owner_id),
                    provider,
                    clock,
                    zone,
                ),
                message,
                after_registration,
            ):
                return
            if (
                database
                and (message.text or "").strip() == "/review"
                and not message.forward_origin
            ):
                await knowledge_chat.handle(
                    bot,
                    TaskSession(database, vault, bot.id, owner_id),
                    message.message_id,
                    "/review",
                )
                return
            if (
                database
                and temporary.active
                and await search.message(
                    bot, TaskSession(database, vault, bot.id, owner_id), message
                )
            ):
                return
        except (psycopg.Error, OSError):
            await registration_failed(bot)
        except TelegramAPIError:
            return
        if database and (message.forward_origin or message.forward_date):
            try:
                status = await asyncio.to_thread(
                    register_forward,
                    TaskSession(database, vault, bot.id, owner_id),
                    message,
                    zone,
                    clock(),
                )
            except (psycopg.Error, OSError):
                await registration_failed(bot)
            if isinstance(status, Receipt):
                await status.send(bot, owner_id, database)
            elif isinstance(status, tuple):
                await accept(
                    bot, owner_id, database, status[0], None, forward=status[1]
                )
            elif status:
                await message.answer(status)
            return
        if database and message.reply_to_message:
            try:
                if await knowledge_chat.handle(
                    bot,
                    TaskSession(database, vault, bot.id, owner_id),
                    message.reply_to_message.message_id,
                    message,
                ):
                    return
                ai = AI(
                    TaskSession(database, vault, bot.id, owner_id),
                    provider,
                    clock,
                    zone,
                )
                if note := await asyncio.to_thread(clarification, ai, message):
                    await note.send(bot, owner_id, database)
                    return
                if await material_action(
                    bot, TaskSession(database, vault, bot.id, owner_id), message
                ):
                    return
                if await show_note(
                    bot,
                    TaskSession(database, vault, bot.id, owner_id),
                    message,
                    clock(),
                    zone,
                ):
                    return
            except psycopg.Error:
                await registration_failed(bot)
        if (
            database
            and speech
            and message.voice
            and not (message.forward_origin or message.forward_date)
        ):
            key = MessageKey(bot.id, owner_id, message.message_id)
            prompted = prompted_kind(message, bot.id)
            payload = Capture(
                message.date,
                "",
                prompted or "note",
                zone,
                prompted is None,
                message.reply_to_message.message_id
                if message.reply_to_message and not prompted
                else -1
                if message.external_reply
                else None,
            )
            try:
                registered = await asyncio.to_thread(
                    register, database, vault, key, payload, message.voice.file_id
                )
            except (psycopg.Error, OSError):
                await registration_failed(bot)
            if registered:
                # The voice file reference and its privacy decision are committed.
                # Accept revocations before waiting for download or transcription.
                if after_registration:
                    after_registration()
                await progress.status(bot, database, key, voice=True)
                await listen(bot, key.message_id)
            return
        if (
            message.forward_origin
            or message.forward_date
            or message.content_type in NON_TEXT_INPUT
        ):
            await message.answer(
                "Формат пока не поддерживается. Пришлите текст отдельным сообщением."
            )
            return
        text = message.text
        if text is None:
            return
        if database and re.match(r"/(?:ai|budget)(?:\s|$)", text):
            ai = AI(
                TaskSession(database, vault, bot.id, owner_id), provider, clock, zone
            )
            ai_page = await asyncio.to_thread(
                ai_menu, ai, text.strip(), message.message_id
            )
            await send_pages(
                bot,
                ai_page.text,
                ai_page.markup.inline_keyboard if ai_page.markup else None,
                warning=ai_page.warning,
            )
            return
        if database and text.rstrip() in (
            "/private_on",
            "/private_off",
            "/save_private",
        ):
            try:
                status = await asyncio.to_thread(
                    privacy_command,
                    database,
                    bot.id,
                    owner_id,
                    message.message_id,
                    text.rstrip(),
                )
            except psycopg.Error:
                await registration_failed(bot)
            await message.answer(status)
            return
        if database and re.match(r"/sync(?:\s|$)", text):
            await message.answer(
                await asyncio.to_thread(
                    confirm_common,
                    TaskSession(database, vault, bot.id, owner_id),
                    text,
                    clock(),
                )
            )
            repeated = await asyncio.to_thread(
                repeat_choice, database, vault, bot.id, owner_id, text
            )
            if repeated:
                await message.answer(repeated.text, reply_markup=repeated.markup)
            return
        if database and re.match(r"/settings(?:\s|$)", text):
            answer = await asyncio.to_thread(
                settings,
                database,
                bot.id,
                owner_id,
                zone,
                message.message_id,
                message.date,
                text,
            )
            await message.answer(
                answer,
                reply_markup=knowledge_chat.SETTINGS
                if text.strip() == "/settings"
                else None,
            )
            return
        if database and (text in VIEWS or OPEN.fullmatch(text)):
            await show_view(bot, text)
            return
        if database and re.match(r"/quiet(?:\s|$)", text):
            session = TaskSession(database, vault, bot.id, owner_id)
            response = await asyncio.to_thread(
                panel, session, clock(), zone, text.strip(), message.message_id
            )
            await response.send(bot, owner_id, database)
            await send_reports(bot, session, clock())
            return
        if database and text.strip() in ("/menu", "/start"):
            await menu(
                bot,
                owner_id,
                await asyncio.to_thread(
                    panel, TaskSession(database, vault, bot.id, owner_id), clock(), zone
                ),
            )
            return
        prompted = prompted_kind(message, bot.id)
        kind: DocumentKind = "note"
        if command := re.match(r"/(note|task)(?:\s|$)", text):
            if command[1] == "task":
                kind = "task"
            text = text[command.end() :]
        elif any(
            entity.type == "bot_command" and entity.offset == 0
            for entity in message.entities or ()
        ) or re.match(r"\s*/[A-Za-z0-9_]{1,32}(?:@[A-Za-z0-9_]{1,32})?(?:\s|$)", text):
            await message.answer(
                "Команда пока не поддерживается. Для заметки используйте /note с текстом."
            )
            return
        elif prompted:
            kind = prompted
        elif database and message.reply_to_message and text.strip():
            try:
                if await handle_action(
                    bot,
                    message.reply_to_message.message_id,
                    source=message.reply_to_message,
                    text=text,
                    sent=message.date,
                ):
                    return
                change = await asyncio.to_thread(
                    answer_plan,
                    database,
                    vault,
                    MessageKey(bot.id, owner_id, message.message_id),
                    Capture(
                        message.date,
                        text,
                        "note",
                        zone,
                        reply_to=message.reply_to_message.message_id,
                    ),
                    clock(),
                )
                if change:
                    await send_plan(bot, owner_id, database, change)
                    return
                reply = await asyncio.to_thread(
                    reply_key,
                    database,
                    bot.id,
                    owner_id,
                    message.reply_to_message.message_id,
                    text_id=message.message_id,
                )
            except (psycopg.Error, OSError):
                await registration_failed(bot)
            if reply:
                if reply[1] is not None:
                    await deliver(bot, reply[0], None, reply[1], text)
                return
        if not text.strip():
            if database and command:
                await message.answer(
                    PROMPTS[kind],
                    reply_markup=ForceReply(
                        force_reply=True,
                        input_field_placeholder="Текст задачи"
                        if kind == "task"
                        else "Текст заметки",
                    ),
                )
                return
            await message.answer(
                "Пришлите текст задачи после /task."
                if kind == "task"
                else "Пришлите текст заметки отдельно или после /note."
            )
            return
        if (
            database
            and not command
            and not prompted
            and (parts := article_input(message))
        ):
            payload = Capture(
                message.date,
                text,
                "note",
                zone,
                False,
                message.reply_to_message.message_id
                if message.reply_to_message and not prompted
                else -1
                if message.external_reply
                else None,
            )
            try:
                if isinstance(parts, (ReviewInput, Links)):
                    result = await asyncio.to_thread(
                        start_plan,
                        database,
                        vault,
                        MessageKey(bot.id, owner_id, message.message_id),
                        payload,
                        parts,
                        clock(),
                    )
                    await send_plan(bot, owner_id, database, result)
                    return
                article = await asyncio.to_thread(
                    register_article,
                    database,
                    vault,
                    MessageKey(bot.id, owner_id, message.message_id),
                    payload,
                    parts.url,
                    clock(),
                )
                if isinstance(article, UUID):
                    return
                if article:
                    await accept(bot, owner_id, database, *article)
                    return
            except psycopg.Error:
                await registration_failed(bot)
        if (
            database
            and not command
            and not prompted
            and await handle_context(bot, message.message_id, message.date, text)
        ):
            return
        if database and not command and not prompted:
            try:
                if await chat_input.route(
                    bot,
                    AI(
                        TaskSession(database, vault, bot.id, owner_id),
                        provider,
                        clock,
                        zone,
                    ),
                    search,
                    message.message_id,
                    text,
                    message.date,
                    after_registration,
                    reply_to=message.reply_to_message.message_id
                    if message.reply_to_message
                    else -1
                    if message.external_reply
                    else None,
                ):
                    return
            except TelegramAPIError:
                return
            except psycopg.Error:
                await registration_failed(bot)
        await deliver(
            bot,
            message.message_id,
            Capture(
                message.date,
                text,
                kind,
                zone,
                command is None and prompted is None,
                message.reply_to_message.message_id
                if message.reply_to_message and not prompted
                else -1
                if message.external_reply
                else None,
            ),
            after_registration=after_registration,
            received=received,
        )

    async def handle_context(
        bot: Bot,
        message_id: int,
        sent: datetime,
        text: str = "",
        callback: str = "",
        *,
        voice: bool = False,
    ) -> bool:
        assert database
        try:
            result = await asyncio.to_thread(
                context_request,
                TaskSession(database, vault, bot.id, owner_id),
                clock(),
                zone,
                text=text,
                message_id=message_id,
                sent=sent,
                voice=voice,
                callback=callback,
            )
        except psycopg.Error:
            await registration_failed(bot)
        except (ValueError, OSError, OverflowError):
            await bot.send_message(
                owner_id, "Проверьте срок и актуальные версии задач в /tasks."
            )
            return True
        if not result:
            return False
        await send_pages(
            bot,
            result.text,
            result.markup.inline_keyboard if result.markup else None,
            key=MessageKey(bot.id, owner_id, message_id) if voice else None,
        )
        if result.events:
            await warn_overlaps(bot, *result.events)
        return True

    async def source_url(bot: Bot, task: Task) -> str:
        if not database or not task.properties.get("source_id"):
            return ""
        session = TaskSession(database, vault, bot.id, owner_id)
        return await asyncio.to_thread(task_source_url, session, task)

    async def show_task(
        bot: Bot, task: Task, page: Entry, message: Message | None, back: str
    ) -> None:
        assert database is not None
        session = TaskSession(database, vault, bot.id, owner_id)
        extra = None
        if page.markup and knowledge.study_task(task.properties, task.text):
            extra = await asyncio.to_thread(knowledge_chat.task_button, session, task)
            if extra:
                page.markup.inline_keyboard.extend(extra.rows)
        graph_button = await asyncio.to_thread(graph_chat.available, session, task.id)
        if graph_button and page.markup:
            page.markup.inline_keyboard.append([graph_button])
        sent = await display(bot, owner_id, page, message, back)
        if graph_button and page.markup:
            await asyncio.to_thread(
                graph_chat.bind, session, graph_button, sent.message_id
            )
        if extra:
            await asyncio.to_thread(extra.bind, session, sent.message_id)

    async def show_view(
        bot: Bot,
        text: str,
        message: Message | None = None,
        index: int = 0,
        back: str = "",
    ) -> None:
        assert database is not None
        current = await asyncio.to_thread(preferences, database, bot.id, owner_id, zone)
        local = clock().astimezone(ZoneInfo(current.zone))
        tasks = await asyncio.to_thread(active_tasks, vault, database, bot.id, owner_id)
        lists = views(tasks, local)
        if text in VIEWS or text in ("morning", "without"):
            warning = (
                await asyncio.to_thread(
                    update_file, database, bot.id, owner_id, vault, lists, local
                )
                if message is None
                else ""
            )
            status = await asyncio.to_thread(
                delivery_status, database, bot.id, owner_id
            )
            morning = datetime.combine(local.date(), current.digest_time, local.tzinfo)
            page = list_page(
                lists,
                local,
                text,
                index,
                "\n\n".join(filter(None, (status, warning))),
                morning,
            )
        else:
            task = next(
                (
                    t
                    for key in ("/tasks", "advance")
                    for t in lists[key]
                    if open_command(t) == text
                ),
                None,
            )
            if task:
                markup = await asyncio.to_thread(
                    card_buttons, database, bot.id, owner_id, task
                )
                page = Entry(
                    task.card(
                        local, zone=current.zone, source_url=await source_url(bot, task)
                    ),
                    markup,
                )
                await show_task(bot, task, page, message, back)
                return
            page = Entry("Активная задача не найдена.")
        await display(bot, owner_id, page, message, back)

    async def listen(bot: Bot, request: int | UUID) -> None:
        assert database and speech
        await asyncio.to_thread(speech.clean, database, bot.id, owner_id, clock())
        job = await asyncio.to_thread(
            attempt, database, bot.id, owner_id, request, clock()
        )
        if not job:
            if isinstance(request, UUID):
                await bot.send_message(
                    owner_id, "Повтор уже выполнен или срок хранения истёк."
                )
            return
        if isinstance(job, UUID):
            await retry_prompt(bot, database, owner_id, job)
            return
        message_id, identifier = job.message_id, job.identifier
        transcript = None
        if job.needs_transcript:

            async def finish() -> None:
                await asyncio.to_thread(finish_reply, database, identifier)
                await asyncio.to_thread(
                    speech.clean, database, bot.id, owner_id, clock()
                )

            reply = None
            if job.classify and job.reply_to is not None:
                reply = await asyncio.to_thread(
                    voice_prompt, database, bot.id, owner_id, job.reply_to, identifier
                )
                if reply and reply.token is None:
                    await finish()
                    await bot.send_message(
                        owner_id,
                        "Этот запрос уже закрыт или недоступен в текущем режиме. Ответьте на актуальный вопрос бота.",
                    )
                    return
            if not reply or not reply.resend:
                try:
                    transcript = await speech.recognize(
                        bot, job.file_id, identifier, database, clock
                    )
                    if transcript is None:
                        await asyncio.to_thread(
                            speech.clean, database, bot.id, owner_id, clock()
                        )
                        return
                except Exception:  # noqa: BLE001 - decoder and Telegram errors can disclose audio or tokens
                    await warn(
                        bot, database, MessageKey(bot.id, owner_id, message_id), clock()
                    )
                    return
            if not await asyncio.to_thread(can_display, database, identifier, clock()):
                await asyncio.to_thread(
                    speech.clean, database, bot.id, owner_id, clock()
                )
                await warn(
                    bot, database, MessageKey(bot.id, owner_id, message_id), clock()
                )
                return
            try:
                if reply and reply.resend and reply.capture_id is not None:
                    await deliver(
                        bot,
                        reply.capture_id,
                        None,
                        reply.token,
                        choice="resend",
                        voice_reply=identifier,
                    )
                    await finish()
                    return
                assert transcript is not None
                if job.classify and not job.reply_to:
                    await asyncio.to_thread(
                        chat_input.settle_voice_privacy,
                        database,
                        MessageKey(bot.id, owner_id, message_id),
                        transcript,
                    )
                if reply and reply.token:
                    await progress.finish(
                        bot,
                        database,
                        MessageKey(bot.id, owner_id, message_id),
                        "Расшифровка ответа\n\n" + transcript[:2000],
                    )
                    # Retire the stop button atomically before applying a reply.
                    if not await asyncio.to_thread(
                        can_display, database, identifier, clock(), claim_reply=True
                    ):
                        await finish()
                        return
                    correction = spoken_correction(transcript)
                    if reply.capture_id is None:
                        if correction:
                            await handle_action(
                                bot, reply.token, text=correction, sent=job.created
                            )
                        else:
                            await bot.send_message(
                                owner_id,
                                "Ответьте на вопрос о переносе текстом, например «в 15:00».",
                            )
                    elif correction:
                        await deliver(
                            bot,
                            reply.capture_id,
                            None,
                            reply.token,
                            correction,
                            voice_reply=identifier,
                        )
                    else:
                        hint = "Не удалось однозначно разобрать исправление. Ответьте на это сообщение текстом, например «в 15:00»."
                        followup = await bot.send_message(owner_id, hint)
                        await asyncio.to_thread(
                            mark_prompt,
                            database,
                            Question(reply.token, hint),
                            [followup.message_id],
                        )
                if reply or (
                    job.classify
                    and await handle_context(
                        bot, message_id, job.created, transcript, voice=True
                    )
                ):
                    await finish()
                    return
                if job.classify and await chat_input.route(
                    bot,
                    AI(
                        TaskSession(database, vault, bot.id, owner_id),
                        provider,
                        clock,
                        zone,
                    ),
                    search,
                    message_id,
                    transcript,
                    job.created,
                    reply_to=job.reply_to,
                    voice=True,
                ):
                    await asyncio.to_thread(
                        speech.clean, database, bot.id, owner_id, clock()
                    )
                    return
            except (TelegramAPIError, OSError):
                await warn(
                    bot, database, MessageKey(bot.id, owner_id, message_id), clock()
                )
                return
        await deliver(bot, message_id, None, transcript=transcript)

    @dispatcher.callback_query()
    async def choose(query: CallbackQuery, bot: Bot) -> None:
        message = query.message
        if (
            database is None
            or query.from_user.id != owner_id
            or not isinstance(message, Message)
            or message.chat.id != owner_id
            or message.chat.type != "private"
            or not query.data
        ):
            return
        data = query.data
        if re.fullmatch("graph:[0-9a-f]{32}", data):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            await graph_chat.choose(
                bot,
                TaskSession(database, vault, bot.id, owner_id),
                message.message_id,
                data,
            )
            return
        if data.startswith("temp:"):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
                await temporary.choose(
                    bot,
                    AI(
                        TaskSession(database, vault, bot.id, owner_id),
                        provider,
                        clock,
                        zone,
                    ),
                    message.message_id,
                    data,
                )
            return
        if data in ("/ask", "/chats") or re.fullmatch("dialogue:[0-9a-f]{32}", data):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            ai = AI(
                TaskSession(database, vault, bot.id, owner_id), provider, clock, zone
            )
            with suppress(TelegramAPIError, OSError):
                if data == "/ask":
                    await chat.prompt(bot, ai.session, clock())
                elif data == "/chats":
                    await chat.show_dialogues(bot, ai)
                else:
                    await chat.show_dialogues(
                        bot, ai, message.message_id, UUID(data[9:])
                    )
            return
        if choice := re.fullmatch(r"intent:(ask|find|note|task):([0-9a-f]{32})", data):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            ai = AI(
                TaskSession(database, vault, bot.id, owner_id), provider, clock, zone
            )
            selected = await asyncio.to_thread(
                chat_input.choose, ai, message.message_id, choice[1], UUID(choice[2])
            )
            if selected:
                original, text = selected
                if choice[1] == "ask":
                    await chat.ask(bot, ai, original, text, captured=UUID(choice[2]))
                elif choice[1] == "find":
                    await search.page(bot, ai.session, State(False, text))
                else:
                    await deliver(bot, original, None)
            return
        if removal := chat_bulk.CALLBACK.fullmatch(data):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            ai = AI(
                TaskSession(database, vault, bot.id, owner_id), provider, clock, zone
            )
            await chat_bulk.handle(
                bot,
                ai,
                message=message.message_id,
                token=UUID(removal[1]),
                action=removal[2],
            )
            return
        if data.startswith("chat:"):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            with suppress(TelegramAPIError, OSError):
                await chat.choose(
                    bot,
                    AI(
                        TaskSession(database, vault, bot.id, owner_id),
                        provider,
                        clock,
                        zone,
                    ),
                    message.message_id,
                    data,
                    message.text or "",
                )
            return
        if data in ("/review", "graph-settings") or re.fullmatch(
            "knowledge(?::[0-9a-f]{32})?", data
        ):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            with suppress(TelegramAPIError, OSError):
                await knowledge_chat.handle(
                    bot,
                    TaskSession(database, vault, bot.id, owner_id),
                    message.message_id,
                    data,
                    clock().astimezone(ZoneInfo(zone)),
                )
            return
        if data == "search" or data.startswith("search:"):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            with suppress(TelegramAPIError):
                await search.choose(
                    bot,
                    TaskSession(database, vault, bot.id, owner_id),
                    message.message_id,
                    data,
                )
            return
        if match := re.fullmatch(r"set:([0-9a-f]{32}):(\d{1,4})", data):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            session = TaskSession(database, vault, bot.id, owner_id)
            batch_page = await asyncio.to_thread(
                batch_details, session, UUID(match[1]), int(match[2]), clock()
            )
            if batch_page:
                await bot.edit_message_text(
                    batch_page.text,
                    chat_id=owner_id,
                    message_id=message.message_id,
                    reply_markup=batch_page.markup,
                    entities=heading(batch_page.text),
                )
            return
        if match := re.fullmatch(
            r"material:(all|stop|reading|details|back|abort):([0-9a-f]{32})", data
        ):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            ai = AI(
                TaskSession(database, vault, bot.id, owner_id), provider, clock, zone
            )
            receipt = await asyncio.to_thread(
                material_choice,
                ai,
                UUID(match[2]),
                message.message_id,
                match[1],
                categories,
            )
            await receipt.send(bot, owner_id, database)
            return
        if match := re.fullmatch(r"(undo|restore):([0-9a-f]{32})", data):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            session = TaskSession(database, vault, bot.id, owner_id)
            response = await asyncio.to_thread(
                undo, session, UUID(match[2]), clock(), restore=match[1] == "restore"
            )
            await bot.send_message(
                owner_id, response.text, reply_markup=response.markup
            )
            return
        if re.fullmatch("reopen:[0-9a-f]{32}", data):
            prompt = await asyncio.to_thread(
                progress.reopen, database, bot.id, owner_id, UUID(hex=data[7:])
            )
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            if prompt:
                await deliver(bot, prompt, None)
            return
        if re.fullmatch("stop:[0-9a-f]{32}", data):
            stopped = await asyncio.to_thread(
                progress.cancel,
                database,
                bot.id,
                owner_id,
                message.message_id,
                UUID(hex=data[5:]),
            )
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            if stopped:
                await progress.finish(
                    bot,
                    database,
                    stopped,
                    "Обработка отменена. Записей и напоминаний нет.",
                )
            return
        if data.startswith(("sm:", "qc:")):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            ai = AI(
                TaskSession(database, vault, bot.id, owner_id), provider, clock, zone
            )
            if not material_policy.SOURCE_SUMMARIES:
                await bot.send_message(
                    owner_id,
                    "Создание конспектов отключено. Оригиналы доступны в хранилище.",
                )
                return
            page = await asyncio.to_thread(
                quality_menu if data.startswith("qc:") else summary_menu, ai, data
            )
            await page.send(bot, owner_id, database)
            return
        if data.startswith("ai:"):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            ai = AI(
                TaskSession(database, vault, bot.id, owner_id), provider, clock, zone
            )
            ai_page = await asyncio.to_thread(ai_menu, ai, data, message.message_id)
            await send_pages(
                bot,
                ai_page.text,
                ai_page.markup.inline_keyboard if ai_page.markup else None,
                warning=ai_page.warning,
            )
            return
        if re.fullmatch(r"ver:[0-9a-f]{32}:[a-z0-9-]{1,26}", data):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            review = await asyncio.to_thread(
                choose_revision,
                TaskSession(database, vault, bot.id, owner_id),
                data,
                clock(),
                query.id,
            )
            await review.send(bot, owner_id, database)
            return
        if data.startswith("bulk:"):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            report = await asyncio.to_thread(
                panel,
                TaskSession(database, vault, bot.id, owner_id),
                clock(),
                zone,
                data[5:],
                message.message_id,
            )
            if report.text:
                await report.send(bot, owner_id, database)
            await send_reports(
                bot, TaskSession(database, vault, bot.id, owner_id), clock()
            )
            return
        if re.fullmatch(r"match:[0-9a-f]{32}:[a-z]+[0-9]{0,6}", data):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            selection = await asyncio.to_thread(
                choose_match,
                TaskSession(database, vault, bot.id, owner_id),
                data,
                clock(),
                zone,
                query.id,
            )
            await selection.send(bot, owner_id, database)
            return
        if re.fullmatch(r"links:[0-9a-f]{32}:[0-9]{1,6}", data):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            page = await asyncio.to_thread(
                page_result,
                TaskSession(database, vault, bot.id, owner_id),
                data,
                clock(),
            )
            await page.send(bot, owner_id, database)
            return
        if re.fullmatch(r"mat:links:[0-9a-f]{32}", data):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            links = await asyncio.to_thread(
                forward_plan,
                TaskSession(database, vault, bot.id, owner_id),
                UUID(hex=data[10:]),
            )
            await send_plan(bot, owner_id, database, links)
            return
        if re.fullmatch(
            r"mat:(projects[0-9]{1,6}|bind|thought|comment|separate):[0-9a-f]{32}", data
        ):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            await material_action(
                bot, TaskSession(database, vault, bot.id, owner_id), data
            )
            return
        if re.fullmatch("fw:(retry):[0-9a-f]{32}", data):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            attachment_result = await asyncio.to_thread(
                choose_attachment,
                TaskSession(database, vault, bot.id, owner_id),
                data,
            )
            await attachment_result.send(bot, owner_id, database)
            return
        if re.fullmatch(
            "n:(remind|morning|evening|custom|confirm|abort|read[0-9]{0,9}|open[0-9]{0,9}|info[0-9]{0,9}|back|edit|save|cancel|structure|develop|apply|discard):[0-9a-f]{32}",
            data,
        ):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            await show_note(
                bot,
                TaskSession(database, vault, bot.id, owner_id),
                data,
                clock(),
                zone,
                back=return_to(message) if data.startswith("n:read") else "",
                ai=AI(
                    TaskSession(database, vault, bot.id, owner_id),
                    provider,
                    clock,
                    zone,
                ),
            )
            return
        if re.fullmatch(r"plan:[0-9a-f]{32}:[a-z]+[0-9]{0,6}", data):
            decision = await asyncio.to_thread(
                choose_plan, database, vault, bot.id, owner_id, data, clock()
            )
            with suppress(TelegramAPIError, OSError):
                await query.answer(
                    text=decision.text if isinstance(decision, PlanStatus) else None
                )
            if isinstance(decision, PlanStatus):
                return
            if isinstance(decision, MessageKey):
                await deliver(bot, decision.message_id, None)
            elif decision:
                await send_plan(bot, owner_id, database, decision)
            return
        if re.fullmatch("book:(?:auto|text|images|keep|format):[0-9a-f]{32}", data):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            await send_plan(
                bot,
                owner_id,
                database,
                await asyncio.to_thread(
                    choose_article, database, vault, bot.id, owner_id, data
                ),
            )
            return
        if speech and re.fullmatch("voice:[0-9a-f]{32}", data):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            await listen(bot, UUID(hex=data[6:]))
            return
        if re.fullmatch(
            r"ctx:[0-9a-f]{32}:(?:yes|retry|cancel|single|future|rule:[A-Za-z0-9]+|[1-9][0-9]{0,8})",
            data,
        ):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            await handle_context(bot, message.message_id, message.date, callback=data)
            return
        if match := NAV.fullmatch(data):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            await show_view(
                bot,
                match[3] or match[1],
                message,
                int(match[2]),
                data.rsplit(":", 1)[0] if match[3] else "",
            )
            return
        if data in VIEWS or OPEN.fullmatch(data) or data in ("/menu", "/settings"):
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            if data == "/menu":
                await menu(
                    bot,
                    owner_id,
                    await asyncio.to_thread(
                        panel,
                        TaskSession(database, vault, bot.id, owner_id),
                        clock(),
                        zone,
                    ),
                )
            elif data == "/settings":
                answer = await asyncio.to_thread(
                    settings,
                    database,
                    bot.id,
                    owner_id,
                    zone,
                    message.message_id,
                    message.date,
                    data,
                )
                await message.answer(answer, reply_markup=knowledge_chat.SETTINGS)
            else:
                await show_view(bot, data)
            return
        if not re.fullmatch(
            "(create|speech|notes|tasks|literal|drop[0-9]+|edit[0-9]+|abort|skip|day[0-6]|move[0-6]|act|mute|exit|task|note|both|retry|page|category[0-9]):[0-9a-f]{32}",
            data,
        ):
            return
        prefix, value = query.data.split(":")
        token = UUID(hex=value)
        if prefix == "page":
            result = await asyncio.to_thread(
                read_page, database, bot.id, owner_id, token
            )
            if result:
                await display(bot, owner_id, result, message)
            else:
                await show_view(bot, "/today", message)
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            return
        if prefix == "retry":
            await asyncio.to_thread(
                request_retry, database, bot.id, owner_id, token, clock()
            )
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            return
        if prefix in ("act", "mute", "exit") or prefix.startswith("move"):
            await handle_action(
                bot,
                token,
                text="отключить" if prefix == "mute" else None,
                cancel=prefix == "exit",
                source=message,
                day_index=int(prefix[4:]) if prefix.startswith("move") else None,
            )
            with suppress(TelegramAPIError, OSError):
                await query.answer()
            return
        try:
            key = await asyncio.to_thread(prompt_key, database, bot.id, owner_id, token)
        except (psycopg.Error, OSError):
            await registration_failed(bot)
        if key:
            category = None
            if prefix.startswith("category"):
                index = int(prefix[-1])
                if index >= len(CATEGORIES):
                    return
                category = tuple(CATEGORIES)[index]
            await deliver(
                bot,
                key.message_id,
                None,
                token,
                correction=category,
                choice=None if category or prefix == "skip" else prefix,
            )
            with suppress(TelegramAPIError, OSError):
                await query.answer()

    async def handle_action(
        bot: Bot,
        token: UUID | int,
        *,
        text: str | None = None,
        sent: datetime | None = None,
        day_index: int | None = None,
        cancel: bool = False,
        source: Message | None = None,
    ) -> bool:
        assert database is not None
        now = clock()
        try:
            result = await asyncio.to_thread(
                apply_action,
                TaskSession(database, vault, bot.id, owner_id),
                token,
                now,
                text=text,
                sent=sent,
                day_index=day_index,
                cancel=cancel,
                default_zone=zone,
            )
            if result is None:
                return False
            back = return_to(source)
            target = source if back else None
            if sent and not back:
                # A reply can omit the original Telegram keyboard.
                back = await asyncio.to_thread(
                    prompt_route, TaskSession(database, vault, bot.id, owner_id), token
                )
            if isinstance(result, OpenedTask) and result.discussion:
                links = result.task.properties.get("chat_turn_ids")
                ai = AI(
                    TaskSession(database, vault, bot.id, owner_id),
                    provider,
                    clock,
                    zone,
                )
                turn = (
                    await asyncio.to_thread(chat_archive.open_turn, ai, str(links[-1]))
                    if isinstance(links, list) and links
                    else None
                )
                if turn:
                    await chat.reopen(bot, ai, turn)
                else:
                    await bot.send_message(
                        owner_id,
                        "Диалог недоступен. Проверьте режим приватности или откройте /chats. Задача сохранена.",
                    )
                return True
            if isinstance(result, EventNotice):
                await display(
                    bot, owner_id, Entry(result.text, result.markup), target, back
                )
            elif isinstance(result, DatePrompt):
                # Free-form answers need a distinct prompt id for every proposal.
                reply = await display(
                    bot, owner_id, Entry(result.text, result.markup), back=back
                )
                await asyncio.to_thread(
                    remember_prompt,
                    database,
                    result.token,
                    reply.message_id,
                    back,
                )
            else:
                opened = result if isinstance(result, OpenedTask) else None
                cards = (
                    [result.task, result.peer]
                    if isinstance(result, MovedEvent)
                    else [result.task if isinstance(result, OpenedTask) else result]
                )
                current = await asyncio.to_thread(
                    preferences, database, bot.id, owner_id, zone
                )
                for task_card in cards:
                    if task_card:
                        markup = await asyncio.to_thread(
                            card_buttons,
                            database,
                            bot.id,
                            owner_id,
                            task_card,
                            signal_id=opened.signal_id if opened else None,
                        )
                        card = task_card.card(
                            None if opened else now,
                            zone=current.zone,
                            feedback=opened.feedback if opened else "",
                            source_url=await source_url(bot, task_card),
                        )
                        await show_task(
                            bot, task_card, Entry(card, markup), target, back
                        )
                        target = None
                if isinstance(result, MovedEvent):
                    await warn_overlaps(bot, result.task.id)
        except psycopg.Error:
            await registration_failed(bot)
        except (InvalidTask, OSError):
            await bot.send_message(
                owner_id,
                "Не удалось проверить задачу и расписание. Проверьте файл и перезапустите бота.",
            )
        return True

    @dispatcher.startup()
    async def recover(bot: Bot, schedules_ready: asyncio.Event | None = None) -> None:
        if database is not None:
            try:
                await asyncio.to_thread(
                    chat_history.recover,
                    AI(
                        TaskSession(database, vault, bot.id, owner_id),
                        provider,
                        clock,
                        zone,
                    ),
                )
                if speech:
                    await asyncio.to_thread(
                        speech.clean, database, bot.id, owner_id, clock()
                    )
                await asyncio.to_thread(
                    configure_summaries,
                    AI(
                        TaskSession(database, vault, bot.id, owner_id),
                        provider,
                        clock,
                        zone,
                    ),
                )
                ids = await asyncio.to_thread(unanswered, database, bot.id, owner_id)
                tokens = await asyncio.to_thread(
                    pending_actions, database, bot.id, owner_id
                )
            except (psycopg.Error, OSError):
                await registration_failed(bot)
            for preview in await asyncio.to_thread(
                pending_previews, database, bot.id, owner_id, vault
            ):
                await send_plan(bot, owner_id, database, preview)
            for identifier in await asyncio.to_thread(
                pending_acceptance, database, bot.id, owner_id
            ):
                await accept(bot, owner_id, database, identifier, None)
            for identifier in await asyncio.to_thread(
                pending_standalone, database, bot.id, owner_id
            ):
                result = await asyncio.to_thread(
                    standalone, database, vault, identifier, clock()
                )
                with suppress(TelegramAPIError, OSError):
                    await send_plan(bot, owner_id, database, result)
            session = TaskSession(database, vault, bot.id, owner_id)
            if schedules_ready is None:
                with suppress(psycopg.Error, OSError):
                    await asyncio.to_thread(refresh_search, session)
            for item, action in await asyncio.to_thread(pending_undo, session, clock()):
                response = await asyncio.to_thread(
                    undo,
                    session,
                    item,
                    clock(),
                    restore=action == "restore",
                    reading=action == "reading",
                )
                with suppress(TelegramAPIError, OSError):
                    await bot.send_message(
                        owner_id, response.text, reply_markup=response.markup
                    )
            await send_reports(bot, session, clock())
            for identifier in await asyncio.to_thread(pending_reminders, session):
                with suppress(TelegramAPIError, OSError):
                    await show_note(
                        bot, session, f"n:recover:{identifier.hex}", clock(), zone
                    )
            for token in tokens:
                await handle_action(bot, token)
            for message_id in ids:
                with suppress(TelegramAPIError, OSError):
                    await deliver(bot, message_id, None)
            await asyncio.to_thread(
                record_restart, database, bot.id, owner_id, vault, clock()
            )
            await synchronize(bot, owner_id, vault, database, clock(), rebuild=True)
            if schedules_ready:
                schedules_ready.set()
            else:
                with suppress(psycopg.Error, OSError):
                    assistant = AI(session, provider, clock, zone) if provider else None
                    await knowledge_chat.run(bot, session, assistant)
                    if assistant:
                        await asyncio.to_thread(knowledge_ai.process, assistant)
            if speech:
                for message_id in await asyncio.to_thread(
                    interrupted_voice, database, bot.id, owner_id
                ):
                    with suppress(TelegramAPIError, OSError):
                        await listen(bot, message_id)

    async def send_pages(
        bot: Bot,
        text: str,
        rows: list[list[InlineKeyboardButton]] | None = None,
        *,
        question: Question | None = None,
        warning: BudgetWarning | None = None,
        key: MessageKey | None = None,
    ) -> None:
        ids: list[int] = []

        async def send(
            part: str, buttons: list[list[InlineKeyboardButton]] | None = None
        ) -> None:
            markup = InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None
            if key and database and not ids:
                edited = await progress.finish(bot, database, key, part, markup)
                ids.append(edited if isinstance(edited, int) else edited.message_id)
                return
            sent = await send_part(
                bot,
                owner_id,
                part,
                markup,
                warning if not ids else None,
            )
            ids.append(sent.message_id)

        complete = False
        try:
            # Keep each part below Telegram's limit even for non-BMP characters.
            while len(text) > 2000:
                await send(text[:2000])
                text = text[2000:]
            while rows and len(rows) > 50:
                # Keep the final confirmation and cancellation controls together.
                await send(text, rows[:48])
                rows = rows[48:]
                text = "Действия со списком"
            await send(text, rows)
            complete = True
        finally:
            if database and question and ids:
                await asyncio.to_thread(
                    mark_prompt, database, question, ids, incomplete=not complete
                )

    def confirmation(
        kind: DocumentKind, name: str, properties: dict[str, object]
    ) -> str:
        if kind == "task":
            return f"✅ Задача сохранена\n\n{name[:280]}\n\n{schedule(properties).describe(clock())}{series_hint(properties)}"
        return SAVED

    async def deliver(
        bot: Bot,
        message_id: int,
        payload: Capture | None,
        token: UUID | None = None,
        correction: str | None = None,
        choice: str | None = None,
        transcript: str | None = None,
        voice_reply: UUID | None = None,
        after_registration: Callable[[], None] | None = None,
        received: float | None = None,
    ) -> None:
        try:
            if database is None:
                assert payload is not None
                name, _ = save_document(
                    vault, payload.created, payload.text, kind=payload.kind
                )
                await bot.send_message(
                    owner_id,
                    confirmation(
                        payload.kind,
                        payload.text if payload.kind == "task" else name,
                        {},
                    ),
                )
                return

            key = MessageKey(bot.id, owner_id, message_id)
            loop = asyncio.get_running_loop()
            ready = asyncio.Event()

            def registered() -> None:
                loop.call_soon_threadsafe(ready.set)
                if after_registration:
                    after_registration()

            try:
                work = asyncio.create_task(
                    asyncio.to_thread(
                        capture_message,
                        database,
                        vault,
                        key,
                        payload,
                        clock(),
                        token,
                        correction,
                        choice,
                        fast,
                        transcript,
                        speech.directory if speech else None,
                        voice_reply,
                        AI(
                            TaskSession(database, vault, bot.id, owner_id),
                            provider,
                            clock,
                            zone,
                        )
                        if provider
                        else None,
                        registered if payload else None,
                    )
                )
                card = key if not token else None
                if received is not None:
                    work.add_done_callback(lambda _: ready.set())
                    await ready.wait()
                    # Leave headroom for claiming and sending the first card.
                    await asyncio.wait(
                        {work}, timeout=max(received + 0.6 - loop.time(), 0)
                    )
                    if not work.done():
                        await progress.status(bot, database, key)
                outcome = await work
            except (psycopg.Error, OSError):
                await registration_failed(bot)
            try:
                if outcome is None:
                    return
                if speech and not isinstance(outcome, Question):
                    await asyncio.to_thread(
                        speech.clean, database, bot.id, owner_id, clock()
                    )
                if isinstance(outcome, BatchReceipt):
                    await send_pages(
                        bot,
                        outcome.text,
                        outcome.markup.inline_keyboard if outcome.markup else None,
                        key=card,
                    )
                    if outcome.complete:
                        if outcome.events:
                            await warn_overlaps(bot, *outcome.events)
                        await asyncio.to_thread(
                            mark_answered, database, outcome.identifier
                        )
                    elif speech and outcome.partial:
                        await warn(bot, database, key, clock())
                    return
                if isinstance(outcome, Cancelled):
                    await bot.send_message(owner_id, "Создание отменено.")
                    return
                if isinstance(outcome, Question):
                    options = (
                        [
                            ("task", "Создать задачу"),
                            ("note", "Сохранить заметку"),
                            ("both", "Создать оба"),
                        ]
                        if outcome.intent
                        else [
                            (f"day{i}", choice_label(value))
                            for i, value in enumerate(outcome.options)
                        ]
                        + [("skip", "Без срока")]
                    )
                    if outcome.categories:
                        options = [
                            (
                                f"category{tuple(CATEGORIES).index(label)}",
                                label.capitalize(),
                            )
                            for label in outcome.categories
                        ]
                    options.append(("abort", "Отмена"))
                    if outcome.buttons:
                        options = list(outcome.buttons)
                    rows = [
                        [
                            InlineKeyboardButton(
                                text=label,
                                callback_data=f"{action}:{outcome.token.hex}",
                            )
                        ]
                        for action, label in options
                    ]
                    await send_pages(
                        bot, outcome.text, rows, question=outcome, key=card
                    )
                    return
                (
                    document_id,
                    kind,
                    result,
                    properties,
                    source_id,
                    source_name,
                    notice,
                ) = outcome
            except psycopg.Error:
                await registration_failed(bot)
        except PartialPublication as partial:
            await bot.send_message(
                owner_id,
                f"Заметка сохранена на сервере. UUID {partial.source_id}\n"
                f"Задача и расписание не подтверждены. UUID задачи {partial.task_id}\n"
                "Проверьте хранилище и базу данных. Сохраните все версии и перезапустите бота.",
            )
            if speech and database:
                await warn(bot, database, key, clock())
            return
        except AmbiguousNote as error:
            await bot.send_message(
                owner_id,
                f"Не удалось подтвердить запись. Сверьте UUID {error.note_id} и текст "
                "в хранилище с исходным сообщением. Сохраните все версии. "
                "Не переходите по символическим ссылкам.",
            )
            if speech and database:
                await warn(bot, database, key, clock())
            return
        except WriteFailure as failure:
            if isinstance(failure.error, FileExistsError):
                advice = (
                    "Конфликт имён в Inbox. Сравните версии на сервере, включая скрытый "
                    "файл .conflict. Не переходите по символическим ссылкам."
                )
            elif isinstance(failure.error, PermissionError):
                advice = (
                    "Доступ запрещён. Проверьте права бота на хранилище и папку Inbox."
                )
            else:
                advice = (
                    "Не удалось подтвердить запись. Проверьте доступность хранилища, "
                    "свободное место и содержимое Inbox. Затем перезапустите бота."
                )
            await bot.send_message(owner_id, advice)
            if speech and database:
                await warn(bot, database, key, clock())
            return
        lock = "🔒 " if properties.get("private") else ""
        if lock and kind == "task":
            lock = "🔒 Приватная задача\n"
        receipt = None
        if result is None:
            answer = SAVED if kind == "note" else "Задача уже была сохранена."
            if source_id:
                answer += "\n" + SAVED
            selected = document_id if kind == "note" else source_id
            existing_markup = note_buttons(selected) if selected else None
            if card:
                await progress.finish(
                    bot, database, card, lock + notice + answer, existing_markup
                )
            else:
                await bot.send_message(
                    owner_id, lock + notice + answer, reply_markup=existing_markup
                )
        else:
            markup = None
            if kind == "task":
                task = await asyncio.to_thread(read_task, vault, Path("Inbox") / result)
                if task.id != document_id:
                    raise RegistrationError
                markup = await asyncio.to_thread(
                    card_buttons, database, bot.id, owner_id, task
                )
                result = task_title(task, first_line=True)
            answer = confirmation(kind, result, properties)
            if source_name:
                answer += "\n\n" + SAVED
            if kind == "note":
                markup = note_buttons(document_id)
            elif source_id:
                markup = note_buttons(source_id, markup)
                markup.inline_keyboard.insert(
                    0,
                    [
                        InlineKeyboardButton(
                            text="Отменить всё", callback_data=f"undo:{document_id.hex}"
                        )
                    ],
                )
            if not source_id and markup:
                edit = (
                    button("Изменить", "edit", document_id)
                    if kind == "note"
                    else InlineKeyboardButton(
                        text="Изменить", callback_data=open_command(task)
                    )
                )
                markup.inline_keyboard.insert(
                    0,
                    [
                        edit,
                        InlineKeyboardButton(
                            text="Отменить", callback_data=f"undo:{document_id.hex}"
                        ),
                    ],
                )
            answer = lock + notice + answer
            if card:
                try:
                    delivered = await progress.finish(
                        bot, database, card, answer, markup
                    )
                except TelegramBadRequest:
                    return
            else:
                delivered = await bot.send_message(
                    owner_id, answer, entities=heading(answer), reply_markup=markup
                )
            if markup and (type(delivered) is int or isinstance(delivered, Message)):
                receipt = (
                    delivered if isinstance(delivered, int) else delivered.message_id,
                    answer,
                    markup.model_dump_json(exclude_none=True),
                )
            if kind == "task" and properties.get("event_end"):
                await warn_overlaps(bot, document_id)
        await asyncio.to_thread(mark_answered, database, document_id, receipt)

    async def warn_overlaps(bot: Bot, *document_ids: UUID) -> None:
        assert database is not None
        session = TaskSession(database, vault, bot.id, owner_id)
        for overlap in await asyncio.to_thread(
            event_notices, session, set(document_ids), clock()
        ):
            await bot.send_message(owner_id, overlap.text, reply_markup=overlap.markup)

    async def registration_failed(bot: Bot) -> Never:
        with suppress(TelegramAPIError, OSError):
            await bot.send_message(
                owner_id,
                "Не удалось проверить сохранение. Проверьте сервер и подключение "
                "к базе данных. Сохраните исходное сообщение до проверки.",
            )
        raise RegistrationError from None

    return dispatcher


def _safe_diagnostic(record: logging.LogRecord) -> bool:
    # aiogram may include the bot URL, an update or a traceback in its logs.
    if record.levelno < logging.WARNING:
        return False
    record.msg = '{"operation":"%s","level":"%s"}'
    record.args = (record.name, record.levelname)
    record.exc_info = record.exc_text = record.stack_info = None
    return True


async def send_part(
    bot: Bot,
    owner_id: int,
    text: str,
    markup: InlineKeyboardMarkup | None,
    warning: BudgetWarning | None,
) -> Message:
    try:
        return await bot.send_message(owner_id, text, reply_markup=markup)
    except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter):
        if warning:
            await asyncio.to_thread(warning.retry)
        raise


async def run_bot(
    bot: Bot,
    owner_id: int,
    vault: Path,
    database: str,
    *,
    clock: Clock = utc_now,
    provider: Provider | None = None,
) -> None:
    with lease(TaskSession(database, vault, bot.id, owner_id), bot) as receiver:
        await serve(bot, receiver, clock, provider)


async def serve(
    bot: Bot, receiver: Receiver, clock: Clock, provider: Provider | None
) -> None:
    database, vault, _, owner_id = receiver.session
    speech = configured_speech()
    provider = provider or configured_provider()
    dispatcher = create_dispatcher(
        owner_id, vault, database, clock=clock, speech=speech, provider=provider
    )

    schedules_ready = asyncio.Event()

    async def expire_voice() -> None:
        await schedules_ready.wait()
        assert speech
        while True:
            await asyncio.sleep(1)
            with suppress(psycopg.OperationalError):
                await asyncio.to_thread(
                    speech.clean, database, bot.id, owner_id, clock()
                )

    async def worker() -> None:
        await schedules_ready.wait()
        failed = False
        while True:
            # A transient database or I/O failure must not cancel polling in the middle
            # of registering an update or warning the owner.
            try:
                if failed:
                    await asyncio.to_thread(interrupted, database, bot.id, owner_id)
                await send_due(bot, owner_id, vault, database, clock())
                failed = False
            except (psycopg.OperationalError, OSError):
                failed = True
            await asyncio.sleep(1)

    async def reports() -> None:
        await schedules_ready.wait()
        session = TaskSession(database, vault, bot.id, owner_id)
        while True:
            with suppress(psycopg.OperationalError, TelegramAPIError, OSError):
                await send_reports(bot, session, clock())
                if provider:
                    warning = await asyncio.to_thread(
                        AI(session, provider, clock).warning
                    )
                    if warning:
                        await send_part(bot, owner_id, warning.text, None, warning)
            await asyncio.sleep(1)

    async def classify() -> None:
        await schedules_ready.wait()
        session = TaskSession(database, vault, bot.id, owner_id)
        while True:
            with suppress(psycopg.Error, OSError):
                await knowledge_chat.run(
                    bot, session, AI(session, provider, clock) if provider else None
                )
            await asyncio.sleep(2)

    async def assist() -> None:
        await schedules_ready.wait()
        ai = AI(TaskSession(database, vault, bot.id, owner_id), provider, clock)
        while True:
            with suppress(psycopg.Error, OSError):
                await asyncio.to_thread(knowledge_ai.process, ai)
            await asyncio.sleep(2)

    async def index_search() -> None:
        await schedules_ready.wait()
        session = TaskSession(database, vault, bot.id, owner_id)
        while True:
            with suppress(psycopg.Error, OSError):
                await asyncio.to_thread(refresh_search, session, batch_size=32)
            await asyncio.sleep(1)

    async def articles() -> None:
        await schedules_ready.wait()
        while True:
            with suppress(psycopg.OperationalError, TelegramAPIError, OSError):
                if await process_article(bot, owner_id, vault, database, clock):
                    continue
            await asyncio.sleep(1)

    async def refresh() -> None:
        await schedules_ready.wait()
        while True:
            await asyncio.sleep(60)
            with suppress(ValueError, OSError):
                await asyncio.to_thread(versions.expire, vault, clock())
            try:
                await asyncio.to_thread(
                    expire_trash,
                    TaskSession(database, vault, bot.id, owner_id),
                    clock(),
                )
                warning = await asyncio.to_thread(
                    refresh_digest_file, database, bot.id, owner_id, vault, clock()
                )
            except psycopg.OperationalError:
                continue
            if warning:
                with suppress(TelegramAPIError, OSError):
                    await bot.send_message(owner_id, warning)

    async def register_update(pending: asyncio.TaskGroup, update: Update) -> None:
        # Keep registration ordered; only release polling after the input
        # and its privacy decision are committed.
        loop = asyncio.get_running_loop()
        ready = asyncio.Event()
        task = pending.create_task(
            dispatcher.feed_update(
                bot,
                update,
                after_registration=lambda: loop.call_soon_threadsafe(ready.set),
            )
        )
        task.add_done_callback(lambda _: ready.set())
        await ready.wait()

    async def poll() -> None:
        if not provider and not speech:
            await receive(None)
            return
        async with asyncio.TaskGroup() as pending:
            await receive(pending)

    async def receive(pending: asyncio.TaskGroup | None) -> None:
        await dispatcher.emit_startup(bot=bot, schedules_ready=schedules_ready)
        while True:
            try:
                updates = await bot.get_updates(
                    offset=receiver.poll_offset(clock()),
                    timeout=30,
                    allowed_updates=["message", "callback_query"],
                )
                received_at = clock()
                for update in updates:
                    if not receiver.accept(update, received_at):
                        continue
                    if pending and update.message:
                        await register_update(pending, update)
                    elif (
                        pending
                        and update.callback_query
                        and (update.callback_query.data or "").startswith(
                            (
                                "n:structure:",
                                "n:develop:",
                                "qc:accept:",
                                "voice:",
                                "chat:",
                                "temp:pay:",
                                "intent:",
                            )
                        )
                    ):
                        # These buttons already identify a durable version or retry.
                        # Keep accepting privacy commands while work is in flight.
                        pending.create_task(dispatcher.feed_update(bot, update))
                    elif update.message or update.callback_query:
                        await dispatcher.feed_update(bot, update)
                    # Only the next getUpdates request acknowledges this update.
                    receiver.acknowledge(update.update_id)
            except TelegramNetworkError as exc:
                if receiver.archive and exc.method.__api_method__ == "sendMessage":
                    receiver.acknowledge(update.update_id)
                await asyncio.sleep(1)
            except OSError:
                await asyncio.sleep(1)

    async with bot:
        identity = await bot.me()
        receiver.connected()
        if identity.username:
            with suppress(TelegramAPIError, OSError):
                await register_commands(bot, owner_id)
        jobs = [
            asyncio.create_task(poll()),
            asyncio.create_task(worker()),
            asyncio.create_task(articles()),
            asyncio.create_task(index_search()),
            asyncio.create_task(classify()),
            asyncio.create_task(reports()),
            asyncio.create_task(refresh()),
        ]
        if provider:
            jobs.append(asyncio.create_task(assist()))
        if speech:
            jobs.append(asyncio.create_task(expire_voice()))
        try:
            await asyncio.gather(*jobs)
        finally:
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)


def main() -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    owner = os.getenv("TELEGRAM_OWNER_ID", "")
    vault = Path(os.getenv("TEST_VAULT_PATH", ""))
    if not re.fullmatch(r"[1-9][0-9]*:[A-Za-z0-9_-]+", token):
        raise SystemExit("Проверьте TELEGRAM_BOT_TOKEN.")
    if not re.fullmatch(r"[1-9][0-9]{0,18}", owner):
        raise SystemExit("Проверьте TELEGRAM_OWNER_ID.")
    if (
        not vault.is_absolute()
        or vault.is_relative_to(Path.cwd())
        or Path.cwd().is_relative_to(vault)
        or vault.resolve() != vault
    ):
        raise SystemExit("Укажите отдельный TEST_VAULT_PATH вне проекта.")
    database = os.getenv("TEST_DATABASE_URL", "").strip()
    if not database:
        raise SystemExit("Укажите TEST_DATABASE_URL.")
    for logger in (loggers.dispatcher, loggers.event, logging.getLogger("psycopg")):
        logger.addFilter(_safe_diagnostic)
    try:
        bot = Bot(token, default=DefaultBotProperties(link_preview_is_disabled=True))
        asyncio.run(run_bot(bot, int(owner), vault, database))
    except (psycopg.Error, RegistrationError):
        raise SystemExit(
            "Проверьте сервер, TEST_DATABASE_URL и доступ к базе данных."
        ) from None
    except (ValueError, OSError):
        raise SystemExit(
            "Сверьте пару БД и Vault, журналы, маркеры приватности и допуск получателя."
        ) from None
    except Exception:  # noqa: BLE001 - prevent third-party exceptions leaking credentials
        raise SystemExit(
            "Не удалось запустить бота. Проверьте токен и связь с Telegram."
        ) from None


if __name__ == "__main__":
    main()
