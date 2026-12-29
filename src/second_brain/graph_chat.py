"""Navigate confirmed relations by editing an owner's message in place."""

import asyncio
import re
from contextlib import suppress
from datetime import date
from itertools import pairwise
from typing import NamedTuple
from uuid import UUID, uuid4

import psycopg
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
from psycopg.types.json import Jsonb

from second_brain import graph, graph_entities, graph_paths, notes
from second_brain.preferences import read_preferences
from second_brain.privacy import privacy_mode
from second_brain.search import LINKS, PAGE_SIZE, Card, display_title
from second_brain.search_documents import Document, Snapshot, passages, scan, sections
from second_brain.task_actions import card_buttons
from second_brain.task_versions import Connection, TaskSession
from second_brain.tasks import fit, read_task


class Step(NamedTuple):
    key: str
    version: str
    private: bool
    page: int = 0


def step(doc: Document) -> Step:
    return Step(str(doc.id), doc.version, doc.private)


def button(
    db: Connection,
    session: TaskSession,
    private: bool,
    label: str,
    command: str,
    trail: list[Step],
    message: int | None = None,
) -> InlineKeyboardButton:
    token = uuid4()
    db.execute(
        """INSERT INTO graph_actions(bot_id,owner_id,vault,token,message_id,mode,private,command,trail)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            *session[2:],
            str(session.vault),
            token,
            message,
            privacy_mode(db, *session[2:])[0],
            private,
            command,
            Jsonb(trail),
        ),
    )
    return InlineKeyboardButton(text=label, callback_data=f"graph:{token.hex}")


def entry(
    session: TaskSession, snapshot: Snapshot, key: UUID, private: bool
) -> InlineKeyboardButton | None:
    if not graph.enabled():
        return None
    with psycopg.connect(session.database) as db:
        count = len(graph.relations(db, session, snapshot, private).get(key, {}))
        if not count:
            return None
        return button(
            db,
            session,
            private,
            f"🔗 Связанные материалы · {count}",
            "list",
            [step(snapshot.documents[key])],
        )


def paths(
    session: TaskSession, snapshot: Snapshot, items: list[Card], private: bool
) -> tuple[InlineKeyboardButton, ...]:
    if not any(item.route for item in items):
        return ()
    with psycopg.connect(session.database) as db:
        return tuple(
            button(
                db,
                session,
                private,
                f"{i}. Путь" if len(items) > 1 else "Путь",
                "path",
                [step(snapshot.documents[key]) for key in item.route],
            )
            for i, item in enumerate(items, 1)
            if item.route
        )


def available(session: TaskSession, key: UUID) -> InlineKeyboardButton | None:
    with suppress(psycopg.Error, OSError):
        with psycopg.connect(session.database) as db:
            docs = scan(db, session)
        return entry(session, docs, key, False)
    return None


def bind(session: TaskSession, item: InlineKeyboardButton, message: int) -> None:
    assert item.callback_data
    with psycopg.connect(session.database) as db:
        db.execute(
            "UPDATE graph_actions SET message_id=%s WHERE token=%s AND message_id IS NULL",
            (message, UUID(item.callback_data[6:])),
        )


GROUPS = {
    **graph_entities.GROUPS,
    "note": "Заметки",
    "article": "Статьи",
    "bookmark": "Закладки",
    "forward": "Пересылки",
    "task": "Задачи",
}


def title(doc: Document) -> str:
    if doc.kind == "task":
        return (
            fit(" ".join(doc.body.strip().splitlines()[0].split()), 120)
            if doc.body.strip()
            else "Задача"
        )
    return display_title(doc)


def explanation(
    edges: list[graph.Evidence], docs: dict[UUID, Document], zone: str
) -> str:
    lines = ["Почему связаны?"]
    for edge in edges:
        source = docs[edge.source]
        when = source.saved(zone)
        date = f" · {when:%d.%m.%Y}" if when else ""
        fragment = re.sub(
            r"[a-fA-F0-9]{8}(?:-?[a-fA-F0-9]{4}){3}-?[a-fA-F0-9]{12}",
            "…",
            edge.fragment,
        )
        lines.append(
            f"{title(source)} → {edge.label(source.id)} → {title(docs[edge.target])}\n{edge.origin}{date}\n{fragment}"
        )
    return fit("\n\n".join(lines), 8192)


def reference(edges: list[graph.Evidence], target: UUID) -> tuple[str, str]:
    for edge in edges:
        if edge.target == target and edge.kind == "link":
            path, _, alias = edge.fragment[2:-2].partition("|")
            return path.partition("#")[2].strip(), alias.strip()
    return "", ""


def card(
    session: TaskSession,
    doc: Document,
    docs: dict[UUID, Document],
    links: graph.Graph,
    rows: list[list[InlineKeyboardButton]],
    heading: str,
) -> str:
    if doc.kind == "task":
        task = read_task(session.vault, doc.path)
        if task.properties != doc.fields or task.text != doc.body:
            raise ValueError("Stale task")
        source = next(
            (
                docs[k]
                for k in links.get(doc.id, {})
                if str(k) == doc.fields.get("source_id")
            ),
            None,
        )
        if not task.properties.get("series_id") and (
            markup := card_buttons(session.database, *session[2:], task)
        ):
            rows.extend(markup.inline_keyboard)
        return task.card(
            source_url=notes.task_source_url(session, task)
            if source and "sb_original_source" in task.properties
            else source.url
            if source
            else ""
        )
    if doc.fields.get("source") == "telegram":
        rows.append([notes.button("🔔 Напомнить", "remind", doc.id)])
        if doc.kind == "note":
            rows.append([notes.button("Открыть заметку", "open", doc.id)])
    if doc.kind in LINKS:
        comments = [
            p.text for p in passages(doc) if p.field in {"comment", "meta.comment"}
        ]
        return "\n".join([title(doc), doc.url or "Ссылка недоступна", *comments])
    body = doc.body
    if heading:
        for start, end, section, _ in sections(doc):
            if section.split(" › ")[-1].casefold() == heading.casefold():
                body = doc.body[start:end]
                break
    return title(doc) + "\n\n" + fit(body, 3200)


def view(
    session: TaskSession, message: int, token: UUID
) -> tuple[str, InlineKeyboardMarkup] | None:
    with psycopg.connect(session.database) as db:
        db.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (f"graph:{session.bot_id}:{session.owner_id}:{message}",),
        )
        row = db.execute(
            """SELECT mode,private,command,trail FROM graph_actions
        WHERE bot_id=%s AND owner_id=%s AND vault=%s AND message_id=%s AND token=%s""",
            (*session[2:], str(session.vault), message, token),
        ).fetchone()
        if not row:
            return None
        db.execute(
            """DELETE FROM graph_actions WHERE bot_id=%s AND owner_id=%s AND vault=%s AND message_id=%s""",
            (*session[2:], str(session.vault), message),
        )
        mode, private, command, raw = row
        expired = (
            "Действие устарело. Откройте запись заново через /search.",
            InlineKeyboardMarkup(inline_keyboard=[]),
        )
        if not graph.enabled() or mode != privacy_mode(db, *session[2:])[0]:
            return expired
        trail = [Step(*s) for s in raw]
        snapshot = scan(db, session)
        docs = snapshot.documents
        links = graph.relations(db, session, snapshot, private)
        for i, s in enumerate(trail):
            doc = docs.get(UUID(s.key))
            if (
                not doc
                or step(doc) != s._replace(page=0)
                or (i and doc.id not in links.get(UUID(trail[i - 1].key), {}))
            ):
                root = docs.get(UUID(trail[0].key))
                if not root or root.kind == "summary" or (private and not root.private):
                    return expired
                refresh = button(
                    db, session, private, "Обновить", "list", [step(root)], message
                )
                return "Переход устарел. Обновите список связей.", InlineKeyboardMarkup(
                    inline_keyboard=[[refresh]]
                )
        if command == "home":
            command, trail = "open", trail[:1]
        elif command == "back":
            command, trail = "list", trail[:-1]
        elif command == "open":
            # Validate the closing edge before collapsing a cycle.
            first = next(i for i, s in enumerate(trail) if s.key == trail[-1].key)
            trail = trail[: first + 1]
        current = docs[UUID(trail[-1].key)]
        rows: list[list[InlineKeyboardButton]] = []
        zone = read_preferences(db, *session[2:], "Europe/Moscow").zone
        neighbors = links.get(current.id, {})

        def add(label: str, action: str, path: list[Step]) -> None:
            rows.append([button(db, session, private, label, action, path, message)])

        if command in ("find", "indirect"):
            routes, truncated = graph_paths.walk(links, current.id)
            candidates = [
                route
                for key, route in routes.items()
                if docs[key].kind != "task" and (len(route) > 2 or command == "find")
            ]
            start = trail[-1].page
            lines = [title(current)]
            if not candidates:
                lines.append("Других материалов нет.")
            if truncated:
                lines.append(graph_paths.TRUNCATED)
            for route in candidates[start : start + PAGE_SIZE]:
                target = docs[route[-1]]
                label = title(target)
                lines.append(
                    ("🔒 " if target.private else "")
                    + label
                    + " · "
                    + graph_paths.via(route, docs)
                )
                add(label, "path", trail + [step(docs[k]) for k in route[1:]])
            for label, offset in (
                ("Предыдущая", start - PAGE_SIZE),
                ("Далее", start + PAGE_SIZE),
            ):
                if 0 <= offset < len(candidates):
                    add(label, command, [*trail[:-1], trail[-1]._replace(page=offset)])
            add("Назад", "open", trail)
            text = "\n".join(lines)
        elif command == "list":

            def group_for(key: UUID) -> str:
                if any(
                    edge.kind == "project" and edge.target == key
                    for edge in neighbors[key]
                ):
                    return "sb_projects"
                return graph_entities.kind(docs[key]) or docs[key].kind

            def rank(key: UUID) -> tuple[int, bool, int, UUID]:
                doc = docs[key]
                return (
                    list(GROUPS).index(group_for(key)),
                    not any(e.origin.startswith("владелец") for e in neighbors[key]),
                    -(doc.saved(zone) or date.min).toordinal(),
                    key,
                )

            start = trail[-1].page
            page = sorted(neighbors, key=rank)[start : start + PAGE_SIZE]
            titles = [title(docs[key]) for key in page]
            lines = [title(current)]
            if not page:
                lines.append("Связанных материалов больше нет.")
            if len(neighbors) > PAGE_SIZE:
                lines.append(
                    f"Страница {start // PAGE_SIZE + 1} из {(len(neighbors) - 1) // PAGE_SIZE + 1}"
                )
            for kind, group in GROUPS.items():
                targets = [docs[key] for key in page if group_for(key) == kind]
                if targets:
                    lines.append("\n" + group)
                for target in targets:
                    labels = list(
                        dict.fromkeys(
                            edge.label(current.id) for edge in neighbors[target.id]
                        )
                    )
                    if (
                        target.kind == "task"
                        and target.fields.get("status") == "completed"
                    ):
                        labels.append("выполнена")
                    name = title(target)
                    if titles.count(name) > 1:
                        _, alias = reference(neighbors[target.id], target.id)
                        name += " · " + (
                            fit(alias, 80) or str(page.index(target.id) + 1)
                        )
                    lines.append(
                        ("🔒 " if target.private else "")
                        + name
                        + " · "
                        + ", ".join(labels)
                    )
                    add(name, "open", trail + [step(target)])
            text = "\n".join(lines)
            for label, offset in (
                ("Предыдущая", start - PAGE_SIZE),
                ("Далее", start + PAGE_SIZE),
            ):
                if 0 <= offset < len(neighbors):
                    add(label, "list", [*trail[:-1], trail[-1]._replace(page=offset)])
            add("Назад", "open", trail)
        elif command == "path":
            text = "\n\n".join(
                fit(explanation(links[UUID(a.key)][UUID(b.key)], docs, zone), 3800)
                for a, b in pairwise(trail[-3:])
            )
            add("Открыть материал", "open", trail)
        elif command == "why":
            text = explanation(neighbors[UUID(trail[-2].key)], docs, zone)
            add("Назад", "open", trail)
        else:
            heading = ""
            if len(trail) > 1:
                heading, _ = reference(neighbors[UUID(trail[-2].key)], current.id)
            text = card(session, current, docs, links, rows, heading)
            from second_brain import graph_review

            rows.extend(graph_review.shortcut(db, session, current, message).rows)
            if len(trail) > 1:
                add("Почему связаны?", "why", trail)
            if neighbors:
                add("Через другие записи", "indirect", trail)
                add("Найти связанные", "find", trail)
                add(f"🔗 Связанные материалы · {len(neighbors)}", "list", trail)
            if len(trail) > 1:
                add("Назад", "back", trail)
        if command != "open" or len(trail) > 1:
            add("К исходной записи", "home", trail)
        if any(s.private for s in trail):
            text = "🔒 " + text
        if (
            scan(db, session, snapshot) != snapshot
            or mode != privacy_mode(db, *session[2:])[0]
        ):
            return expired
        return fit(text, 8192), InlineKeyboardMarkup(inline_keyboard=rows)


async def choose(bot: Bot, session: TaskSession, message: int, data: str) -> None:
    with suppress(TelegramAPIError, OSError, psycopg.Error, ValueError):
        result = await asyncio.to_thread(view, session, message, UUID(data[6:]))
        if result:
            text, markup = result
            await bot.edit_message_text(
                text,
                chat_id=session.owner_id,
                message_id=message,
                reply_markup=markup,
                parse_mode=None,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
