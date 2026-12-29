"""Bounded traversal over confirmed relations in a preselected scope."""

import re
from uuid import UUID

from second_brain import graph, graph_entities
from second_brain.search_documents import Document, Passage, passages
from second_brain.tasks import fit

TRUNCATED = "Список неполный. Проверено 100 узлов. Откройте ветку через путь."

type Route = tuple[UUID, ...]


def walk(links: graph.Graph, root: UUID) -> tuple[dict[UUID, Route], bool]:
    routes: dict[UUID, Route] = {}
    for key in (root, *sorted(links.get(root, {}))):
        for target in sorted(links.get(key, {})):
            if target == root or target in routes:
                continue
            if len(routes) == 99:
                return routes, True
            routes[target] = (*routes.get(key, (root,)), target)
    return routes, False


def via(route: Route, docs: dict[UUID, Document]) -> str:
    doc = docs[route[-2]]
    label = "технологию " if graph_entities.kind(doc) == "sb_technologies" else ""
    lock = "🔒 " if any(docs[k].private for k in route[:-1]) else ""
    return lock + "Через " + label + fit(" ".join(doc.title.split()), 120)


def preview(doc: Document) -> Passage:
    parts = passages(doc)
    title = next(parts)
    for part in parts:
        if part.field in ("comment", "meta.comment") or (
            doc.kind not in ("article", "bookmark")
            and part.field in ("body", "author")
            and part.text.strip().lstrip("# ") != doc.title
        ):
            return part
    return title


def projects(query: str, docs: dict[UUID, Document]) -> list[Document]:
    return sorted(
        (
            doc
            for doc in docs.values()
            if graph_entities.kind(doc) == "sb_projects"
            and any(
                re.search(
                    r"(?<!\w)" + re.escape(name) + r"(?!\w)", query, re.IGNORECASE
                )
                for name in (doc.title, *graph_entities.values(doc, "aliases"))
            )
        ),
        key=lambda d: d.path,
    )


def roots(query: str, docs: dict[UUID, Document]) -> list[Document]:
    return projects(query, docs) or [
        d
        for d in docs.values()
        if d.kind != "task" and graph.canonical(query) == graph.canonical(d.title)
    ]
