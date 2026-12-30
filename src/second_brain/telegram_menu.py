from urllib.parse import quote

from aiogram import Bot
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from second_brain.article_documents import Receipt
from second_brain.diagnostics import COMMANDS
from second_brain.task_lists import VIEWS
from second_brain.vault import DocumentKind

PROMPTS: dict[DocumentKind, str] = {
    "task": "Новая задача\n\nЧто нужно сделать и когда?\nНапример, «Завтра в 12:00 позвонить».",
    "note": "Новая заметка\n\nНапишите текст или добавьте ссылку.",
}


async def register_commands(bot: Bot, owner_id: int) -> None:
    commands = {
        "/ask": "Спросить AI",
        "/chats": "Диалоги",
        "/save_chat": "Сохранить обсуждение",
        "/new": "Новый диалог",
        "/memory": "Личная память и доступ",
        "/temporary": "Временный диалог",
        "/ai": "Управление AI",
        "/budget": "Расходы AI",
        "/review": "Предложения",
        "/search": "Поиск",
        "/private": "Поиск по приватным записям",
        "/menu": "Открыть меню",
        "/today": VIEWS["/today"],
        "/task": "Новая задача",
        "/note": "Новая заметка",
        **VIEWS,
        **COMMANDS,
        "/settings": "Настройки сводки",
    }
    await bot.set_my_commands(
        [
            BotCommand(command=cmd[1:], description=title)
            for cmd, title in commands.items()
        ],
        scope=BotCommandScopeChat(chat_id=owner_id),
    )


async def menu(bot: Bot, owner_id: int, capture: Receipt) -> None:
    name = (await bot.me()).username
    rows = (
        [
            [
                InlineKeyboardButton(
                    text=label,
                    url=f"https://t.me/{name}?text={quote(cmd + ' ', safe='')}",
                )
                for label, cmd in (("＋ Задача", "/task"), ("＋ Заметка", "/note"))
            ]
        ]
        if name
        else []
    )
    for pair in (
        ("/today", "/week"),
        ("/tasks", "/overdue"),
        ("/undated", "/settings"),
    ):
        rows.append(
            [
                InlineKeyboardButton(
                    text=VIEWS.get(cmd, "Настройки"), callback_data=cmd
                )
                for cmd in pair
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(text="Поиск", callback_data="search"),
            InlineKeyboardButton(text="Предложения", callback_data="/review"),
            InlineKeyboardButton(text="AI", callback_data="ai:home"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(text="Спросить AI", callback_data="/ask"),
            InlineKeyboardButton(text="Диалоги", callback_data="/chats"),
        ]
    )
    if capture.markup:
        rows.extend(capture.markup.inline_keyboard)
    await bot.send_message(
        owner_id,
        "Second Brain\n\nВыберите список или добавьте запись.\n\n" + capture.text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


def prompted_kind(message: Message, bot_id: int) -> DocumentKind | None:
    reply = message.reply_to_message
    if (
        reply
        and reply.from_user
        and reply.from_user.id == bot_id
        and not reply.forward_origin
    ):
        for kind, prompt in PROMPTS.items():
            if reply.text == prompt:
                return kind
    return None
