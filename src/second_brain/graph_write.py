"""Owner and Vault scoped permissions for relation writes."""

from collections.abc import Iterator
from datetime import UTC, datetime
from hashlib import sha256
from typing import NamedTuple
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb

from second_brain import graph, graph_block, graph_entities, knowledge
from second_brain.privacy import privacy_mode
from second_brain.search_documents import Document, Snapshot, scan
from second_brain.task_versions import Connection, TaskSession
from second_brain.task_write import replace_document
from second_brain.vault import read_document


def scope(session: TaskSession) -> tuple[int, int, str]:
    return (*session[2:], str(session.vault))


class Mode(NamedTuple):
    revision: UUID | None = None
    enabled: bool = False


def mode(db: Connection, session: TaskSession) -> Mode:
    row = db.execute(
        "SELECT revision,enabled FROM graph_preferences WHERE bot_id=%s AND owner_id=%s AND vault=%s",
        scope(session),
    ).fetchone()
    return Mode(*row) if row else Mode()


def configure(db: Connection, session: TaskSession, enabled: bool) -> None:
    if enabled:
        snapshot = scan(db, session)
        if snapshot.incomplete:
            raise ValueError("Incomplete baseline")
        db.execute(
            """DELETE FROM graph_baseline WHERE bot_id=%s AND owner_id=%s AND vault=%s""",
            scope(session),
        )
        with db.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO graph_baseline VALUES (%s,%s,%s,%s,%s)",
                [
                    (*scope(session), d.id, knowledge.content(d))
                    for d in snapshot.documents.values()
                ],
            )
    db.execute(
        """INSERT INTO graph_preferences VALUES (%s,%s,%s,%s,%s)
        ON CONFLICT(bot_id,owner_id,vault) DO UPDATE SET revision=excluded.revision,enabled=excluded.enabled""",
        (*scope(session), uuid4(), enabled),
    )


def eligible(db: Connection, session: TaskSession, snapshot: Snapshot) -> set[UUID]:
    baseline: dict[UUID, str] = dict(
        db.execute(
            "SELECT node,digest FROM graph_baseline WHERE bot_id=%s AND owner_id=%s AND vault=%s",
            scope(session),
        )
    )
    return {
        d.id
        for d in snapshot.documents.values()
        if d.fields.get("source") != "import"
        and baseline.get(d.id) != knowledge.content(d)
    }


class Choice(NamedTuple):
    source: Document
    target: Document
    kind: str
    basis: str
    reason: str
    carrier: Document | None = None

    @property
    def host(self) -> Document:
        return self.carrier or self.source


def proposals(snapshot: Snapshot) -> Iterator[Choice]:
    for (identifier, field, _), card in graph_entities.identities(snapshot).items():
        doc = snapshot.documents[identifier]
        host = (
            doc if field == "sb_projects" and doc.kind in {"note", "project"} else card
        )
        yield Choice(doc, card, "mention", field, "Подтверждённое упоминание", host)


def pending(
    db: Connection, session: TaskSession, snapshot: Snapshot
) -> Iterator[Choice]:
    blocked = set(
        db.execute(
            """SELECT source,target,kind FROM graph_exclusions WHERE bot_id=%s AND owner_id=%s AND vault=%s""",
            scope(session),
        )
    )
    links = graph.relations(db, session, snapshot, False)
    for choice in proposals(snapshot):
        if (choice.source.id, choice.target.id, choice.kind) in blocked:
            continue
        edges = links.get(choice.source.id, {}).get(choice.target.id, [])
        if not any(
            e.kind == choice.kind and e.source == choice.source.id for e in edges
        ):
            yield choice


def exists(
    db: Connection, session: TaskSession, snapshot: Snapshot, choice: Choice
) -> bool:
    edges = (
        graph.relations(db, session, snapshot, False)
        .get(choice.source.id, {})
        .get(choice.target.id, [])
    )
    return any(
        e.kind == choice.kind
        and (choice.kind == "contradicts" or e.source == choice.source.id)
        for e in edges
    )


