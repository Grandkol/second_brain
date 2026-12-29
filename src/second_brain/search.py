"""Owner-scoped local search."""

import re
from datetime import date
from pathlib import Path
from typing import NamedTuple
from uuid import UUID

import psycopg

from second_brain import graph, graph_paths, knowledge, mentions
from second_brain.notes import task_source_url
from second_brain.preferences import read_preferences
from second_brain.search_documents import (
    Document,
    Passage,
    Snapshot,
    indexed_words,
    scan,
    sections,
)
from second_brain.search_semantic import encode_query, matches
from second_brain.task_versions import TaskSession
from second_brain.tasks import InvalidTask, fit, read_task
from second_brain.vocabulary import Tags, normalized

LABELS = {
    "note": "Заметка",
    "article": "Статья",
    "bookmark": "Закладка",
    "forward": "Пересылка",
    "project": "Проект",
}
PAGE_SIZE = 5
LINKS = {"article", "bookmark"}


class Filters(NamedTuple):
    kind: str = ""
    tag: str = ""
    period: tuple[date, date] | None = None
    category: str = ""
    entity: tuple[str, str] | None = None

    def includes(self, doc: Document, zone: str, dictionary: Tags) -> bool:
        if self.kind and self.kind != doc.kind:
            return False
        if self.tag and not set(
            map(normalized, dictionary.variants(self.tag))
        ).intersection(map(normalized, values(doc, "tags"))):
            return False
        if self.category and normalized(self.category) not in map(
            normalized, categories(doc)
        ):
            return False
        if self.entity:
            field, name = self.entity
            if normalized(name) not in map(normalized, values(doc, field)):
                return False
        if self.period:
            saved = doc.saved(zone)
            return saved is not None and self.period[0] <= saved <= self.period[1]
        return True


def values(doc: Document, field: str) -> list[str]:
    value = doc.fields.get(field)
    values = value if isinstance(value, list) else [value]
    return [tag.strip() for tag in values if isinstance(tag, str) and tag.strip()]


def categories(doc: Document) -> list[str]:
    branches: list[str] = []
    for path in values(doc, "categories"):
        parts = path.split("/")
        if len(parts) <= 3 and all(parts):
            branches.extend("/".join(parts[:end]) for end in range(1, len(parts) + 1))
    return branches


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


def visible(doc: Document, private: bool, *, linked: bool = False) -> bool:
    # Tasks are reachable via their source, never standalone search hits.
    return (not private or doc.private) and (
        doc.kind in LABELS or (linked and doc.kind == "task")
    )


def available_values(
    session: TaskSession, private: bool, previous: tuple[Location, ...]
) -> dict[str, list[str]] | None:
    with psycopg.connect(session.database, autocommit=True) as db:
        documents = scan(db, session).documents
        dictionary = knowledge.settings(db, session).tags
    if not current(documents, previous):
        return None
    choices: dict[str, set[str]] = {}
    for doc in documents.values():
        if visible(doc, private) and doc.private == private:
            choices.setdefault("categories", set()).update(categories(doc))
            for tag in values(doc, "tags"):
                choices.setdefault("tags", set()).update(dictionary.variants(tag))
            for field in mentions.KINDS:
                choices.setdefault(field, set()).update(values(doc, field))
    return {key: sorted(options) for key, options in choices.items()}


class Card(NamedTuple):
    text: str
    location: Location | None = None
    remind: bool = False
    linked: bool = False
    kind: str = ""
    url: str = ""
    task: Location | None = None
    title: str = ""
    route: graph_paths.Route = ()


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


def display_title(doc: Document) -> str:
    title = " ".join(doc.title.split())
    if doc.kind == "forward" and title == doc.path.stem and doc.fields.get("published"):
        title = title.removeprefix(f"{str(doc.fields['published'])[:10]} ")
    label = "Задача" if doc.kind == "task" else LABELS[doc.kind]
    if (
        not title
        or title
        in {doc.url, f"{label} {doc.id}", f"{label} {doc.id.hex[:8]}", str(doc.id)}
        or re.fullmatch(r"\d{8}-\d{6}-[a-f0-9-]{36}", title)
    ):
        return label
    return fit(title, 160)


