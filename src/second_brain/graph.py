"""Directed, locally verifiable relations in a Vault snapshot."""

import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple
from unicodedata import normalize
from uuid import UUID

from psycopg.types.json import Jsonb

from second_brain import graph_block
from second_brain.search_documents import Document, Snapshot, prose_lines
from second_brain.task_versions import Connection, TaskSession

LINK = re.compile(r"(?<![!\\])\[\[([^\]|#\n]+)(?:[#|][^\]\n]*)?\]\]")
LABELS = graph_block.LABELS


def enabled() -> bool:
    return os.environ.get("GRAPH_ENABLED") != "0"


class Evidence(NamedTuple):
    source: UUID
    target: UUID
    kind: str
    fragment: str
    origin: str
    carrier: UUID | None = None

    def label(self, current: UUID) -> str:
        return LABELS[self.kind][self.source != current]


type Graph = dict[UUID, dict[UUID, list[Evidence]]]
type Names = dict[str, set[UUID | None]]


def canonical(value: str) -> str:
    return normalize("NFC", value.strip()).casefold()


type Lookups = dict[str, list[str]]


def resolve(
    names: Names,
    link: str,
    identifier: object = None,
    *,
    lookups: Lookups | None = None,
) -> UUID | None:
    candidates: set[UUID | None] = set()
    if link:
        match = LINK.fullmatch(link)
        if not match:
            return None
        address = canonical(match[1]).removesuffix(".md")
        candidates = names.get(address, set())
        if lookups is not None:
            # Empty and ambiguous results must be invalidated on a future move too.
            lookups[address] = sorted(map(str, candidates))
    if identifier is not None:
        try:
            key = UUID(str(identifier))
        except ValueError:
            return None
        # A renamed target can still be resolved by its stable identifier.
        return key if not candidates or candidates == {key} else None
    return next(iter(candidates)) if len(candidates) == 1 else None


def project_pairs(doc: Document) -> list[tuple[object, str]] | None:
    ids = doc.fields.get("project_ids", [])
    links = doc.fields.get("projects", [])
    if (
        not isinstance(ids, list)
        or not isinstance(links, list)
        or any(not isinstance(link, str) for link in links)
        or (ids and links and len(ids) != len(links))
    ):
        return None
    return list(zip(ids or [None] * len(links), links or [""] * len(ids), strict=True))


def structured(
    doc: Document, names: Names, *, lookups: Lookups | None = None
) -> Iterator[Evidence]:
    def target_for(link: str, key: object = None) -> UUID | None:
        return resolve(names, link, key, lookups=lookups)

    fields = doc.fields
    for key, link in project_pairs(doc) or ():
        if target := target_for(link, key):
            yield Evidence(
                doc.id, target, "project", link, "владелец · выбранный проект"
            )
    if target := target_for(
        str(fields.get("source_link", "")), fields.get("source_id")
    ):
        kind = "task" if doc.kind == "task" else "source"
        yield Evidence(
            doc.id,
            target,
            kind,
            str(fields.get("source_link", "")),
            "владелец · источник записи",
        )

    for line in doc.relations if enabled() else ():
        item = graph_block.parse(line)
        if item and target_for(item.link, item.other):
            if item.source and target_for(item.from_link, item.source) != item.source:
                continue
            source, target = item.endpoints(doc.id)
            origin = "владелец" if item.origin == "owner" else "автоматически"
            yield Evidence(
                source,
                target,
                item.kind,
                item.link,
                f"{origin} · {item.recorded:%d.%m.%Y}",
            )


def evidence(
    doc: Document,
    names: Names,
    previous: dict[str, str],
    bindings: dict[str, str],
    *,
    lookups: Lookups | None = None,
) -> Iterator[Evidence]:
    yield from structured(doc, names, lookups=lookups)
    prose = "\n".join(line for _, line in prose_lines(doc.body))
    prose = re.sub(r"(`+).*?\1", " ", prose, flags=re.DOTALL)
    for match in LINK.finditer(prose):
        # A binding is evidence only while the same reference is still present.
        # Keep it through conflicts so a replacement cannot steal the address.
        if match[0] in previous:
            bindings[match[0]] = previous[match[0]]
        if target := resolve(names, match[0], previous.get(match[0]), lookups=lookups):
            bindings[match[0]] = str(target)
            origin = (
                "текст источника"
                if doc.kind in {"article", "forward"}
                else "владелец · ссылка в тексте"
            )
            yield Evidence(doc.id, target, "link", match[0], origin)


def addresses(snapshot: Snapshot) -> Names:
    names: Names = {}
    documents = snapshot.documents
    paths: dict[Path, UUID | None] = {path: None for path in snapshot.unavailable}
    paths.update({doc.path: doc.id for doc in documents.values()})
    for path, identifier in paths.items():
        for key in (path.stem, str(path.with_suffix(""))):
            names.setdefault(canonical(key), set()).add(identifier)

    return names


