import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)

from second_brain.notifications import heading
from second_brain.series import paused
from second_brain.summary_pages import Entry, render, split_pages
from second_brain.task_lists import (
    VIEWS,
    due_day,
    local_due,
    open_command,
    overdue,
    task_label,
    telegram_entry,
)
from second_brain.tasks import Task, task_title


def button(label: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=label, callback_data=data)


def daily_lines(
    lists: dict[str, list[Task]],
    local: datetime,
    morning: datetime,
    *,
    recovered: bool = False,
) -> list[Entry]:
    def timely(task: Task) -> bool:
        if task.occurrence:
            zone = ZoneInfo(task.schedule.zone)
            if paused(task.properties, morning.astimezone(zone)) or paused(
                task.properties, local.astimezone(zone)
            ):
                return False
        created = task.properties.get("created")
        if not created:
            return True
        try:
            return datetime.fromisoformat(str(created)) <= morning
        except (ValueError, TypeError):
            return False

    lines: list[Entry] = []
    tomorrow = local.date() + timedelta(days=1)
    groups = {
        "⏰ Просроченные": [] if recovered else lists["/overdue"],
        "Сегодня": [
            item
            for item in lists["/today"]
            if isinstance(item.schedule.due, datetime)
            and (recovered or not overdue(item, local))
        ],
        "Без времени": [
            item
            for item in lists["/today"]
            if not isinstance(item.schedule.due, datetime)
        ],
        "⚠ Срок завтра": [
            item
            for item in lists["/week"]
            if due_day(item, local) == tomorrow
            and (
                "prior_digest" in item.schedule.reminders
                or "days_before 1" in item.schedule.reminders
            )
            and timely(item)
        ],
    }
    for item in lists["advance"]:
        day = due_day(item, local)
        if day and day > tomorrow and timely(item):
            distance = (day - local.date()).days
            groups.setdefault(f"⚠ Срок через {distance} дн.", []).append(item)
    for title, items in groups.items():
        for task in items:
            flag = (
                "⚠ Срок сегодня · "
                if "digest" in task.schedule.reminders
                and due_day(task, local) == local.date()
                and timely(task)
                else ""
            )
            lines.append(
                telegram_entry(
                    task,
                    local,
                    section=title
                    if title != "Сегодня" or groups["⏰ Просроченные"] or recovered
                    else "",
                    today=title == "Сегодня",
                    flag=flag,
                )
            )
    return lines


def morning_groups(lists: dict[str, list[Task]]) -> list[list[InlineKeyboardButton]]:
    rows = []
    without = sum(not isinstance(t.schedule.due, datetime) for t in lists["/today"])
    if without:
        rows.append([button(f"Без времени · {without}", "nav:without:0")])
    if count := len(lists["/overdue"]):
        rows.append([button(f"⏰ Просроченные · {count}", "nav:/overdue:0")])
    return rows


def morning_page(
    lists: dict[str, list[Task]],
    local: datetime,
    index: int,
    warning: str,
    lines: list[Entry],
) -> Entry | None:
    timed = [
        t
        for t in lists["/today"]
        if isinstance(t.schedule.due, datetime) and not overdue(t, local)
    ]
    if not timed:
        return None
    index = min(index, len(timed) - 1)
    task = timed[index]
    due = local_due(task, local)
    assert isinstance(due, datetime)
    hour = task_label(task, local, f"{due:%H:%M}")
    title = "Ближайшее дело" if not index else "Дела на сегодня"
    text = f"{title} · {index + 1} из {len(timed)}\n\n{hour}\n{task_title(task, first_line=True)[:180]}\n\nСводка на {local:%d.%m.%Y}"
    if task.properties.get("private"):
        text += " · 🔒"
    text += f" · Сегодня · {len(lists['/today'])}"
    directions = []
    if index:
        directions.append(button("Предыдущее", f"nav:morning:{index - 1}"))
    if index + 1 < len(timed):
        directions.append(button("Следующее", f"nav:morning:{index + 1}"))
    rows = [directions] if directions else []
    rows.extend(
        [
            [button("Открыть задачу", f"nav:morning:{index}:{open_command(task)}")],
            [button("Весь день", "nav:/today:0")],
        ]
    )
    rows.extend(morning_groups(lists))
    alerts = [
        line
        for line in lines
        if line.section.startswith("⚠") or line.text.startswith("⚠")
    ]
    for line in alerts:
        if line.command == open_command(task):
            text += "\n⚠ Срок сегодня"
        else:
            alert = (
                f"{line.section}\n{line.text}"
                if line.section.startswith("⚠")
                else line.text
            )
            if len((text + alert).encode("utf-16-le")) > 7400:
                text += "\n\nВсе предупреждения — в разделе «Весь день»."
                break
            text += "\n\n" + alert
    if warning:
        text += "\n" + warning
    return Entry(text, InlineKeyboardMarkup(inline_keyboard=rows))


