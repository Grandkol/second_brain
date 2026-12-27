from pathlib import Path
from uuid import UUID, uuid5

from ruamel.yaml.error import YAMLError

from second_brain.article_paths import (
    IMAGES,
    NOTES,
    TASKS,
    TELEGRAM,
    TELEGRAM_FILES,
    source_folder,
)
from second_brain.privacy import (
    open_context,
    open_folder,
    open_sources,
    reply_sources,
    shareable,
)
from second_brain.task_versions import Connection
from second_brain.vault import WriteFailure


def permissions(
    db: Connection, vault: Path, identifier: UUID, *, own_marker: bool = False
) -> list[bool]:
    row = db.execute(
        """SELECT article_plan,scope FROM telegram_captures LEFT JOIN article_jobs USING(note_id) WHERE note_id=%s""",
        (identifier,),
    ).fetchone()
    plan = row[0] if row and row[0] else {}
    # Publishing private images creates a marker inside their own UUID directory.
    # It must not invalidate recovery of that same prepared private article.
    files = TELEGRAM_FILES if row and row[1] == "forward" else IMAGES
    kinds = plan.get("kinds") or [
        item["kind"] for item in plan.get("rows", []) if item["included"]
    ]
    destinations = sorted({source_folder(kind) for kind in kinds}) or [
        source_folder(plan.get("source_kind", "article"))
    ]
    folders = [
        *([TELEGRAM] if row and row[1] == "forward" else destinations),
        files,
        files if own_marker else files / identifier.hex,
        Path("Inbox"),
    ]
    if plan.get("task"):
        folders.append(TASKS)
    if plan.get("separate"):
        folders.append(NOTES)
    result = []
    for folder in folders:
        for parent in (folder, *folder.parents):
            try:
                result.append(open_folder(vault, parent))
                break
            except FileNotFoundError:
                continue
        else:
            raise OSError("Vault not found")
    return result


def allowed(
    db: Connection,
    vault: Path,
    identifier: UUID,
    *,
    bookmark: bool = False,
    report: bool = False,
) -> bool:
    # Period summaries count each privacy class separately, irrespective of
    # the current input mode. Only that mode may open the corresponding list.
    check = open_context if report else shareable
    row = db.execute(
        """SELECT bot_id,chat_id,reply_to,media_group_id FROM telegram_captures
                    WHERE note_id=%s AND NOT private""",
        (identifier,),
    ).fetchone()
    try:
        return bool(
            row
            and all(permissions(db, vault, identifier))
            and check(db, vault, *row[:3])
            and (
                not row[3]
                or all(
                    check(db, vault, row[0], row[1], reply)
                    for (reply,) in db.execute(
                        "SELECT DISTINCT reply_to FROM forward_parts WHERE note_id=%s AND reply_to IS NOT NULL",
                        (identifier,),
                    )
                )
            )
            and (
                not bookmark or open_sources(vault, {identifier}, db, (row[0], row[1]))
            )
        )
    except (
        OSError,
        WriteFailure,
        ValueError,
        TypeError,
        KeyError,
        YAMLError,
        RecursionError,
        OverflowError,
    ):
        return False


def grant(
    db: Connection,
    vault: Path,
    identifier: UUID,
    *,
    own_marker: bool = False,
    bookmark: bool = False,
) -> UUID | None:
    """Bind the explicit download choice to a known source and current restrictions."""
    row = db.execute(
        """SELECT url,enabled,last_command,chat_id,telegram_captures.bot_id,reply_to
        FROM telegram_captures LEFT JOIN article_jobs USING(note_id)
        JOIN capture_privacy ON capture_privacy.bot_id=telegram_captures.bot_id AND owner_id=chat_id
        WHERE note_id=%s""",
        (identifier,),
    ).fetchone()
    if not row:
        return None
    _, _, _, owner, bot, reply = row
    sources = reply_sources(db, bot, owner, reply, include_private=True)
    if sources is None:
        return None
    if bookmark:
        sources.add(identifier)
    try:
        versions: list[tuple[str, bool]] = []
        if sources and not open_sources(
            vault, sources, db, (bot, owner), versions=versions
        ):
            return None
        return uuid5(
            identifier,
            repr(
                (
                    row,
                    permissions(db, vault, identifier, own_marker=own_marker),
                    sorted(versions),
                )
            ),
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
        return None


def collection_access(db: Connection, vault: Path, parent: UUID) -> bool:
    row = db.execute(
        "SELECT private,article_plan->>'access' FROM telegram_captures WHERE note_id=%s",
        (parent,),
    ).fetchone()
    if not row:
        return False
    return (row[0] or allowed(db, vault, parent)) and row[1] == str(
        grant(db, vault, parent) or ""
    )
