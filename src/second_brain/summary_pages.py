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


def split_pages(entries: list[Entry], limit: int = 3900) -> list[list[Entry]]:
    pages: list[list[Entry]] = [[]]
    size = buttons = 0
    for item in entries:
        cost = len(item.text) + len(item.section) + 14
        count = int(bool(item.command))
        if item.markup:
            count += sum(len(row) for row in item.markup.inline_keyboard)
        if size and (size + cost > limit or buttons + count > 32):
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
    following: UUID | None = None,
    menu: bool = False,
) -> Entry:
    blocks = [title] if title else []
    controls: list[list[InlineKeyboardButton]] = []
    links: list[InlineKeyboardButton] = []
    section = ""
    for item in entries:
        if item.section and item.section != section:
            section = item.section
            blocks.append(section)
        text = item.text
        if item.command:
            number = len(links) + 1
            text = f"{number} · {text}"
            links.append(
                InlineKeyboardButton(
                    text=f"Открыть {number}", callback_data=item.command
                )
            )
        blocks.append(text)
        if item.markup:
            controls.extend(item.markup.inline_keyboard)
    rows = [links[i : i + 3] for i in range(0, len(links), 3)]
    rows.extend(controls)
    if following:
        rows.append(
            [InlineKeyboardButton(text="Далее", callback_data=f"page:{following.hex}")]
        )
    if menu:
        rows.append([InlineKeyboardButton(text="Меню", callback_data="/menu")])
    return Entry(
        "\n\n".join(blocks),
        InlineKeyboardMarkup(inline_keyboard=rows) if rows else None,
    )


def paginate(db: Connection, owner: tuple[int, int], entries: list[Entry]) -> Entry:
    pages = split_pages(entries)
    # Link backward so the first message can only point at committed pages.
    following = None
    for index in reversed(range(len(pages))):
        title = f"Сводка · {index + 1}/{len(pages)}" if len(pages) > 1 else ""
        page = render(pages[index], title=title, following=following)
        if not index:
            return page
        following = uuid4()
        db.execute(
            "INSERT INTO summary_pages VALUES (%s,%s,%s,%s,%s)",
            (
                following,
                *owner,
                page.text,
                page.markup.model_dump_json() if page.markup else None,
            ),
        )
    raise ValueError("Missing summary")
