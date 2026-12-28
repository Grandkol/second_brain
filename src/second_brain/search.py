"""Owner-scoped local search."""

from pathlib import Path
from typing import NamedTuple
from uuid import UUID

import psycopg

from second_brain.preferences import read_preferences
from second_brain.search_documents import Document, Passage, scan, sections
from second_brain.search_semantic import encode_query, matches
from second_brain.task_versions import TaskSession

LABELS = {
    "note": "Заметка",
    "task": "Задача",
    "article": "Статья",
    "bookmark": "Закладка",
    "forward": "Пересылка",
    "project": "Проект",
    "summary": "Конспект",
}
REASONS = {
    "title": "слова в названии",
    "body": "слова в тексте",
    "comment": "слова в комментарии",
    "author": "слова в тексте автора",
    "summary": "слова в конспекте",
    "url": "часть адреса",
    "repository": "имя репозитория",
}


class Location(NamedTuple):
    id: UUID
    version: str
    path: Path
    offset: int
    private: bool


class Card(NamedTuple):
    text: str
    location: Location | None = None


def excerpt(text: str, offset: int, limit: int) -> str:
    if len(text) <= limit:
        return text
    start = min(max(offset - limit // 3, 0), len(text) - limit)
    end = start + limit
    if start and (left := text.find(" ", start, offset)) >= 0:
        start = left + 1
    if end < len(text) and (right := text.rfind(" ", offset, end)) > offset:
        end = right
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def card(
    doc: Document, p: Passage, query: str, zone: str, semantic: bool = False
) -> Card:
    label = LABELS.get(doc.kind, "Заметка")
    if doc.fields.get("source_kind") == "github":
        label += " · GitHub"
    if date := doc.saved(zone):
        label += f" · {date:%d.%m.%Y}"
    reason = (
        "точный адрес"
        if p.field == "url" and query == doc.url
        else REASONS.get(p.field, "слова в свойствах")
    )
    if semantic:
        reason = (
            "по смыслу в README"
            if p.field == "author" and doc.fields.get("source_kind") == "github"
            else reason.replace("слова", "по смыслу")
        )
    lock = "🔒 " if doc.private else ""
    lines = [lock + f"{doc.title[:120]} · {label}", p.section[:240], reason]
    anchor = max(p.text.casefold().find(query.split()[0].casefold()), 0)
    if p.field != "url":
        lines.append(excerpt(p.text, anchor, 260))
    if doc.kind == "bookmark":
        lines.append("Текст страницы не сохранён.")
    if doc.url:
        lines.append("🔗 " + doc.url)
    offset = (
        p.start + anchor if p.field in ("body", "author", "summary", "comment") else 0
    )
    return Card(
        "\n".join(filter(None, lines)),
        Location(doc.id, doc.version, doc.path, offset, doc.private),
    )


def results(session: TaskSession, query: str, private: bool, zone: str) -> list[Card]:
    with psycopg.connect(session.database, autocommit=True) as db:
        zone = read_preferences(db, session.bot_id, session.owner_id, zone).zone
        vector = encode_query(session, query)
        snapshot = scan(db, session)
        indexed: dict[UUID, str] = dict(
            db.execute(
                "SELECT document_id,version FROM search_passages WHERE bot_id=%s AND owner_id=%s AND field='title'",
                (session.bot_id, session.owner_id),
            ).fetchall()
        )
        incomplete = any(
            indexed.get(d.id) != d.version for d in snapshot.documents.values()
        )
        hits, limitation = matches(
            db,
            session,
            query,
            {k: v for k, v in snapshot.documents.items() if not private or v.private},
            vector,
        )
        cards = [card(doc, p, query, zone, semantic) for doc, p, semantic in hits[:5]]
        if limitation:
            cards.append(Card(limitation))
        if snapshot.incomplete:
            cards.append(
                Card("Результаты неполные. Проверьте повреждённые или спорные записи.")
            )
        if incomplete:
            cards.append(Card("Обход ещё не завершён. Результаты неполные."))
        return cards


def opened(session: TaskSession, location: Location) -> str | None:
    with psycopg.connect(session.database, autocommit=True) as db:
        doc = scan(db, session).documents.get(location.id)
    if (
        not doc
        or doc.private != location.private
        or doc.version != location.version
        or doc.path != location.path
    ):
        return None
    lock = "🔒 " if doc.private else ""
    for first, last, section, field in sections(doc):
        if first <= location.offset < last:
            context = excerpt(doc.body[first:last], location.offset - first, 1600)
            return lock + "\n".join(
                filter(None, [doc.title[:120], str(doc.path), section[:240], context])
            )
    return lock + doc.title[:120] + "\n" + str(doc.path)
