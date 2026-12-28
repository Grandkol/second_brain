"""Owner-scoped local search."""

import re
from datetime import date
from pathlib import Path
from typing import NamedTuple
from uuid import UUID

import psycopg

from second_brain.notes import task_source_url
from second_brain.preferences import read_preferences
from second_brain.search_documents import (
    Document,
    Passage,
    Snapshot,
    indexed_words,
    prose_lines,
    scan,
    sections,
)
from second_brain.search_semantic import encode_query, matches
from second_brain.task_versions import TaskSession
from second_brain.tasks import InvalidTask, read_task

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


class Filters(NamedTuple):
    kind: str = ""
    tag: str = ""
    period: tuple[date, date] | None = None

    def includes(self, doc: Document, zone: str) -> bool:
        if self.kind and self.kind != doc.kind:
            return False
        if self.tag and self.tag not in tags(doc):
            return False
        if self.period:
            saved = doc.saved(zone)
            return saved is not None and self.period[0] <= saved <= self.period[1]
        return True


def tags(doc: Document) -> list[str]:
    value = doc.fields.get("tags")
    values = value if isinstance(value, list) else [value]
    return [tag.strip() for tag in values if isinstance(tag, str) and tag.strip()]


class Location(NamedTuple):
    id: UUID
    version: str
    path: Path
    offset: int
    private: bool


def current(documents: dict[UUID, Document], previous: tuple[Location, ...]) -> bool:
    return all(
        (doc := documents.get(loc.id)) is not None and locate(doc, loc.offset) == loc
        for loc in previous
    )


def available_tags(
    session: TaskSession, private: bool, previous: tuple[Location, ...]
) -> list[str] | None:
    with psycopg.connect(session.database, autocommit=True) as db:
        documents = scan(db, session).documents
    if not current(documents, previous):
        return None
    return sorted(
        {tag for d in documents.values() if not private or d.private for tag in tags(d)}
    )


class Card(NamedTuple):
    text: str
    location: Location | None = None
    remind: bool = False
    linked: bool = False


def supports_reminder(doc: Document) -> bool:
    return doc.fields.get("source") == "telegram" and doc.kind in {
        "note",
        "article",
        "forward",
        "bookmark",
    }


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
        locate(doc, offset),
        supports_reminder(doc),
    )


class State(NamedTuple):
    private: bool
    query: str = ""
    page: int = 0
    filters: Filters = Filters()
    previous: tuple[Location, ...] = ()


def unchanged(session: TaskSession, snapshot: Snapshot) -> bool:
    with psycopg.connect(session.database, autocommit=True) as db:
        return scan(db, session, snapshot) == snapshot


def results(
    session: TaskSession,
    state: State,
    zone: str,
) -> tuple[list[Card], bool, Snapshot] | None:
    private, query, page, filters, previous = state
    with psycopg.connect(session.database, autocommit=True) as db:
        zone = read_preferences(db, session.bot_id, session.owner_id, zone).zone
        vector = encode_query(session, query)
        snapshot = scan(db, session)
        if not current(snapshot.documents, previous):
            return None
        indexed = indexed_words(db, session)
        documents = {
            k: v
            for k, v in snapshot.documents.items()
            if (not private or v.private) and filters.includes(v, zone)
        }
        incomplete = any(indexed.get(d.id) != d.version for d in documents.values())
        hits, limitation = matches(db, session, query, documents, vector)
        start = page * 5
        links = relations(snapshot.documents, private)
        cards = [
            card(doc, p, query, zone, semantic)._replace(linked=doc.id in links)
            for doc, p, semantic in hits[start : start + 5]
        ]
        if limitation:
            cards.append(Card(limitation))
        if snapshot.incomplete:
            cards.append(
                Card("Результаты неполные. Проверьте повреждённые или спорные записи.")
            )
        if incomplete:
            cards.append(Card("Обход ещё не завершён. Результаты неполные."))
        return cards, len(hits) > start + 5, snapshot


def locate(doc: Document, offset: int = 0) -> Location:
    return Location(doc.id, doc.version, doc.path, offset, doc.private)


class Details(NamedTuple):
    snapshot: Snapshot
    text: str
    related: list[Card]
    tasks: tuple[Location, ...] = ()
    remind: bool = False


def relations(documents: dict[UUID, Document], private: bool) -> dict[UUID, set[UUID]]:
    # Resolve short names across the whole Vault before applying the chat scope.
    names: dict[str, set[UUID]] = {}
    for item in documents.values():
        for key in (item.path.stem, str(item.path.with_suffix(""))):
            names.setdefault(key.casefold(), set()).add(item.id)

    def targets(item: Document) -> set[UUID]:
        ids = set(item.sources)
        projects = item.fields.get("project_ids")
        if isinstance(projects, list):
            for value in projects:
                try:
                    ids.add(UUID(str(value)))
                except ValueError:
                    continue
        prose = "\n".join(line for _, line in prose_lines(item.body))
        prose = re.sub(r"(`+).*?\1", "", prose, flags=re.DOTALL)
        for link in re.finditer(
            r"(?<![!\\])\[\[([^\]|#\n]+)(?:[#|][^\]\n]*)?\]\]", prose
        ):
            candidates = names.get(
                link[1].strip().casefold().removesuffix(".md"), set()
            )
            if len(candidates) == 1:
                ids.update(candidates)
        return ids

    links: dict[UUID, set[UUID]] = {}
    for item in documents.values():
        if private and not item.private:
            continue
        for target in targets(item):
            other = documents.get(target)
            if other and item.id != target and (not private or other.private):
                links.setdefault(item.id, set()).add(target)
                links.setdefault(target, set()).add(item.id)
    return links


def opened(
    session: TaskSession, location: Location, private: bool, parent: Location | None
) -> Details | None:
    with psycopg.connect(session.database, autocommit=True) as db:
        snapshot = scan(db, session)
    documents = snapshot.documents
    doc = documents.get(location.id)
    if (
        not doc
        or locate(doc, location.offset) != location
        or (private and not doc.private)
    ):
        return None
    ids = relations(documents, private).get(doc.id, set())
    linked = sorted((documents[key] for key in ids), key=lambda d: d.path)
    if parent and not any(locate(other, parent.offset) == parent for other in linked):
        return None
    cards = [
        Card(
            ("🔒 " if item.private else "")
            + item.title[:120]
            + " · "
            + LABELS[item.kind],
            locate(item),
        )
        for item in linked
    ]
    lock = "🔒 " if doc.private else ""
    if doc.kind == "task":
        try:
            task = read_task(session.vault, doc.path)
        except InvalidTask:
            return None
        if task.properties != doc.fields or task.text != doc.body:
            return None
        source = next(
            (item for item in linked if str(item.id) == doc.fields.get("source_id")),
            None,
        )
        url = task_source_url(session, task) if source else ""
        text = lock + task.card(source_url=url)
        if url and url not in text:
            text += "\n🔗 " + url
        return Details(snapshot, text + "\n" + str(doc.path), cards)
    tasks = tuple(locate(item) for item in linked if item.kind == "task")
    lines = [doc.title[:120]]
    for first, last, section, field in sections(doc):
        if first <= location.offset < last:
            lines.extend(
                [
                    section[:240],
                    excerpt(doc.body[first:last], location.offset - first, 1600),
                ]
            )
            break
    if doc.url:
        lines.append("🔗 " + doc.url)
    lines.append(str(doc.path))
    return Details(
        snapshot,
        lock + "\n".join(filter(None, lines)),
        cards,
        tasks,
        supports_reminder(doc),
    )
