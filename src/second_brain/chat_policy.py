"""Recompute exclusions from stable source identities, independent of the index."""

import json
import os
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

from second_brain.ai import AI
from second_brain.ai_provider import Object
from second_brain.privacy import chat_copy
from second_brain.search_documents import Document
from second_brain.task_versions import Connection
from second_brain.vault import private_directory, read_audio


def initialize(db: Connection) -> None:
    db.execute("""
        ALTER TABLE chat_turns ADD COLUMN IF NOT EXISTS excluded boolean NOT NULL DEFAULT false;
        CREATE TABLE IF NOT EXISTS chat_journal(
            bot_id bigint,owner_id bigint,id uuid NOT NULL,revision bigint DEFAULT 0,trusted boolean DEFAULT true,
            erased uuid[] DEFAULT '{}',PRIMARY KEY(bot_id,owner_id));
        CREATE TABLE IF NOT EXISTS chat_limits(
            bot_id bigint,owner_id bigint,source uuid,PRIMARY KEY(bot_id,owner_id,source));
    """)


def roots(db: Connection, ai: AI) -> set[UUID]:
    return {
        k
        for (k,) in db.execute(
            "SELECT source FROM chat_limits WHERE bot_id=%s AND owner_id=%s",
            ai.owner[:2],
        )
    }


def parents(content: Object) -> set[UUID]:
    keys = [
        *content.get("origins", []),
        *content.get("preferences", []),
        *content.get("trait", {}).get("basis", []),
    ]
    if content.get("parent"):
        keys.append(content["parent"])
    for ref in content.get("refs", []):
        keys.extend(ref["versions"])
    return {UUID(k) for k in keys}


def dependents(db: Connection, ai: AI, sources: set[UUID]) -> set[UUID]:
    linked = {
        key: parents(content) | {dialog}
        for key, dialog, content in db.execute(
            "SELECT id,conversation,content FROM chat_turns WHERE bot_id=%s AND owner_id=%s",
            ai.owner[:2],
        )
    }
    blocked = sources.copy()
    while more := {k for k, p in linked.items() if k not in blocked and p & blocked}:
        blocked.update(more)
    return blocked & linked.keys()


def update(
    db: Connection,
    ai: AI,
    keys: list[UUID],
    *,
    restore: bool = False,
    replaying: bool = False,
) -> None:
    if restore:
        db.execute(
            "DELETE FROM chat_limits WHERE bot_id=%s AND owner_id=%s AND source=ANY(%s::uuid[])",
            (*ai.owner[:2], keys),
        )
    else:
        db.execute(
            "INSERT INTO chat_limits SELECT %s,%s,unnest(%s::uuid[]) ON CONFLICT DO NOTHING",
            (*ai.owner[:2], keys),
        )
    if not replaying:
        save(db, ai)
    forbidden = roots(db, ai)
    blocked = list(dependents(db, ai, forbidden))
    db.execute(
        """UPDATE chat_dialogues SET revision=revision+1,active=active AND NOT id=ANY(%s::uuid[])
        WHERE bot_id=%s AND owner_id=%s""",
        (list(forbidden), *ai.owner[:2]),
    )
    db.execute(
        "UPDATE chat_turns SET excluded=id=ANY(%s::uuid[]) WHERE bot_id=%s AND owner_id=%s",
        (blocked, *ai.owner[:2]),
    )
    db.execute(
        "UPDATE chat_turns SET status='cancelled' WHERE id=ANY(%s::uuid[]) AND status IN ('pending','approval')",
        (blocked,),
    )
    db.execute("DELETE FROM chat_buttons WHERE turn_id=ANY(%s::uuid[])", (blocked,))
    db.execute("DELETE FROM chat_focus WHERE anchor=ANY(%s::uuid[])", (blocked,))
    db.execute("DELETE FROM chat_vectors WHERE turn_id=ANY(%s::uuid[])", (blocked,))


def excluded(db: Connection, key: UUID) -> bool:
    return bool(
        db.execute(
            "SELECT 1 FROM chat_turns WHERE id=%s AND excluded", (key,)
        ).fetchone()
    )


def restricted_origin(doc: Document, excluded: set[UUID]) -> bool:
    # Each merge flattens the original headers. Their UUIDs remain policy
    # roots, not live files from which we could verify current citations.
    originals = doc.fields.get("sb_merged", [])
    if not isinstance(originals, list):
        return True
    for original in originals:
        if (
            not isinstance(original, dict)
            or "sb_merged" in original
            or chat_copy(original)
        ):
            return True
        try:
            if UUID(str(original.get("id"))) in excluded:
                return True
        except ValueError:
            return True
    return False


def documents(
    db: Connection, ai: AI, docs: dict[UUID, Document], *, completions: bool = False
) -> dict[UUID, Document]:
    from second_brain.chat_sources import provenance

    excluded = roots(db, ai)
    blocked = excluded.copy()
    blocked.update(
        k
        for k, d in docs.items()
        if restricted_origin(d, excluded)
        or (chat_copy(d.fields) and not (completions and d.kind == "task"))
    )
    if not blocked:
        return docs
    return {
        k: d
        for k, d in docs.items()
        if not any(UUID(p) in blocked for p in provenance(docs, d))
    }


PAUSED = "Память приостановлена до сверки независимого журнала ограничений. Локальный поиск доступен через /search."


def ready(db: Connection, ai: AI) -> bool:
    return bool(
        db.execute(
            "SELECT 1 FROM chat_journal WHERE bot_id=%s AND owner_id=%s AND trusted",
            ai.owner[:2],
        ).fetchone()
    )