def card(doc: Document, p: Passage, query: str, zone: str) -> Card:
    anchor = max(p.text.casefold().find(query.split()[0].casefold()), 0)
    offset = p.start + anchor if p.field in ("body", "author", "comment") else 0
    title = display_title(doc)
    lines = []
    if doc.kind in LINKS and not doc.url:
        lines.append("Ссылка недоступна")
    if p.field in ("comment", "meta.comment"):
        lines.append("💬 " + fit(" ".join(excerpt(p.text, anchor, 160).split()), 340))
    elif doc.kind not in LINKS:
        section = p.section.removeprefix(doc.title + " › ")
        if section and section != title:
            lines.append(fit(section, 140))
        if p.field not in ("title", "url"):
            quote = " ".join(excerpt(p.text, anchor, 180).split())
            if quote and quote not in (title, section, doc.url):
                lines.append(fit(quote, 380))
    if date := doc.saved(zone):
        title += f" · {date:%d.%m.%Y}"
    return Card(
        "\n".join(lines),
        locate(doc, offset),
        supports_reminder(doc),
        kind=doc.kind,
        url=doc.url,
        title=title,
    )


class State(NamedTuple):
    private: bool
    query: str = ""
    page: int = 0
    filters: Filters = Filters()
    previous: tuple[Location, ...] = ()
    project: Location | None = None


def unchanged(session: TaskSession, snapshot: Snapshot) -> bool:
    with psycopg.connect(session.database, autocommit=True) as db:
        return scan(db, session, snapshot) == snapshot


class Ambiguity(NamedTuple):
    names: list[str]
    snapshot: Snapshot
    projects: tuple[Location, ...] = ()