def block(db: Connection, session: TaskSession, choice: Choice, reason: str) -> None:
    db.execute(
        """INSERT INTO graph_exclusions VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
        (*scope(session), choice.source.id, choice.target.id, choice.kind, reason),
    )


class Change(NamedTuple):
    operation: UUID
    choice: Choice
    line: str


def history(
    db: Connection, session: TaskSession, snapshot: Snapshot
) -> Iterator[Change]:
    docs = snapshot.documents
    for op, carrier, source, target, kind, line, private in db.execute(
        """SELECT operation,carrier,source,target,kind,line,private FROM graph_operations
        WHERE bot_id=%s AND owner_id=%s AND vault=%s AND status='installed' ORDER BY created DESC""",
        scope(session),
    ):
        if all(
            key in docs and docs[key].private == private
            for key in (source, target, carrier)
        ):
            yield Change(
                op,
                Choice(
                    docs[source], docs[target], kind, "manual", "История", docs[carrier]
                ),
                line,
            )


def finish(db: Connection, operation: UUID, prior: UUID | None) -> None:
    if (
        prior
        and db.execute(
            "SELECT line FROM graph_operations WHERE operation=%s", (prior,)
        ).fetchone()
        != db.execute(
            "SELECT line FROM graph_operations WHERE operation=%s", (operation,)
        ).fetchone()
    ):
        db.execute(
            "UPDATE graph_operations SET status='replaced' WHERE operation=%s", (prior,)
        )
        prior = None
    if prior:
        db.execute(
            "UPDATE graph_operations SET status='undone' WHERE operation IN (%s,%s)",
            (operation, prior),
        )
        db.execute(
            """INSERT INTO graph_exclusions SELECT bot_id,owner_id,vault,source,target,kind,'undo' FROM graph_operations WHERE operation=%s ON CONFLICT DO NOTHING""",
            (prior,),
        )
    else:
        db.execute(
            "UPDATE graph_operations SET status='installed' WHERE operation=%s",
            (operation,),
        )


def observe(db: Connection, session: TaskSession, snapshot: Snapshot) -> None:
    for op, key, prior, before, after in db.execute(
        """SELECT operation,carrier,prior,before_hash,after_hash FROM graph_operations
        WHERE bot_id=%s AND owner_id=%s AND vault=%s AND status='planned'""",
        scope(session),
    ):
        if doc := snapshot.documents.get(key):
            digest = sha256(read_document(session.vault, doc.path)).hexdigest()
            if digest == after:
                finish(db, op, prior)
            else:
                status = "aborted" if digest == before else "uncertain"
                db.execute(
                    "UPDATE graph_operations SET status=%s WHERE operation=%s",
                    (status, op),
                )
                if status == "uncertain":
                    db.execute(
                        """INSERT INTO graph_exclusions SELECT bot_id,owner_id,vault,source,target,kind,'uncertain'
                      FROM graph_operations WHERE operation=%s ON CONFLICT DO NOTHING""",
                        (op,),
                    )
    known = set()
    for op, carrier, source, target, kind, line in db.execute(
        """SELECT operation,carrier,source,target,kind,line FROM graph_operations
        WHERE bot_id=%s AND owner_id=%s AND vault=%s AND status='installed'""",
        scope(session),
    ):
        known.add((carrier, line))
        if (doc := snapshot.documents.get(carrier)) and doc.relations.count(line) != 1:
            db.execute(
                "INSERT INTO graph_exclusions VALUES (%s,%s,%s,%s,%s,%s,'edited') ON CONFLICT DO NOTHING",
                (*scope(session), source, target, kind),
            )
            db.execute(
                "UPDATE graph_operations SET status='edited' WHERE operation=%s", (op,)
            )

    # File-only restores have no undo log. Keep a baseline for subsequent owner edits.
    imported = {
        (carrier, relation): digest
        for carrier, relation, digest in db.execute(
            """SELECT carrier,relation,digest FROM graph_imported
        WHERE bot_id=%s AND owner_id=%s AND vault=%s""",
            scope(session),
        )
    }
    for doc in snapshot.documents.values():
        for line in doc.relations:
            if (doc.id, line) in known or not (item := graph_block.parse(line)):
                continue
            key = (doc.id, item.identifier)
            digest = sha256(line.encode()).hexdigest()
            if key not in imported:
                source, target = item.endpoints(doc.id)
                db.execute(
                    "INSERT INTO graph_imported VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                    (*scope(session), *key, source, target, item.kind, digest),
                )
            elif imported[key] == digest:
                del imported[key]
    for carrier, relation in imported:
        if carrier in snapshot.documents:
            db.execute(
                """WITH missing AS (DELETE FROM graph_imported WHERE bot_id=%s AND owner_id=%s AND vault=%s
               AND carrier=%s AND relation=%s RETURNING *)
               INSERT INTO graph_exclusions SELECT bot_id,owner_id,vault,source,target,kind,'edited' FROM missing ON CONFLICT DO NOTHING""",
                (*scope(session), carrier, relation),
            )


def restored(db: Connection, session: TaskSession, snapshot: Snapshot) -> bool:
    observe(db, session, snapshot)
    cards = {d.id for d in snapshot.documents.values() if "sb_entity" in d.fields}
    if cards:
        cards.difference_update(
            key
            for (key,) in db.execute(
                "SELECT card FROM graph_cards WHERE bot_id=%s AND owner_id=%s AND vault=%s",
                scope(session),
            )
        )
    return bool(cards) or bool(
        db.execute(
            """SELECT 1 FROM graph_imported WHERE bot_id=%s AND owner_id=%s AND vault=%s LIMIT 1""",
            scope(session),
        ).fetchone()
    )


def apply(
    db: Connection,
    session: TaskSession,
    choice: Choice,
    *,
    manual: bool = False,
    undo: Change | None = None,
    repair: Change | None = None,
) -> str:
    config = mode(db, session)
    source, target = choice.source, choice.target
    host = choice.host
    if (
        host.kind not in ("note", "project")
        or host.private != source.private
        or source.private != target.private
        or source.id == target.id
    ):
        raise ValueError("Unsafe carrier")
    raw = read_document(session.vault, host.path)
    if sha256(bytes(host.path) + b"\0" + raw).hexdigest() != host.version:
        raise ValueError("Stale carrier")
    private = privacy_mode(db, *session[2:])[0]
    reverse = target.id == host.id
    other = source if reverse else target
    entry = graph_block.Entry(
        uuid4(),
        choice.kind,
        "in" if reverse else "out",
        other.id,
        choice.basis,
        datetime.now(UTC).date(),
        "owner" if manual else "auto",
        f"[[{other.path.with_suffix('')}]]",
    )
    if host.id not in (source.id, target.id):
        if not manual:
            raise ValueError("Explicit carrier required")
        entry = entry._replace(
            source=source.id, from_link=f"[[{source.path.with_suffix('')}]]"
        )
    previous = undo or repair
    prior = previous.operation if previous else None
    line = undo.line if undo else entry.render()
    if previous and host.relations.count(previous.line) != 1:
        raise ValueError("Edited relation")
    if repair:
        original = graph_block.parse(repair.line)
        if (
            not original
            or original.origin != "auto"
            or raw.count(repair.line.encode()) != 1
        ):
            raise ValueError("Invalid repair")
        line = original._replace(link=entry.link).render()
        if not graph_block.parse(line):
            raise ValueError("Invalid link")
        updated = raw.replace(repair.line.encode(), line.encode())
    else:
        updated = graph_block.remove(raw, line) if undo else graph_block.add(raw, entry)
    db.execute(
        """INSERT INTO graph_operations(bot_id,owner_id,vault,operation,carrier,source,target,kind,private,path,versions,line,prior,before_hash,after_hash)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            *scope(session),
            entry.identifier,
            host.id,
            source.id,
            target.id,
            choice.kind,
            host.private,
            str(host.path),
            Jsonb({str(d.id): d.version for d in (host, source, target)}),
            line,
            prior,
            sha256(raw).hexdigest(),
            sha256(updated).hexdigest(),
        ),
    )
    db.commit()

    def authorized() -> bool:
        for key in sorted({source.id, target.id, host.id}):
            db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (str(key),)
            )
        from second_brain.search_index import lock_key

        if db.execute(
            "SELECT pg_try_advisory_xact_lock_shared(hashtextextended(%s,1))",
            (lock_key(session),),
        ).fetchone() != (True,):
            return False
        current = scan(db, session)
        if (
            mode(db, session) != config
            or private != privacy_mode(db, *session[2:])[0]
            or knowledge.waiting_sources(db, session).intersection(
                (source.id, target.id, *source.sources, *target.sources)
            )
            or current.documents.get(host.id) != host
            or current.documents.get(source.id) != source
            or current.documents.get(target.id) != target
            or (not previous and exists(db, session, current, choice))
        ):
            return False
        names = graph.addresses(current)
        if (
            entry.source
            and not undo
            and graph.resolve(names, entry.from_link) != source.id
        ):
            return False
        if not undo and graph.resolve(names, entry.link) != other.id:
            return False
        if repair and (
            not original or graph.resolve(names, original.link, other.id) != other.id
        ):
            return False
        if previous:
            return previous in history(db, session, current)
        return manual or (
            config.enabled
            and choice in pending(db, session, current)
            and {source.id, host.id} <= eligible(db, session, current)
        )

    replace_document(session.vault, host.path, raw, updated, authorize=authorized)
    if read_document(session.vault, host.path) != updated:
        raise OSError("Unverified write")
    finish(db, entry.identifier, prior)
    db.commit()
    return sha256(bytes(host.path) + b"\0" + updated).hexdigest()


def process(session: TaskSession) -> None:
    with psycopg.connect(session.database) as db:
        knowledge.lock(db, session)
        snapshot = scan(db, session)
        observe(db, session, snapshot)
        from second_brain import graph_cards

        graph_cards.observe(db, session, snapshot)
        if not mode(db, session).enabled:
            return
        allowed = eligible(db, session, snapshot)
        try:
            if graph_cards.process(db, session, snapshot, allowed):
                snapshot = scan(db, session, snapshot)
                allowed = eligible(db, session, snapshot)
        except (ValueError, OSError):
            return
        for _ in range(5):
            for choice in pending(db, session, snapshot):
                if {choice.source.id, choice.host.id} <= allowed:
                    try:
                        apply(db, session, choice)
                    except (ValueError, OSError):
                        continue
                    snapshot = scan(db, session, snapshot)
                    break
            else:
                break
