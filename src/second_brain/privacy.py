import os
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import psycopg
from ruamel.yaml.error import YAMLError

from second_brain.ai import revoke_ai
from second_brain.task_versions import head
from second_brain.tasks import frontmatter
from second_brain.vault import (
    WriteFailure,
    conflicts,
    document_directory,
    read_document,
    walk_active,
)


def initialize_privacy(db: psycopg.Connection[tuple[object, ...]]) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS capture_privacy (
            bot_id bigint NOT NULL, owner_id bigint NOT NULL,
            last_command bigint NOT NULL DEFAULT 0,
            enabled boolean NOT NULL DEFAULT false,
            once boolean NOT NULL DEFAULT false,
            PRIMARY KEY(bot_id,owner_id)
        )
    """)


def privacy_mode(
    db: psycopg.Connection[tuple[object, ...]], bot_id: int, owner_id: int
) -> tuple[bool, bool]:
    db.execute(
        """INSERT INTO capture_privacy(bot_id,owner_id) VALUES (%s,%s)
           ON CONFLICT DO NOTHING""",
        (bot_id, owner_id),
    )
    row = db.execute(
        """SELECT enabled,once FROM capture_privacy
           WHERE bot_id=%s AND owner_id=%s FOR UPDATE""",
        (bot_id, owner_id),
    ).fetchone()
    if not row:
        raise psycopg.DatabaseError("Missing privacy settings")
    return bool(row[0]), bool(row[1])


def privacy_command(
    database: str, bot_id: int, owner_id: int, message_id: int, command: str
) -> str:
    with psycopg.connect(database) as db:
        if command == "/private_on":
            # Use the same order as AI workers checking source access.
            db.execute(
                "SELECT 1 FROM ai_accounts WHERE bot_id=%s AND owner_id=%s ORDER BY test FOR UPDATE",
                (bot_id, owner_id),
            )
        enabled, once = privacy_mode(db, bot_id, owner_id)
        changed = db.execute(
            """UPDATE capture_privacy SET last_command=%s,enabled=%s,once=%s
               WHERE bot_id=%s AND owner_id=%s AND last_command < %s""",
            (
                message_id,
                enabled if command == "/save_private" else command == "/private_on",
                once or command == "/save_private",
                bot_id,
                owner_id,
                message_id,
            ),
        ).rowcount
        if changed and command == "/private_on":
            revoke_ai(db, bot_id, owner_id)
        enabled, once = privacy_mode(db, bot_id, owner_id)
    status = (
        "🔒 Приватный режим включён. Для выхода отправьте /private_off."
        if enabled
        else "Приватный режим выключен."
    )
    return status + (" 🔒 Следующий материал будет приватным." if once else "")


def open_folder(vault: Path, folder: Path) -> bool:
    for parent in (folder, *folder.parents):
        with document_directory(vault, parent / "marker.md") as directory:
            try:
                os.stat(".private", dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                continue
            return False
    return True


def saved_copies(
    db: psycopg.Connection[tuple[object, ...]], owner: tuple[int, int]
) -> set[UUID]:
    return {
        item
        for (item,) in db.execute(
            """SELECT item FROM capture_creations JOIN telegram_captures ON operation=note_id
        WHERE bot_id=%s AND chat_id=%s AND chat_derived""",
            owner,
        )
        if isinstance(item, UUID)
    }


def chat_copy(fields: dict[str, object]) -> bool:
    # Derived text remains local, even when its conversation has disappeared.
    return fields.get("source") == "chat" or "chat_turn_ids" in fields


def open_sources(
    vault: Path,
    sources: set[UUID],
    db: psycopg.Connection[tuple[object, ...]],
    owner: tuple[int, int],
    *,
    versions: list[tuple[str, bool]] | None = None,
) -> bool:
    documents: dict[UUID, tuple[Path, dict[str, object], str]] = {}
    conflicted: set[UUID] = set()
    for root, dirs, files in walk_active(vault):
        blocked_names = conflicts(files)
        if any((root / name).is_symlink() for name in dirs + files):
            return False
        for name in files:
            path = (root / name).relative_to(vault)
            if path.suffix.lower() != ".md":
                continue
            raw = read_document(vault, path)
            if not raw.removeprefix(b"\xef\xbb\xbf").startswith((b"---\n", b"---\r\n")):
                continue
            fields, _ = frontmatter(raw)
            if not isinstance(fields, dict) or "id" not in fields:
                continue
            identifier = UUID(str(fields["id"]))
            if name.casefold() in blocked_names:
                conflicted.add(identifier)
            if identifier in documents:
                return False
            documents[identifier] = path, fields, sha256(raw).hexdigest()

    pending = {
        key
        for (key,) in db.execute(
            """SELECT unnest(nodes) FROM graph_merges
        WHERE bot_id=%s AND owner_id=%s AND vault=%s AND state IN ('installing','restoring')""",
            (*owner, str(vault)),
        )
    }
    derived = saved_copies(db, owner)
    for source in sources:
        seen: set[UUID] = set()
        while source not in seen:
            seen.add(source)
            path, fields, version = documents[source]
            current = head(db, (*owner, source))
            if (
                source in conflicted
                or source in pending
                or source in derived
                or chat_copy(fields)
                or fields.get("type") == "digest"
                or (current and (current.conflict or current.version != version))
            ):
                return False
            if not isinstance(fields.get("private", False), bool):
                return False
            visible = open_folder(vault, path.parent)
            if versions is not None:
                # An explicit site request may refer to a known private source.
                versions.append((version, visible))
            elif fields.get("private", False) is not False or not visible:
                return False
            if "source_id" not in fields:
                if "source_link" in fields:
                    return False
                break
            source = UUID(str(fields["source_id"]))
        else:
            return False
    return True


def capture_ids(
    note_id: UUID,
    source_id: UUID | None,
    plan: dict[str, object] | None,
    article: dict[str, object] | None,
) -> set[UUID]:
    """All publication targets, including unfinished multi-file captures."""
    ids = {note_id}
    if source_id:
        ids.add(source_id)
    if plan and isinstance(batch := plan.get("ids"), list):
        ids.update(UUID(str(value)) for value in batch)
    if article:
        if article.get("separate"):
            ids.add(UUID(str(article["separate"])))
        if article.get("task"):
            ids.add(UUID(str(article["task_id"])))
    return ids


def reply_sources(
    db: psycopg.Connection[tuple[object, ...]],
    bot_id: int,
    owner_id: int,
    reply_to: int | None,
    *,
    include_private: bool = False,
    direct_only: bool = False,
) -> set[UUID] | None:
    sources: set[UUID] = set()
    # Several parts of an album can refer to the same parent. Only a
    # reference back to an ancestor on the current path is a cycle.
    visiting: set[int] = set()
    checked: set[int] = set()
    pending = [(reply_to, False)] if reply_to is not None else []
    while pending:
        message, finished = pending.pop()
        if finished:
            visiting.remove(message)
            checked.add(message)
            continue
        if message in checked:
            continue
        if message in visiting:
            return None
        visiting.add(message)
        pending.append((message, True))
        row = db.execute(
            """SELECT note_id,source_id,reply_to,article_plan,batch IS NOT NULL,plan,media_group_id
            FROM telegram_captures WHERE bot_id=%s AND chat_id=%s AND message_id=%s
              AND pending_text IS NULL AND (NOT private OR %s)""",
            (bot_id, owner_id, message, include_private),
        ).fetchone()
        if not row or not isinstance(row[0], UUID):
            return None
        if row[6] and not direct_only:
            pending.extend(
                (int(str(parent)), False)
                for (parent,) in db.execute(
                    "SELECT DISTINCT reply_to FROM forward_parts WHERE note_id=%s AND reply_to IS NOT NULL",
                    (row[0],),
                )
            )
        if row[4]:
            # The batch UUID has no corresponding Markdown file.
            batch = row[5]
            if not isinstance(batch, dict):
                return None
            ids = batch.get("ids")
            if not isinstance(ids, list) or not ids or batch.get("saved") != len(ids):
                return None
            try:
                sources.update(UUID(str(value)) for value in ids)
            except ValueError:
                return None
        else:
            sources.add(row[0])
        if isinstance(row[1], UUID):
            sources.add(row[1])
        plan = row[3]
        if isinstance(plan, dict):
            try:
                if plan.get("separate"):
                    sources.add(UUID(str(plan["separate"])))
                if plan.get("task"):
                    sources.add(UUID(str(plan["task_id"])))
            except (KeyError, ValueError):
                return None
        # Search resolves each parent once from Markdown, including album
        # parts. A batch has no Markdown record to continue from.
        if row[2] is not None and (not direct_only or row[4]):
            pending.append((int(str(row[2])), False))
    return sources


def shareable(
    db: psycopg.Connection[tuple[object, ...]],
    vault: Path,
    bot_id: int,
    owner_id: int,
    reply_to: int | None,
) -> bool:
    row = db.execute(
        "SELECT enabled FROM capture_privacy WHERE bot_id=%s AND owner_id=%s",
        (bot_id, owner_id),
    ).fetchone()
    if not row or row[0] is not False:
        return False

    return open_context(db, vault, bot_id, owner_id, reply_to)


def open_context(
    db: psycopg.Connection[tuple[object, ...]],
    vault: Path,
    bot_id: int,
    owner_id: int,
    reply_to: int | None,
) -> bool:
    sources = reply_sources(db, bot_id, owner_id, reply_to)
    if sources is None:
        return False
    try:
        try:
            inbox_open = open_folder(vault, Path("Inbox"))
        except FileNotFoundError:
            try:
                inbox_open = open_folder(vault, Path("."))
            except OSError as error:
                # A missing Vault delays publication until its policy can be read.
                raise WriteFailure(error) from error
        return inbox_open and (
            not sources or open_sources(vault, sources, db, (bot_id, owner_id))
        )
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        YAMLError,
        RecursionError,
        OverflowError,
    ):
        return False