def results(
    session: TaskSession,
    state: State,
    zone: str,
) -> tuple[list[Card], bool, Snapshot] | Ambiguity | None:
    private, query, page, filters, previous, project = state
    with psycopg.connect(session.database, autocommit=True) as db:
        zone = read_preferences(db, session.bot_id, session.owner_id, zone).zone
        vector = encode_query(session, query)
        snapshot = scan(db, session)
        if not current(snapshot.documents, previous):
            return None
        dictionary = knowledge.settings(db, session).tags
        indexed = indexed_words(db, session)
        documents = {
            k: v
            for k, v in snapshot.documents.items()
            if visible(v, private) and filters.includes(v, zone, dictionary)
        }
        incomplete = any(indexed.get(d.id) != d.version for d in documents.values())
        options = dictionary.options(query)
        if len(options) > 1:
            scoped = [
                name
                for name in options
                if any(
                    doc.private == private
                    and Filters(tag=name).includes(doc, zone, dictionary)
                    for doc in documents.values()
                )
            ]
            if scoped:
                return Ambiguity(scoped, snapshot)
            # No confirmed meaning in this scope. Match just the spelling.
            vector = None
        terms = dictionary.variants(query)
        hits, limitation = matches(db, session, query, documents, vector, terms)
        start = page * PAGE_SIZE
        links = graph.relations(db, session, snapshot, private)
        truncated = False
        routes: dict[UUID, graph_paths.Route] = {}
        scope = {k: d for k, d in snapshot.documents.items() if visible(d, private)}
        projects = graph_paths.projects(query, scope) if graph.enabled() else []
        if project:
            projects = [d for d in projects if locate(d) == project]
            if not projects:
                return None
        elif len(projects) > 1:
            return Ambiguity(
                [
                    ("🔒 " if d.private else "")
                    + display_title(d)
                    + " · "
                    + (d.path.parent.name or d.path.stem)
                    for d in projects
                ],
                snapshot,
                tuple(map(locate, projects)),
            )
        roots = projects or [
            d
            for d in scope.values()
            if graph.canonical(query) == graph.canonical(d.title)
        ]
        if graph.enabled() and len(roots) == 1:
            root = roots[0]
            routes, truncated = graph_paths.walk(links, root.id)
            if projects or root.id not in {d.id for d, _ in hits}:
                hits = [
                    (d, p)
                    for d, p in hits
                    if d.id != root.id and (not project or d.kind != "project")
                ]
                if root.id in documents:
                    exact = sum(
                        p.field in {"url", "repository"}
                        and query.casefold() == p.text.casefold()
                        for _, p in hits
                    )
                    hits.insert(exact, (root, graph_paths.preview(root)))
            found = {doc.id for doc, _ in hits}
            hits.extend(
                (documents[k], graph_paths.preview(documents[k]))
                for k in routes
                if k in documents and k not in found
            )
        cards = []
        for doc, passage in hits[start : start + PAGE_SIZE]:
            related = links.get(doc.id, {})
            tasks = [
                snapshot.documents[k]
                for k in related
                if snapshot.documents[k].kind == "task"
            ]
            task = locate(tasks[0]) if doc.kind in LINKS and len(tasks) == 1 else None
            result = card(doc, passage, query, zone)
            if route := routes.get(doc.id):
                detail = graph_paths.via(route, snapshot.documents)
                result = result._replace(
                    text="\n".join(filter(None, [result.text, detail])), route=route
                )
            cards.append(
                result._replace(
                    linked=bool(related) and (len(related) > 1 or task is None),
                    task=task,
                )
            )
        if truncated:
            cards.append(Card(graph_paths.TRUNCATED))
        if limitation:
            cards.append(Card(limitation))
        if graph.enabled() and any(
            not private or locked for group in snapshot.conflicts for _, locked in group
        ):
            cards.append(
                Card(
                    "Конфликт UUID. Сверьте пути в /review → Дубликаты. Результаты неполные."
                )
            )
        elif snapshot.incomplete:
            cards.append(
                Card("Результаты неполные. Проверьте повреждённые или спорные записи.")
            )
        if incomplete:
            cards.append(Card("Обход ещё не завершён. Результаты неполные."))
        return cards, len(hits) > start + PAGE_SIZE, snapshot


def locate(doc: Document, offset: int = 0) -> Location:
    return Location(doc.id, doc.version, doc.path, offset, doc.private)


class Details(NamedTuple):
    snapshot: Snapshot
    text: str
    related: list[Card]
    tasks: tuple[Location, ...] = ()
    remind: bool = False
    back: Location | None = None


def opened(
    session: TaskSession, location: Location, private: bool, parent: Location | None
) -> Details | None:
    with psycopg.connect(session.database, autocommit=True) as db:
        snapshot = scan(db, session)
        links = graph.relations(db, session, snapshot, private)
    documents = snapshot.documents
    doc = documents.get(location.id)
    if (
        not doc
        or not visible(doc, private, linked=parent is not None)
        or locate(doc, location.offset) != location
    ):
        return None
    ids = links.get(doc.id, {})
    linked = sorted((documents[key] for key in ids), key=lambda d: d.path)
    if parent and not any(locate(other, parent.offset) == parent for other in linked):
        return None
    back = (
        parent
        if parent and documents[parent.id].kind in {"note", "project", "forward"}
        else None
    )
    cards = [
        Card(
            "",
            locate(item),
            supports_reminder(item),
            kind=item.kind,
            url=item.url,
            title=display_title(item),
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
        return Details(snapshot, text + "\n" + str(doc.path), cards, back=back)
    tasks = tuple(locate(item) for item in linked if item.kind == "task")
    if doc.kind in LINKS:
        return Details(
            snapshot,
            lock + (doc.url or "Ссылка недоступна"),
            cards,
            tasks,
            supports_reminder(doc),
        )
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
        back,
    )
