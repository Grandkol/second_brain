from typing import NamedTuple
from uuid import UUID, uuid4

import psycopg
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from second_brain.task_versions import Connection


class Entry(NamedTuple):
    text: str
    markup: InlineKeyboardMarkup | None = None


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


def paginate(db: Connection, owner: tuple[int, int], entries: list[Entry]) -> Entry:
    pages: list[list[Entry]] = [[]]
    size = 0
    for entry in entries:
        if size and size + len(entry.text) > 4000:
            pages.append([])
            size = 0
        pages[-1].append(entry)
        size += len(entry.text) + 1
    # Link backward so the first message can only point at committed pages.
    following = None
    for index in reversed(range(len(pages))):
        group = pages[index]
        rows = [
            row for item in group if item.markup for row in item.markup.inline_keyboard
        ]
        if following:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="Далее", callback_data=f"page:{following.hex}"
                    )
                ]
            )
        text = "\n".join(item.text for item in group)
        if len(pages) > 1:
            text = f"Сводка · {index + 1}/{len(pages)}\n{text}"
        markup = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
        if not index:
            return Entry(text, markup)
        following = uuid4()
        db.execute(
            "INSERT INTO summary_pages VALUES (%s,%s,%s,%s,%s)",
            (following, *owner, text, markup.model_dump_json() if markup else None),
        )
    raise ValueError("Missing summary")
