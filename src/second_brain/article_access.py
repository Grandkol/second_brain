from pathlib import Path
from uuid import UUID, uuid5

from ruamel.yaml.error import YAMLError

from second_brain.article_images import IMAGES
from second_brain.privacy import open_folder, open_sources, shareable
from second_brain.task_versions import Connection
from second_brain.vault import WriteFailure

ARTICLES = Path("02 Материалы/Статьи")


def permissions(
    db: Connection, vault: Path, identifier: UUID, *, private: bool = False
) -> list[bool]:
    row = db.execute(
        """SELECT to_jsonb(telegram_captures)->'article_plan'
         FROM telegram_captures WHERE note_id=%s""",
        (identifier,),
    ).fetchone()
    plan = row[0] if row and row[0] else {}
    # Publishing private images creates a marker inside their own UUID directory.
    # It must not invalidate recovery of that same prepared private article.
    folders = [ARTICLES, IMAGES if private else IMAGES / identifier.hex, Path("Inbox")]
    if plan.get("task"):
        folders.append(Path("04 Задачи"))
    if plan.get("separate"):
        folders.append(Path("01 Заметки"))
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


def allowed(db: Connection, vault: Path, identifier: UUID) -> bool:
    row = db.execute(
        """SELECT bot_id,chat_id,reply_to FROM telegram_captures
                    WHERE note_id=%s AND NOT private""",
        (identifier,),
    ).fetchone()
    try:
        return bool(
            row
            and all(permissions(db, vault, identifier))
            and shareable(db, vault, *row)
        )
    except (OSError, WriteFailure):
        return False


def grant(db: Connection, vault: Path, identifier: UUID) -> UUID | None:
    """Bind the explicit download choice to a known source and current restrictions."""
    row = db.execute(
        """SELECT url,enabled,last_command,chat_id,telegram_captures.bot_id,reply_to
        FROM article_jobs JOIN telegram_captures USING(note_id)
        JOIN capture_privacy ON capture_privacy.bot_id=telegram_captures.bot_id AND owner_id=chat_id
        WHERE note_id=%s""",
        (identifier,),
    ).fetchone()
    if not row:
        return None
    _, _, _, owner, bot, reply = row
    sources: set[UUID] = set()
    while reply is not None:
        source = db.execute(
            """SELECT note_id,source_id,reply_to FROM telegram_captures
            WHERE bot_id=%s AND chat_id=%s AND message_id=%s AND pending_text IS NULL""",
            (bot, owner, reply),
        ).fetchone()
        if not source or source[0] in sources:
            return None
        sources.add(source[0])
        if source[1]:
            sources.add(source[1])
        reply = source[2]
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
                    permissions(db, vault, identifier, private=True),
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
