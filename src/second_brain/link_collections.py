"""Review links in message order, without resolving any network addresses."""

import re
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, TypedDict
from uuid import UUID, uuid4

import psycopg
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from psycopg.types.json import Jsonb

from second_brain import material_policy
from second_brain.article_access import allowed, collection_access, grant
from second_brain.article_documents import Receipt, confirmation
from second_brain.article_retry import controls
from second_brain.bulk import assign
from second_brain.series import series_hint
from second_brain.source_matches import CLOSED as NO_MATCH_ACCESS
from second_brain.source_matches import match_receipt
from second_brain.sources import FORMATS, METADATA_ONLY, identify
from second_brain.task_versions import Connection, TaskSession
from second_brain.tasks import schedule

if TYPE_CHECKING:
    from second_brain.article_plans import Plan


class Links(NamedTuple):
    urls: list[str]
    text: str


def extract_links(text: str, entities: list[MessageEntity] | None = None) -> Links:
    """Prefer explicit Telegram ranges (UTF-16), then scan just the gaps."""
    urls: list[str] = []
    rest: list[str] = []

    def plain(fragment: str) -> None:
        end = 0
        for match in re.finditer(r'https?://[^\s<>"«»]+', fragment, re.IGNORECASE):
            url = match[0].rstrip(".,;:!?…")
            while url and url[-1] in ")]":
                close = url[-1]
                if url.count(close) <= url.count("(" if close == ")" else "["):
                    break
                url = url[:-1]
            if not re.match(r"https?://[^/?#]", url, re.IGNORECASE):
                continue
            urls.append(url)
            rest.append(fragment[end : match.start()])
            end = match.start() + len(url)
        rest.append(fragment[end:])

    raw = text.encode("utf-16-le")
    previous = 0
    for entity in sorted(entities or [], key=lambda e: e.offset):
        begin = entity.offset * 2
        end = begin + entity.length * 2
        if entity.type not in (
            "url",
            "text_link",
        ) or not previous <= begin < end <= len(raw):
            continue
        try:
            label = raw[begin:end].decode("utf-16-le")
            gap = raw[previous:begin].decode("utf-16-le")
        except UnicodeError:
            continue
        address = entity.url or label
        if not re.fullmatch(r"https?://[^/?#\s<>][^\s<>]*", address, re.IGNORECASE):
            continue
        plain(gap)
        urls.append(address)
        previous = end
    plain(raw[previous:].decode("utf-16-le"))
    lines = []
    for line in "".join(rest).splitlines():
        if line.strip(' \t.,:;!?…()[]«»<>•–—-🔗"'):
            lines.append(line.strip())
    return Links(urls, "\n".join(lines))


class LinkRow(TypedDict):
    url: str
    kind: str
    included: bool
    scope: str


def new_rows(urls: list[str], private: bool) -> list[LinkRow]:
    return [
        LinkRow(
            url=url,
            kind=identify(url),
            included=True,
            scope="bookmark" if private else "auto",
        )
        for url in urls
    ]


PAGE = 6


def page_rows(plan: "Plan") -> list[tuple[int, LinkRow]]:
    start = plan.page * PAGE
    return list(enumerate(plan.rows[start : start + PAGE], start + 1))


def review(plan: "Plan") -> str:
    lines = ["Подборка ссылок · Проверьте каждую строку отдельно."]
    mode = "🔒 Приватный" if plan.private else "Обычный"
    if plan.editing.startswith("format"):
        return f"Как сохранить материал {plan.editing[6:]}?\n{plan.rows[int(plan.editing[6:]) - 1]['url']}\n{mode}"
    for index, row in page_rows(plan):
        kind = row["kind"]
        volume = (
            "Только ссылка"
            if row["scope"] == "bookmark"
            else METADATA_ONLY.get(
                kind,
                "Только текст"
                if material_policy.text_only(row["scope"])
                else "Текст и изображения",
            )
        )
        status = "" if row["included"] else "Исключено · "
        lines.append(
            f"{index}. {status}{row['url']}\n{FORMATS[kind][0]} · {volume} · {mode}"
        )
    if plan.private:
        lines.append(
            "Разовое разрешение на загрузку действует отдельно для каждого выбранного адреса."
        )
    if plan.comment:
        lines.append(
            f"Комментарий · {plan.comment}\nК какой строке?"
            if not plan.comment_row
            else f"Комментарий к {plan.comment_row} · {plan.comment}"
        )
    if plan.task:
        lines.append(
            f"Поручение · {plan.task}\nК какой строке?"
            if not plan.task_row
            else f"Поручение к {plan.task_row} · {plan.task}"
        )
        lines.append(
            plan.warning or schedule(plan.timing).describe() + series_hint(plan.timing)
        )
    return "\n".join(lines)


