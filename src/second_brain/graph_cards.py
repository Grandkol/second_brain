"""Publish an entity note under the same owner lock as relation writes."""

import re
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from second_brain import graph_block, graph_write, knowledge
from second_brain import graph_entities as entities
from second_brain.privacy import open_folder, privacy_mode
from second_brain.search_documents import Document, Snapshot, scan
from second_brain.search_index import lock_key
from second_brain.task_versions import Connection, TaskSession
from second_brain.task_write import replace_document
from second_brain.vault import publication_directory, read_document, task_markdown


def create(
    db: Connection,
    session: TaskSession,
    entity: entities.Entity,
    docs: list[Document],
    *,
    manual: bool = False,
    title: str = "",
    alias: str = "",
) -> UUID:
    config = graph_write.mode(db, session)
    private = privacy_mode(db, *session[2:])[0]
    identifier = uuid4()
    name = title or entities.display(entity, docs[0])
    path = Path("Сущности") / entities.GROUPS[entity.field] / f"{identifier}.md"
    fields: dict[str, object] = {
        "id": str(identifier),
        "title": name,
        "sb_entity": entity.field,
        "aliases": [alias] if alias else [],
    }
    if entity.field == "sb_projects":
        fields["type"] = "project"
    if entity.private:
        fields["private"] = True
    raw = task_markdown(
        fields, "## Мои заметки\n\n" + graph_block.HEADER + graph_block.END + "\n"
    ).encode()
    versions = Jsonb({str(d.id): d.version for d in docs})
    db.execute(
        """INSERT INTO graph_cards(bot_id,owner_id,vault,card,private,field,name,path,digest,versions)
    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            *graph_write.scope(session),
            identifier,
            *entity,
            str(path),
            sha256(raw).hexdigest(),
            versions,
        ),
    )
    db.commit()

    def authorized() -> bool:
        if db.execute(
            "SELECT pg_try_advisory_xact_lock_shared(hashtextextended(%s,1))",
            (lock_key(session),),
        ).fetchone() != (True,):
            return False
        current = scan(db, session)
        waiting = knowledge.waiting_sources(db, session)
        return (
            not current.incomplete
            and (config.enabled or manual)
            and graph_write.mode(db, session) == config
            and privacy_mode(db, *session[2:])[0] == private
            and entity not in bans(db, session)
            and (entity.private or open_folder(session.vault, path.parent))
            and entity not in entities.candidates(current)
            and all(
                current.documents.get(d.id) == d
                and not waiting.intersection((d.id, *d.sources))
                for d in docs
            )
        )

    with publication_directory(session.vault, path.parent, create=True):
        replace_document(session.vault, path, None, raw, authorize=authorized)
    if read_document(session.vault, path) != raw:
        raise OSError("Unverified card")
    db.execute("UPDATE graph_cards SET status='installed' WHERE card=%s", (identifier,))
    db.commit()
    return identifier


def process(
    db: Connection, session: TaskSession, snapshot: Snapshot, allowed: set[UUID]
) -> bool:
    cards = entities.candidates(snapshot)
    blocked = bans(db, session)
    for entity, docs in entities.groups(snapshot).items():
        threshold = entities.THRESHOLDS.get(entity.field)
        if entity in cards or entity in blocked:
            continue
        voters = [d for d in docs if entities.substantive(d, entity.name)]
        if entity.field == "sb_works":
            threshold = 1
            voters = [
                d
                for d in voters
                if d.kind == "task"
                and knowledge.study_task(d.fields, d.body)
                and re.search(
                    r"\b(?:прочитать|почитать|пройти|изучить|read|study)\s+(?:книгу|курс|book|course)\s+[«“\"]?"
                    + re.escape(entity.name),
                    d.body,
                    re.IGNORECASE,
                )
            ]
        if (
            threshold
            and len(entities.independent(voters)) >= threshold
            and any(d.id in allowed for d in voters)
        ):
            create(db, session, entity, voters)
            return True
    return False


def bans(db: Connection, session: TaskSession) -> set[entities.Entity]:
    return {
        entities.Entity(*row)
        for row in db.execute(
            "SELECT private,field,name FROM graph_card_bans WHERE bot_id=%s AND owner_id=%s AND vault=%s",
            graph_write.scope(session),
        )
    }


def ban(
    db: Connection, session: TaskSession, entity: entities.Entity, blocked: bool
) -> None:
    db.execute(
        "INSERT INTO graph_card_bans VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING"
        if blocked
        else "DELETE FROM graph_card_bans WHERE bot_id=%s AND owner_id=%s AND vault=%s AND private=%s AND field=%s AND name=%s",
        (*graph_write.scope(session), *entity),
    )


def observe(db: Connection, session: TaskSession, snapshot: Snapshot) -> None:
    if snapshot.incomplete:
        return
    for card, private, field, name, path, digest, status in db.execute(
        """SELECT card,private,field,name,path,digest,status FROM graph_cards
        WHERE bot_id=%s AND owner_id=%s AND vault=%s AND status IN ('planned','installed','removing')""",
        graph_write.scope(session),
    ):
        doc = snapshot.documents.get(card)
        if doc and status == "installed":
            continue
        if doc:
            status = (
                "installed"
                if status == "removing"
                or sha256(read_document(session.vault, doc.path)).hexdigest() == digest
                else "edited"
            )
        elif status == "planned":
            status = "aborted"
        else:
            status = "removed"
            ban(db, session, entities.Entity(private, field, name), True)
        db.execute("UPDATE graph_cards SET status=%s WHERE card=%s", (status, card))


def undo(
    db: Connection, session: TaskSession, entity: entities.Entity, doc: Document
) -> bool:
    from second_brain.undo import remove_note, verify_links

    row = db.execute(
        """SELECT digest FROM graph_cards WHERE bot_id=%s AND owner_id=%s AND vault=%s
        AND private=%s AND field=%s AND name=%s AND card=%s AND path=%s AND status='installed'""",
        (*graph_write.scope(session), *entity, doc.id, str(doc.path)),
    ).fetchone()
    if not row:
        return False
    raw = read_document(session.vault, doc.path)
    baseline = raw
    for (line,) in db.execute(
        """SELECT line FROM graph_operations WHERE carrier=%s AND target=%s AND status='installed'""",
        (doc.id, doc.id),
    ):
        entry = graph_block.parse(line)
        if (
            entry
            and entry.origin == "auto"
            and entry.kind == "mention"
            and line in doc.relations
        ):
            baseline = baseline.replace((line + "\n").encode(), b"", 1)
    if sha256(baseline).hexdigest() != row[0]:
        return False
    db.execute("UPDATE graph_cards SET status='removing' WHERE card=%s", (doc.id,))
    db.commit()
    if db.execute(
        "SELECT pg_try_advisory_xact_lock_shared(hashtextextended(%s,1))",
        (lock_key(session),),
    ).fetchone() != (True,):
        return False
    current = scan(db, session)
    if (
        current.incomplete
        or current.documents.get(doc.id) != doc
        or privacy_mode(db, *session[2:])[0] != entity.private
    ):
        return False
    verify_links(session.vault, doc.id, {doc.path}, doc.path)
    remove_note(session.vault, doc.path, raw, f".{doc.id}.undo")
    ban(db, session, entity, True)
    db.execute("UPDATE graph_cards SET status='removed' WHERE card=%s", (doc.id,))
    db.execute(
        "UPDATE graph_operations SET status='undone' WHERE carrier=%s AND status='installed'",
        (doc.id,),
    )
    return True