def list_page(
    lists: dict[str, list[Task]],
    local: datetime,
    view: str,
    index: int,
    warning: str = "",
    morning: datetime | None = None,
) -> Entry:
    if view in ("morning", "/today", "without"):
        entries = daily_lines(lists, local, morning or local)
        title = f"Сегодня · {local:%d.%m.%Y} · {len(lists['/today'])}"
        if view == "morning":
            if page := morning_page(lists, local, index, warning, entries):
                return page
            title = f"Сводка на {local:%d.%m.%Y} · Сегодня · {len(lists['/today'])}"
        if view == "without":
            entries = [e for e in entries if e.section == "Без времени"]
            title = f"Сегодня · {local:%d.%m.%Y}"
    else:
        entries = [telegram_entry(t, local) for t in lists[view]]
        title = VIEWS[view]
    if warning:
        title = f"{warning}\n\n{title}"
    pages = split_pages(
        entries or [Entry("Нет задач")], min(3850, 4000 - len(title)), max_buttons=8
    )
    index = min(index, len(pages) - 1)
    page = render(
        pages[index],
        title=title if len(pages) == 1 else f"{title} · {index + 1}/{len(pages)}",
        menu=view != "morning",
        route=f"nav:{view}:{index}",
        previous=f"nav:{view}:{index - 1}" if index else "",
        following=f"nav:{view}:{index + 1}" if index + 1 < len(pages) else "",
    )
    if view == "morning" and page.markup:
        groups = morning_groups(lists)
        if len(groups) > 1 or len(pages) > 1:
            page.markup.inline_keyboard[:0] = groups
    if view in ("without", "/overdue") and page.markup:
        page.markup.inline_keyboard.insert(-1, [button("Весь день", "nav:/today:0")])
    return page


NAV = re.compile(
    r"nav:(morning|without|/today|/tasks|/week|/overdue|/undated):([0-9]{1,9})(?::(/open_[a-z2-7]{26}))?"
)


def return_to(message: Message | None) -> str:
    if message and message.reply_markup:
        for row in message.reply_markup.inline_keyboard:
            for item in row:
                if (
                    item.text == "К списку"
                    and item.callback_data
                    and NAV.fullmatch(item.callback_data)
                ):
                    return item.callback_data
    return ""


def with_return(
    markup: InlineKeyboardMarkup | None, back: str
) -> InlineKeyboardMarkup | None:
    if back:
        rows = markup.inline_keyboard if markup else []
        markup = InlineKeyboardMarkup(
            inline_keyboard=[*rows, [button("К списку", back)]]
        )
    return markup


async def display(
    bot: Bot, owner_id: int, page: Entry, message: Message | None = None, back: str = ""
) -> Message:
    markup = with_return(page.markup, back)
    if message:
        try:
            result = await message.edit_text(
                page.text,
                entities=heading(page.text),
                reply_markup=markup,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            return result if isinstance(result, Message) else message
        except TelegramBadRequest as error:
            if "message is not modified" in error.message:
                return message
            if not any(
                reason in error.message
                for reason in ("message to edit not found", "message can't be edited")
            ):
                raise
    return await bot.send_message(
        owner_id,
        page.text,
        entities=heading(page.text),
        reply_markup=markup,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