def choices(plan: "Plan") -> dict[str, str]:
    buttons = {}
    if plan.editing.startswith("format"):
        row = plan.rows[int(plan.editing[6:]) - 1]
        if identify(row["url"]) != "article":
            buttons["special"] = FORMATS[identify(row["url"])][0]
            buttons["ordinary"] = "Обычная статья"
        buttons["text"] = "Только текст"
        if material_policy.WEB_IMAGES and row["kind"] not in METADATA_ONLY:
            buttons["images"] = "Текст и изображения"
        buttons.update(bookmark="Оставить ссылку", back="Назад", cancel="Отмена")
        return buttons
    for index, row in page_rows(plan):
        toggle = "Исключить" if row["included"] else "Вернуть"
        buttons[f"toggle{index}"] = f"{toggle} {index}"
        if row["included"]:
            buttons[f"format{index}"] = f"Изменить способ {index}"
            if plan.comment:
                buttons[f"comment{index}"] = f"Комментарий к {index}"
            if plan.task:
                buttons[f"task{index}"] = f"Поручение к {index}"
    if plan.page:
        buttons["prev"] = "Предыдущие строки"
    if (plan.page + 1) * PAGE < len(plan.rows):
        buttons["next"] = "Следующие строки"
    if plan.warning:
        buttons["undated"] = "Без срока"
    elif (
        any(row["included"] for row in plan.rows)
        and (not plan.comment or plan.comment_row)
        and (not plan.task or plan.task_row)
    ):
        buttons["save"] = "Сохранить выбранные"
    buttons.update(note="Сохранить заметку", cancel="Отмена")
    return buttons


def edit(plan: "Plan", action: str) -> None:
    if action in ("prev", "next"):
        plan.page += 1 if action == "next" else -1
    elif action.startswith("toggle"):
        index = int(action[6:])
        row = plan.rows[index - 1]
        row["included"] = not row["included"]
        if plan.comment_row == index:
            plan.comment_row = 0
        if plan.task_row == index:
            plan.task_row = 0
    elif action.startswith("format"):
        plan.editing = action
    elif action.startswith("comment"):
        plan.comment_row = int(action[7:])
    elif action.startswith("task"):
        plan.task_row = int(action[4:])
    elif action == "undated":
        plan.warning, plan.timing, plan.known = "", {}, None
    else:
        row = plan.rows[int(plan.editing[6:]) - 1]
        if action in ("ordinary", "special"):
            row["kind"] = identify(row["url"]) if action == "special" else "article"
            row["scope"] = "bookmark" if plan.private else "auto"
        elif action != "back":
            row["scope"] = action
        plan.editing = ""


def enqueue(
    db: Connection,
    vault: Path,
    identifier: UUID,
    plan: "Plan",
    decision: str,
    now: datetime,
) -> str | None:
    """Commit all selected jobs together. Only the original input consumes privacy."""
    silent = False
    for index, row in enumerate(plan.rows, 1):
        if not row["included"]:
            continue
        child = uuid4()
        item = {
            "url": row["url"],
            "source_kind": row["kind"],
            "position": index,
            "task": plan.task if index == plan.task_row else "",
            "comment": plan.comment if index == plan.comment_row else "",
            "task_id": plan.task_id if index == plan.task_row else None,
            "timing": plan.timing if index == plan.task_row else {},
            "separate": "",
        }
        db.execute(
            """INSERT INTO telegram_captures
            (bot_id,chat_id,message_id,note_id,created,private,reply_to,zone,pending_text,article_plan,collection_id)
            SELECT bot_id,chat_id,nextval('collection_messages'),%s,created,private,reply_to,zone,%s,%s,note_id
            FROM telegram_captures WHERE note_id=%s""",
            (child, row["url"], Jsonb(item), identifier),
        )
        db.execute(
            "INSERT INTO article_jobs(note_id,url,scope,accepted) VALUES(%s,%s,%s,true)",
            (child, row["url"], row["scope"]),
        )
        silent = assign(db, child, now)
        if row["scope"] in ("text", "images"):
            db.execute(
                "UPDATE article_jobs SET grant_token=%s WHERE note_id=%s",
                (grant(db, vault, child), child),
            )
    receipt = ("🔒 " if plan.private else "") + "Подборка принята."
    db.execute(
        """UPDATE telegram_captures SET article_plan=%s,answered=true,pending_text=NULL,
        article_preview_pending=false WHERE note_id=%s""",
        (
            Jsonb(
                {
                    "receipt": receipt,
                    "grouped": silent,
                    "decision": decision,
                    "access": plan.access,
                    "kinds": [item["kind"] for item in plan.rows if item["included"]],
                    "task": bool(plan.task),
                    "task_id": plan.task_id,
                }
            ),
            identifier,
        ),
    )
    return None if silent else receipt


