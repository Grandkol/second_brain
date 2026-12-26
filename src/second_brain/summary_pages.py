from collections import Counter
from typing import NamedTuple
from uuid import UUID, uuid4

import psycopg
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from second_brain.task_versions import Connection


class Entry(NamedTuple):
    text: str
    markup: InlineKeyboardMarkup | None = None
    command: str = ""
    section: str = ""
    label: str = ""
    compact: bool = False


def initialize_pages(db: Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS summary_pages(
        token uuid PRIMARY KEY, bot_id bigint NOT NULL, owner_id bigint NOT NULL,
        body text NOT NULL, buttons text)""")


def read_page(database: str, bot_id: int, owner_id: int, token: UUID) -> Entry | None:
    with psycopg.connect(database) as db:
        row = db.execute(
            "SELECT body,buttons FROM summary_pages WHERE token=%s AND bot_id=%s AND owner_id=%s",
            (token, bot_id, owner_id),
        ).fetchone()
        if not row:
            return None
        return Entry(
            str(row[0]),
            InlineKeyboardMarkup.model_validate_json(str(row[1])) if row[1] else None,
        )


def split_pages(
    entries: list[Entry], limit: int = 3900, *, max_buttons: int = 32
) -> list[list[Entry]]:
    pages: list[list[Entry]] = [[]]
    size = buttons = 0
    for item in entries:
        cost = len(item.text.encode("utf-16-le")) // 2 + len(item.section) + 14
        count = int(bool(item.command))
        if item.markup:
            count += sum(len(row) for row in item.markup.inline_keyboard)
        if size and (size + cost > limit or buttons + count > max_buttons):
            pages.append([])
            size = buttons = 0
        pages[-1].append(item)
        size += cost
        buttons += count
    return pages


def render(
    entries: list[Entry],
    *,
    title: str = "",
    previous: str = "",
    following: str = "",
    menu: bool = False,
    route: str = "",
) -> Entry:
    blocks = [title] if title else []
    controls: list[list[InlineKeyboardButton]] = []
    links: list[InlineKeyboardButton] = []
    section = ""
    labels = [e.label if len(e.label) <= 37 else e.label[:36] + "…" for e in entries]
    counts = Counter(labels)
    compact = bool(route) and all(
        e.compact and not e.section and len(e.label) <= 37 for e in entries
    )
    if compact:
        blocks.append("Выберите дело, чтобы открыть его.")
    for item, label in zip(entries, labels, strict=True):
        if item.section and item.section != section:
            section = item.section
            blocks.append(section)
        text = item.text
        if item.command:
            data = f"{route}:{item.command}" if route else item.command
            if counts[label] > 1 or label in ("Меню", "Назад", "Далее", "Весь день"):
                context = f"№{len(links) + 1} · "
                label = context + label
                text = context + text
            links.append(InlineKeyboardButton(text=label, callback_data=data))
        if not compact:
            blocks.append(text)
        if item.markup:
            controls.extend(item.markup.inline_keyboard)
    rows = [[link] for link in links]
    rows.extend(controls)
    navigation = [
        InlineKeyboardButton(text=name, callback_data=data)
        for name, data in [("Назад", previous), ("Далее", following)]
        if data
    ]
    if navigation:
        rows.append(navigation)
    if menu:
        rows.append([InlineKeyboardButton(text="Меню", callback_data="/menu")])
    return Entry(
        "\n\n".join(blocks),
        InlineKeyboardMarkup(inline_keyboard=rows) if rows else None,
    )


def paginate(db: Connection, owner: tuple[int, int], entries: list[Entry]) -> Entry:
    pages = split_pages(entries)
    # Missed deliveries are a fixed snapshot. Keep both directions after restart.
    tokens = [uuid4() for _ in pages]
    results = []
    for index, entries_page in enumerate(pages):
        title = f"Сводка · {index + 1}/{len(pages)}" if len(pages) > 1 else ""
        page = render(
            entries_page,
            title=title,
            previous=f"page:{tokens[index - 1].hex}" if index else "",
            following=f"page:{tokens[index + 1].hex}" if index + 1 < len(pages) else "",
        )
        results.append(page)
        if len(pages) > 1:
            db.execute(
                "INSERT INTO summary_pages VALUES (%s,%s,%s,%s,%s)",
                (
                    tokens[index],
                    *owner,
                    page.text,
                    page.markup.model_dump_json() if page.markup else None,
                ),
            )
    return results[0]