def restricted_blocks(documents: dict[UUID, Document], allowed: set[UUID]) -> set[UUID]:
    """Collect carriers and derived mentions that cannot leave their scope."""
    blocked = set()
    for doc in documents.values():
        for line in doc.relations:
            entry = graph_block.parse(line)
            if not entry:
                blocked.add(doc.id)
                continue
            ends = entry.endpoints(doc.id)
            if doc.id not in allowed or not set(ends) <= allowed:
                blocked.add(doc.id)
                if entry.kind == "mention":
                    blocked.update(ends)
    return blocked


class Indexed(NamedTuple):
    version: str
    private: bool
    bindings: dict[str, str]
    edges: list[dict[str, str]]
    lookups: Lookups | None

    def current(self, doc: Document, names: Names) -> bool:
        return (
            self.version == doc.version
            and self.private == doc.private
            and self.lookups is not None
            and all(
                sorted(map(str, names.get(key, ()))) == values
                for key, values in self.lookups.items()
            )
        )

    def evidence(self) -> Iterator[Evidence]:
        for row in self.edges:
            yield Evidence(
                UUID(row["source"]),
                UUID(row["target"]),
                row["kind"],
                row["fragment"],
                row["origin"],
            )


def relations(
    db: Connection,
    session: TaskSession,
    snapshot: Snapshot,
    private: bool,
    *,
    allowed: set[UUID] | None = None,
    publish: bool = False,
    batch_size: int | None = None,
) -> Graph:
    if publish and not enabled():
        return {}
    scope = (*session[2:], str(session.vault))
    indexed = (
        {
            key: Indexed(*row)
            for key, *row in db.execute(
                """SELECT node,version,private,bindings,edges,lookups FROM graph_nodes
        WHERE bot_id=%s AND owner_id=%s AND vault=%s""",
                scope,
            )
        }
        if enabled()
        else {}
    )
    names = addresses(snapshot)
    documents = snapshot.documents
    active = {
        key: doc
        for key, doc in documents.items()
        if doc.kind != "summary"
        and (doc.private or not private)
        and (allowed is None or key in allowed)
    }
    graph: Graph = {}
    changed = []
    for doc in active.values():
        stored = indexed.get(doc.id)
        if stored and stored.current(doc, names):
            bindings, lookups = stored.bindings, stored.lookups
            candidates = stored.evidence()
        else:
            bindings, lookups = {}, {}
            candidates = evidence(
                doc, names, stored.bindings if stored else {}, bindings, lookups=lookups
            )
        edges = []
        complete = True
        for edge in dict.fromkeys(candidates):
            source, target = active.get(edge.source), active.get(edge.target)
            if (
                not source
                or not target
                or target.id == source.id
                or (edge.kind == "project" and target.kind not in {"project", "note"})
                or (
                    doc.id not in (source.id, target.id)
                    and not (source.private == doc.private == target.private)
                )
            ):
                # A missing explicit UUID or a privacy change may become
                # resolvable without a change to the carrier or to any name.
                complete = False
                continue
            edge = edge._replace(carrier=doc.id)
            for a, b in ((source.id, target.id), (target.id, source.id)):
                graph.setdefault(a, {}).setdefault(b, []).append(edge)
            if publish:
                edges.append(
                    {
                        "source": str(edge.source),
                        "target": str(edge.target),
                        "version": target.version,
                        "source_version": source.version,
                        "kind": edge.kind,
                        "origin": edge.origin,
                        "fragment": edge.fragment,
                        "status": "confirmed",
                    }
                )
        if not complete:
            lookups = None
        if publish and stored != Indexed(
            doc.version, doc.private, bindings, edges, lookups
        ):
            saved = doc.fields.get("saved_at") or doc.fields.get("created") or ""
            changed.append(
                (
                    *scope,
                    doc.id,
                    doc.version,
                    doc.private,
                    doc.kind,
                    doc.title,
                    str(saved),
                    Jsonb(bindings),
                    Jsonb(edges),
                    Jsonb(lookups) if lookups is not None else None,
                )
            )
            if batch_size is not None and len(changed) >= batch_size:
                break

    if publish:
        assert not private and allowed is None
        missing = list(indexed.keys() - active.keys())
        if missing:
            db.execute(
                """DELETE FROM graph_nodes WHERE bot_id=%s AND owner_id=%s AND vault=%s AND node=ANY(%s)""",
                (*scope, missing),
            )
        if changed:
            with db.cursor() as cursor:
                cursor.executemany(
                    """INSERT INTO graph_nodes(bot_id,owner_id,vault,node,version,private,kind,title,saved,bindings,edges,lookups)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT(bot_id,owner_id,vault,node) DO UPDATE SET version=excluded.version,private=excluded.private,kind=excluded.kind,
                    title=excluded.title,saved=excluded.saved,bindings=excluded.bindings,edges=excluded.edges,lookups=excluded.lookups""",
                    changed,
                )
    return graph