CLOSED = "🔒 Условия доступа изменились. Проверьте материалы в хранилище."


def page_result(session: TaskSession, data: str, now: datetime) -> Receipt:
    _, token, number = data.split(":")
    parent = UUID(token)
    with psycopg.connect(session.database) as db:
        if not db.execute(
            "SELECT 1 FROM telegram_captures WHERE note_id=%s AND bot_id=%s AND chat_id=%s",
            (parent, session.bot_id, session.owner_id),
        ).fetchone():
            return Receipt(CLOSED)
        return result(db, session.vault, parent, None, now, int(number)) or Receipt(
            "Подборка обрабатывается."
        )


def result(
    db: Connection,
    vault: Path,
    parent: UUID,
    identifier: UUID | None,
    now: datetime,
    page: int = 0,
) -> Receipt | None:
    rows = db.execute(
        """SELECT note_id, article_plan->>'position',receipt,notified,article_plan->>'task',partial,token
           FROM telegram_captures JOIN article_jobs USING(note_id) LEFT JOIN source_matches USING(note_id)
           WHERE collection_id=%s ORDER BY message_id""",
        (parent,),
    ).fetchall()
    if any(not notified and child != identifier for child, _, _, notified, *_ in rows):
        return None
    if not collection_access(db, vault, parent):
        return Receipt(CLOSED)
    original = db.execute(
        "SELECT private FROM telegram_captures WHERE note_id=%s", (parent,)
    ).fetchone()
    private = original and original[0]
    lines = [("🔒 " if private else "") + "Подборка · Итог"]
    buttons = []
    task = None
    start = page * PAGE
    for child, position, receipt, _, has_task, partial, token in rows[
        start : start + PAGE
    ]:
        if token and (match := match_receipt(db, vault, child)):
            if match == NO_MATCH_ACCESS:
                continue
            lines.append(f"{position}. {match.text[:310]}")
            if match.markup:
                buttons.append(
                    [
                        InlineKeyboardButton(
                            text=f"{position}. Выбрать действие",
                            callback_data=f"match:{token.hex}:review",
                        )
                    ]
                )
            continue
        if not private and not allowed(db, vault, child, bookmark=not partial):
            continue
        detail = receipt if len(receipt) <= 310 else receipt[:309] + "…"
        lines.append(f"{position}. {detail}")
        if has_task and not partial:
            task = child
        if markup := controls(db, child):
            for group in markup.inline_keyboard:
                for control in group:
                    control.text = f"{position}. {control.text}"
                buttons.append(group)
    if len(lines) == 1:
        return Receipt(CLOSED)
    if page:
        buttons.append(
            [
                InlineKeyboardButton(
                    text="Предыдущие строки",
                    callback_data=f"links:{parent.hex}:{page - 1}",
                )
            ]
        )
    if start + PAGE < len(rows):
        buttons.append(
            [
                InlineKeyboardButton(
                    text="Следующие строки",
                    callback_data=f"links:{parent.hex}:{page + 1}",
                )
            ]
        )
    body = "\n\n".join(lines)
    keyboard = InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None
    if task:
        outcome = confirmation(db, vault, task, body, now, keyboard)
        return outcome if identifier else outcome._replace(event=None)
    return Receipt(body, keyboard)