def directory(ai: AI, *, prefix: str = "") -> Path:
    vault = ai.session.vault
    folder = Path(
        os.environ.get(
            prefix + "CHAT_RESTRICTIONS_DIR", vault.parent / ".second-brain-chat"
        )
    )
    if folder.is_relative_to(vault) or vault.is_relative_to(folder):
        raise OSError("Policy store overlaps Vault")
    return folder


def journal_name(ai: AI, *, prefix: str = "") -> str:
    if prefix + "CHAT_RESTRICTIONS_DIR" in os.environ:
        return "journal.json"
    # Several separate Vaults can share the same parent directory.
    return sha256(ai.session.vault.name.encode()).hexdigest() + ".json"


def save(db: Connection, ai: AI) -> None:
    row = db.execute(
        """UPDATE chat_journal SET revision=revision+1
        WHERE bot_id=%s AND owner_id=%s AND trusted RETURNING id,revision,erased""",
        ai.owner[:2],
    ).fetchone()
    if not row:
        raise OSError("Chat journal unavailable")
    identifier, revision, deleted = row
    item = {
        "id": str(identifier),
        "revision": revision,
        "blocked": sorted(map(str, roots(db, ai))),
        "erased": sorted(map(str, deleted)),
    }
    with private_directory(directory(ai)) as folder:
        name = journal_name(ai)
        temp = name
        if revision > 1:
            previous = json.loads(read_audio(folder, name))
            if (
                previous.get("id") != str(identifier)
                or previous.get("revision") != revision - 1
            ):
                raise OSError("Stale policy store")
            temp = uuid4().hex
        with os.fdopen(
            os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder),
            "w",
        ) as stream:
            json.dump(item, stream)
            stream.flush()
            os.fsync(stream.fileno())
        if revision > 1:
            os.replace(temp, name, src_dir_fd=folder, dst_dir_fd=folder)
        os.fsync(folder)


def recover(db: Connection, ai: AI) -> None:
    row = db.execute(
        "SELECT id,revision FROM chat_journal WHERE bot_id=%s AND owner_id=%s FOR UPDATE",
        ai.owner[:2],
    ).fetchone()
    if (
        not row
        and not db.execute(
            "SELECT 1 FROM chat_turns WHERE bot_id=%s AND owner_id=%s LIMIT 1",
            ai.owner[:2],
        ).fetchone()
    ):
        try:
            db.execute(
                "INSERT INTO chat_journal(bot_id,owner_id,id) VALUES(%s,%s,%s)",
                (*ai.owner[:2], uuid4()),
            )
            save(db, ai)
            return
        except OSError:
            pass
    db.execute(
        "UPDATE chat_journal SET trusted=false WHERE bot_id=%s AND owner_id=%s",
        ai.owner[:2],
    )
    if not row:
        return
    identifier, revision = row
    try:
        with private_directory(directory(ai)) as folder:
            item = json.loads(read_audio(folder, journal_name(ai)))
        if (
            item["id"] != str(identifier)
            or not isinstance(item["revision"], int)
            or item["revision"] < revision
        ):
            return
        blocked = [UUID(k) for k in item["blocked"]]
        deleted = [UUID(k) for k in item["erased"]]
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return
    if item["revision"] != revision:
        db.execute(
            "DELETE FROM chat_grants WHERE bot_id=%s AND owner_id=%s", ai.owner[:2]
        )
        db.execute(
            "DELETE FROM chat_limits WHERE bot_id=%s AND owner_id=%s", ai.owner[:2]
        )
        erase(db, ai, deleted)
        update(db, ai, blocked, replaying=True)
    db.execute(
        "UPDATE chat_journal SET revision=%s,erased=%s::uuid[],trusted=true WHERE bot_id=%s AND owner_id=%s",
        (item["revision"], deleted, *ai.owner[:2]),
    )


def erase(db: Connection, ai: AI, dialogs: list[UUID]) -> None:
    ids = list(dependents(db, ai, set(dialogs)))
    db.execute(
        """UPDATE ai_jobs SET result=NULL,fingerprint='',subject=NULL,answer_hold=0
        WHERE bot_id=%s AND owner_id=%s AND (job=ANY(%s::uuid[]) OR (kind='web' AND subject=ANY(%s::uuid[])))""",
        (*ai.owner[:2], ids, ids),
    )
    # Retire pending speech without letting it drift into a different conversation.
    db.execute(
        """UPDATE telegram_captures SET chat_dialogue=CASE WHEN pending_text='' THEN %s::uuid END
        WHERE bot_id=%s AND chat_id=%s AND chat_dialogue=ANY(%s::uuid[])""",
        (UUID(int=0), *ai.owner[:2], dialogs),
    )
    db.execute(
        """UPDATE chat_dialogues SET title=NULL,revision=revision+1 WHERE id IN
        (SELECT conversation FROM chat_turns WHERE id=ANY(%s::uuid[]))""",
        (ids,),
    )
    db.execute(
        "UPDATE telegram_captures SET chat_plan=NULL WHERE chat_plan->'turns' ?| %s::text[]",
        ([str(k) for k in ids],),
    )
    db.execute("DELETE FROM chat_turns WHERE id=ANY(%s::uuid[])", (ids,))
    db.execute(
        "DELETE FROM chat_dialogues WHERE bot_id=%s AND owner_id=%s AND id=ANY(%s::uuid[])",
        (*ai.owner[:2], dialogs),
    )