def initialize(db: Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS graph_actions(
        bot_id bigint, owner_id bigint, vault text, token uuid PRIMARY KEY,
        message_id bigint, mode boolean, private boolean, command text, trail jsonb,
        created timestamptz NOT NULL DEFAULT now())""")

    db.execute("""CREATE INDEX IF NOT EXISTS graph_by_message ON graph_actions(bot_id,owner_id,vault,message_id);
        CREATE TABLE IF NOT EXISTS graph_nodes(
        bot_id bigint, owner_id bigint, vault text, node uuid, version text NOT NULL,
        private boolean NOT NULL, kind text NOT NULL, title text NOT NULL, saved text NOT NULL,
        bindings jsonb NOT NULL, edges jsonb NOT NULL, PRIMARY KEY(bot_id,owner_id,vault,node))""")
    db.execute("ALTER TABLE graph_nodes ADD COLUMN IF NOT EXISTS lookups jsonb")
    db.execute("""CREATE TABLE IF NOT EXISTS graph_preferences(
        bot_id bigint, owner_id bigint, vault text, revision uuid NOT NULL, enabled boolean NOT NULL,
        PRIMARY KEY(bot_id,owner_id,vault))""")
    db.execute("""CREATE TABLE IF NOT EXISTS graph_baseline(
        bot_id bigint, owner_id bigint, vault text, node uuid, digest text NOT NULL,
        PRIMARY KEY(bot_id,owner_id,vault,node))""")
    db.execute("""CREATE TABLE IF NOT EXISTS graph_operations(
        bot_id bigint, owner_id bigint, vault text, operation uuid PRIMARY KEY,
        carrier uuid NOT NULL, source uuid NOT NULL, target uuid NOT NULL, kind text NOT NULL,
        private boolean NOT NULL, path text NOT NULL, versions jsonb NOT NULL,
        line text NOT NULL, prior uuid, before_hash text NOT NULL, after_hash text NOT NULL,
        status text NOT NULL DEFAULT 'planned', created timestamptz NOT NULL DEFAULT now());
        CREATE INDEX IF NOT EXISTS graph_by_status ON graph_operations(bot_id,owner_id,vault,status);
        CREATE TABLE IF NOT EXISTS graph_exclusions(
        bot_id bigint, owner_id bigint, vault text, source uuid, target uuid, kind text,
        reason text NOT NULL, PRIMARY KEY(bot_id,owner_id,vault,source,target,kind))""")
    db.execute("""CREATE TABLE IF NOT EXISTS graph_imported(
        bot_id bigint, owner_id bigint, vault text, carrier uuid, relation uuid,
        source uuid NOT NULL, target uuid NOT NULL, kind text NOT NULL, digest text NOT NULL,
        PRIMARY KEY(bot_id,owner_id,vault,carrier,relation))""")
    db.execute("""CREATE TABLE IF NOT EXISTS graph_cards(
        bot_id bigint, owner_id bigint, vault text, card uuid PRIMARY KEY,
        private boolean NOT NULL, field text NOT NULL, name text NOT NULL,
        path text NOT NULL, digest text NOT NULL, versions jsonb NOT NULL,
        status text NOT NULL DEFAULT 'planned', created timestamptz NOT NULL DEFAULT now())""")
    db.execute("""CREATE TABLE IF NOT EXISTS graph_card_bans(
        bot_id bigint, owner_id bigint, vault text, private boolean, field text, name text,
        PRIMARY KEY(bot_id,owner_id,vault,private,field,name))""")
    db.execute("""CREATE TABLE IF NOT EXISTS graph_feedback(
        bot_id bigint, owner_id bigint, vault text, private boolean, source uuid, target uuid,
        kind text, facts text, decision text NOT NULL, created timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY(bot_id,owner_id,vault,private,source,target,kind,facts))""")
    db.execute("""CREATE TABLE IF NOT EXISTS graph_comparison_rules(
        bot_id bigint, owner_id bigint, vault text, private boolean, condition text,
        state text NOT NULL, updated timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY(bot_id,owner_id,vault,private,condition))""")
    db.execute("""CREATE TABLE IF NOT EXISTS graph_merges(
        bot_id bigint, owner_id bigint, vault text, private boolean,
        operation uuid PRIMARY KEY, digest text NOT NULL, nodes uuid[] NOT NULL,
        reversal uuid, reverse_digest text,
        state text NOT NULL, expires timestamptz NOT NULL, step integer NOT NULL DEFAULT 0,
        created timestamptz NOT NULL DEFAULT now())""")
    db.execute(
        "ALTER TABLE graph_merges ADD COLUMN IF NOT EXISTS archive_versions jsonb"
    )
