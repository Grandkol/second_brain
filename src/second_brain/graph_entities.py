"""Resolve confirmed mentions against cards in the same privacy scope."""

import re
from collections.abc import Iterable, Iterator
from typing import NamedTuple
from uuid import UUID

from second_brain import graph, knowledge, mentions
from second_brain.search_documents import Document, Snapshot, prose_lines
from second_brain.vocabulary import matches, normalized

GROUPS = {
    "sb_projects": "Проекты",
    "sb_people": "Люди",
    "sb_technologies": "Технологии",
    "sb_organizations": "Организации",
    "sb_products": "Продукты",
    "sb_works": "Произведения",
    "sb_places": "Места",
}
THRESHOLDS = {
    "sb_people": 2,
    "sb_technologies": 3,
    "sb_organizations": 3,
    "sb_products": 3,
}


class Entity(NamedTuple):
    private: bool
    field: str
    name: str


def kind(doc: Document) -> str:
    if doc.kind == "project":
        return "sb_projects"
    field = str(doc.fields.get("sb_entity", ""))
    return field if doc.kind == "note" and field in GROUPS else ""


def values(doc: Document, field: str) -> Iterator[str]:
    items = doc.fields.get(field)
    if isinstance(items, list):
        for value in items:
            if isinstance(value, str) and value.strip() and len(value) <= 120:
                yield value.strip()


def groups(snapshot: Snapshot) -> dict[Entity, list[Document]]:
    result: dict[Entity, list[Document]] = {}
    for doc in snapshot.documents.values():
        if doc.kind == "summary" or "sb_entity" in doc.fields:
            continue
        for field in mentions.KINDS:
            for name in set(map(graph.canonical, values(doc, field))):
                result.setdefault(Entity(doc.private, field, name), []).append(doc)
    return result


def display(entity: Entity, doc: Document) -> str:
    return next(
        name
        for name in values(doc, entity.field)
        if graph.canonical(name) == entity.name
    )


def substantive(doc: Document, name: str) -> bool:
    subject = normalized(name.split(" (")[0])
    for _, line in prose_lines(knowledge.matching_text(knowledge.material_lines(doc))):
        # Require context in the same clause as the mention. A neighbouring
        # item in an enumeration is not a description of its role.
        for phrase in re.split(
            r"[!?;,:]|\.\s|\s+(?:и|или|либо|and|or)\s+", normalized(line)
        ):
            if not matches(phrase, subject):
                continue
            if re.search(r"\b\w{3,}\b", phrase.replace(subject, " ")):
                return True
    return False


def candidates(snapshot: Snapshot) -> dict[Entity, list[Document]]:
    result: dict[Entity, list[Document]] = {}
    addresses = graph.addresses(snapshot)
    selected = {
        edge.target
        for source in snapshot.documents.values()
        if source.fields.get("projects") or source.fields.get("project_ids")
        for edge in graph.structured(source, addresses)
        if edge.kind == "project"
        and (target := snapshot.documents.get(edge.target))
        and source.private == target.private
        and target.kind == "note"
    }
    for doc in snapshot.documents.values():
        if field := kind(doc) or ("sb_projects" if doc.id in selected else ""):
            names = {graph.canonical(s) for s in (doc.title, *values(doc, "aliases"))}
            if field == "sb_people":
                names.add(graph.canonical(doc.title.split(" (")[0]))
            for name in names:
                result.setdefault(Entity(doc.private, field, name), []).append(doc)
    return result


def identities(
    snapshot: Snapshot, *, unlinked_only: bool = False
) -> dict[tuple[UUID, str, str], Document]:
    cards = candidates(snapshot)
    result = {}
    names = graph.addresses(snapshot)
    projects: dict[UUID, set[UUID]] = {}
    assignments: dict[UUID, set[UUID]] = {}
    for doc in snapshot.documents.values():
        if not (
            doc.relations or doc.fields.get("projects") or doc.fields.get("project_ids")
        ):
            continue
        for edge in graph.structured(doc, names):
            target = snapshot.documents.get(edge.target)
            source = snapshot.documents.get(edge.source)
            if (
                not source
                or not target
                or not source.private == target.private == doc.private
            ):
                continue
            if edge.kind == "project":
                projects.setdefault(source.id, set()).add(target.id)
            if edge.kind == "mention":
                assignments.setdefault(source.id, set()).add(target.id)
    examples: dict[UUID, set[UUID]] = {}
    for key, targets in assignments.items():
        for card_id in targets:
            examples.setdefault(card_id, set()).update(projects.get(key, set()))
    for entity, docs in groups(snapshot).items():
        hits = cards.get(entity, [])
        for doc in docs:
            assigned = assignments.get(doc.id, set())
            choices = [card for card in hits if card.id in assigned] or hits
            if len(choices) > 1:
                context = projects.get(doc.id, set())
                choices = [
                    card for card in choices if context & examples.get(card.id, set())
                ]
            if len(choices) == 1 and doc.id != choices[0].id:
                if unlinked_only and choices[0].id in assigned:
                    continue
                result[doc.id, entity.field, entity.name] = choices[0]
    return result


def family(doc: Document) -> Iterator[tuple[str, str]]:
    from second_brain.source_matches import address, post_key

    yield "id", str(doc.id)
    if doc.kind == "task" and "source_id" in doc.fields:
        yield "id", str(doc.fields["source_id"])
    if body := normalized(doc.body):
        yield "body", body
    if doc.kind in {"article", "bookmark", "forward"}:
        for field in ("url", "final_url", "canonical_url"):
            if url := doc.fields.get(field):
                yield "url", address(str(url))
        if digest := doc.fields.get("source_digest"):
            yield "digest", str(digest)
        if key := post_key(doc.fields):
            yield "post", key
        for key in values(doc, "publication_ids"):
            yield "post", key
        if doc.kind == "forward":
            # A public channel's post URL also appears above the quoted text.
            urls = {
                address(link.rstrip(".,!"))
                for link in re.findall(r"https?://[^\s<>()]+", doc.body)
            }
            urls.discard(address(str(doc.fields.get("url", ""))))
            if len(urls) == 1:
                yield "url", urls.pop()


def independent(docs: Iterable[Document]) -> list[Document]:
    """A forward can bridge both a post ID and an article URL."""
    owners: dict[tuple[str, str], UUID] = {}
    parents: dict[UUID, UUID] = {}
    representatives: dict[UUID, Document] = {}

    def root(key: UUID) -> UUID:
        while key in parents:
            key = parents[key]
        return key

    for doc in docs:
        keys = list(family(doc))
        hits = {root(owners[k]) for k in keys if k in owners}
        head = next(iter(hits), doc.id)
        representatives.setdefault(head, doc)
        for previous in hits - {head}:
            parents[previous] = head
            del representatives[previous]
        owners.update(dict.fromkeys(keys, head))
    return list(representatives.values())
