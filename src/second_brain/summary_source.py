"""Resolve a saved edition and its citable author paragraphs."""

import re
from hashlib import sha256
from pathlib import Path
from typing import NamedTuple
from uuid import UUID

from second_brain.article_access import allowed
from second_brain.article_documents import check_name
from second_brain.notes import Note, read_note
from second_brain.source_revisions import original
from second_brain.source_versions import (
    blocks,
    check_files,
    folder_visible,
    number,
    original_body,
    summary_file,
)
from second_brain.task_versions import Connection, TaskSession
from second_brain.tasks import frontmatter


class Source(NamedTuple):
    note: Note
    version: int
    kind: str
    title: str
    scope: str
    blocks: dict[str, str]
    path: Path

    @property
    def digest(self) -> str:
        # Keep ordering and keys, excluding paths and the owner's suffix.
        return sha256(repr(self[1:-1]).encode()).hexdigest()


def source(
    db: Connection, session: TaskSession, identifier: UUID, *, report: bool = False
) -> Source:
    vault = session.vault
    note = read_note(
        db, session, identifier, article=True, match_private=False if report else None
    )
    if note.private or not allowed(db, vault, identifier, bookmark=True, report=report):
        raise ValueError("Access denied")
    saved, body = frontmatter(original(db, note).encode())
    fields, live = frontmatter(note.raw)
    version = number(saved)
    path = Path("05 Конспекты") / f"{identifier}-v{version}.md"
    marker = f"[[{path.with_suffix('')}]]"
    if (
        not version
        or saved["id"] != str(identifier)
        or saved["summary_link"] != marker
        or any(
            saved.get(key) != fields.get(key)
            for key in (
                "type",
                "source_kind",
                "summary_link",
                "source_digest",
                "source_files",
                "attachment_digests",
                "version",
            )
        )
        or body.count("!" + marker) != 1
        or live.count("!" + marker) != 1
        or original_body(saved, body) != original_body(fields, live)
        or not folder_visible(vault, path.parent)
    ):
        raise ValueError("Unverified source")
    check_name(vault, path)
    summary = summary_file(vault, identifier, version, False)
    published = db.execute(
        """SELECT coalesce(file_id,id) FROM source_summaries WHERE bot_id=%s AND owner_id=%s
        AND source_id=%s AND version=%s AND state='ready'""",
        (session.bot_id, session.owner_id, identifier, version),
    ).fetchone()
    if published and (
        not summary or frontmatter(summary)[0].get("id") != str(published[0])
    ):
        raise ValueError("Missing or displaced summary")
    check_files(vault, saved, body, identifier, False)
    kind = "telegram" if note.forwarded else str(saved.get("source_kind", "article"))
    scope = {
        "article": "Полный текст",
        "telegram": "Только текст и подписи · без анализа вложений",
        "github": "Только карточка · README недоступен"
        if saved.get("reason")
        else "Карточка и README",
        "youtube": "По описанию и метаданным · без просмотра ролика",
        "paper": "Аннотация",
    }[kind]
    title = str(
        saved.get("title") or "Публикация Telegram"
        if note.forwarded
        else saved.get("title") or "Материал"
    )
    content = original_body(saved, body)
    candidates = blocks(content)
    if note.forwarded:
        from second_brain.forwards import forward_body
        from second_brain.source_matches import forward_fingerprints

        if content != forward_body(db, identifier).rstrip() or any(
            saved.get(k) != v for k, v in forward_fingerprints(db, identifier).items()
        ):
            raise ValueError("Changed album")
        captions = "\n\n".join(
            row[0]
            for row in db.execute(
                "SELECT post->>'markdown' FROM forward_parts WHERE note_id=%s ORDER BY message_id",
                (identifier,),
            )
        )
        candidates = {
            k: v for k, v in blocks(captions).items() if candidates.get(k) == v
        }
        if "^missing-" in content:
            scope += " · часть вложений недоступна"
    elif kind in ("paper", "youtube") and saved.get("reason"):
        candidates = {}
    ignored = {
        "PDF",
        "Только описание и метаданные",
        "Аннотация",
        "Описание недоступно.",
        "README недоступен.",
        "Языки и технологии — нет сведений",
        "[Иллюстрация пропущена]",
    }
    paragraphs = {
        k: v for k, t in candidates.items() if (v := clean(t)) and v not in ignored
    }
    return Source(note, version, kind, title[:160], scope, paragraphs, path)


def clean(text: str) -> str:
    # Undo the article writer's numeric Markdown escapes before matching paths.
    text = re.sub(r"(?<!\\)\\([$%])", r"\1", text)
    text = re.sub(r"!?\[\[.*?\]\]|!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(
        r"(?i)(?:\w+://|file:|www\.|t\.me/)\S+|\S*\?\S*=\S*|(?:^|[\s(\"'\x60])(?:[a-z]:|~|\.\.?|)[\\/]\S+",
        " ",
        text,
    )
    return " ".join(text.split())


def chunks(paragraphs: dict[str, str]) -> list[dict[str, str]]:
    parts: list[dict[str, str]] = []
    current: dict[str, str] = {}
    size = 0
    for key, text in paragraphs.items():
        while text:
            if current and (
                size + len(text) > 4000 or len(current) == 12 or key in current
            ):
                parts.append(current)
                size = 0
                current = {}
            boundary = len(text)
            if boundary > 4000:
                boundary = text.rfind(". ", 0, 4000) + 1 or 4000
            current[key] = text[:boundary]
            size += boundary
            text = text[boundary:].lstrip()
    if current:
        parts.append(current)
    return parts
