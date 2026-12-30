"""Read captured notes by identity, including moved documents."""

import re
from hashlib import sha256
from pathlib import Path
from typing import NamedTuple
from uuid import UUID

import psycopg
from aiogram.types import (
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from ruamel.yaml.error import YAMLError

from second_brain import graph_block
from second_brain.article_access import allowed
from second_brain.article_content import escape, link
from second_brain.article_http import Unavailable, check_url
from second_brain.privacy import open_folder, open_sources, privacy_mode
from second_brain.task_versions import Connection, TaskSession
from second_brain.tasks import Task, frontmatter
from second_brain.vault import conflicts, read_document, walk_active


class Note(NamedTuple):
    identifier: UUID
    path: Path
    raw: bytes
    body: str
    private: bool
    forwarded: bool = False
    article: bool = False

    @property
    def version(self) -> str:
        return sha256(f"{self.path}\0{self.private}\0".encode() + self.raw).hexdigest()

    @property
    def text(self) -> str:
        return re.split(
            r"\n\n(?=!\[\[|## (?:Связи|Структура AI|Дополнения AI)(?:\n|$))",
            self.body,
            maxsplit=1,
        )[0]

    @property
    def editable(self) -> bool:
        # Only the plain text before separate attachments and the relations section
        # can be replaced. Do not remove inline links or Markdown structures.
        return (
            bool(self.text.strip())
            and len(self.text.encode("utf-16-le")) <= 8000
            and not re.search(
                r"\[|<[/a-zA-Z]|^\s*(?:#|---|~~~|`{3}|\|)", self.text, re.MULTILINE
            )
        )

    def updated(self, replacement: str) -> bytes:
        newline = "\r\n" if self.raw.split(b"\n", 1)[0].endswith(b"\r") else "\n"
        prefix, separator, body = self.raw.partition(
            (newline + "---" + newline).encode()
        )
        old = self.text.replace("\n", newline).encode()
        if not separator or not body.startswith(old):
            raise ValueError("Unsupported note format")
        return (
            prefix
            + separator
            + replacement.replace("\n", newline).encode()
            + body[len(old) :]
        )

    @property
    def lock(self) -> str:
        return "🔒 " if self.private else ""


def read_note(
    db: Connection,
    session: TaskSession,
    identifier: UUID,
    *,
    article: bool = False,
    match_private: bool | None = None,
) -> Note:
    capture = db.execute(
        """SELECT private,EXISTS(SELECT FROM article_jobs WHERE article_jobs.note_id=telegram_captures.note_id AND scope='forward')
        FROM telegram_captures WHERE bot_id=%s AND chat_id=%s
        AND ((batch IS NOT NULL AND plan->>'note'=%s AND (plan->>'saved')::int>0) OR (pending_text IS NULL AND (
          (article_plan IS NULL AND ((kind='note' AND note_id=%s) OR source_id=%s)
           AND NOT EXISTS (SELECT FROM article_jobs WHERE article_jobs.note_id=telegram_captures.note_id AND scope<>'forward'))
          OR article_plan->>'separate'=%s OR (%s AND note_id=%s
            AND EXISTS (SELECT FROM article_jobs WHERE article_jobs.note_id=telegram_captures.note_id))
        )))""",
        (
            session.bot_id,
            session.owner_id,
            str(identifier),
            identifier,
            identifier,
            str(identifier),
            article,
            identifier,
        ),
    ).fetchone()
    if not capture:
        raise ValueError("Unknown note")
    forwarded = bool(capture[1])
    found = None
    for folder, dirs, names in walk_active(session.vault):
        if folder == session.vault and ".trash" in dirs:
            dirs.remove(".trash")
        blocked_names = conflicts(names)
        for name in names:
            path = (folder / name).relative_to(session.vault)
            if path.suffix.lower() != ".md":
                continue
            raw = read_document(session.vault, path)
            if identifier.hex.encode() not in raw.lower().replace(b"-", b""):
                continue
            fields, body = frontmatter(raw)
            if fields.get("type", "note") == "note":
                body, _ = graph_block.split(body)
            if "id" not in fields or UUID(str(fields["id"])) != identifier:
                continue
            if (
                found
                or name.casefold() in blocked_names
                or fields.get("type", "note")
                not in (
                    ("forward",)
                    if forwarded
                    else ("article", "bookmark")
                    if article
                    else ("note",)
                )
                or fields.get("source") != "telegram"
                or not isinstance(fields.get("private", False), bool)
            ):
                raise ValueError("Uncertain note")
            private = (
                capture[0]
                or fields.get("private")
                or not open_folder(session.vault, path.parent)
            )
            if not private and ("source_id" in fields or "source_link" in fields):
                try:
                    private = not open_sources(
                        session.vault,
                        {identifier},
                        db,
                        (session.bot_id, session.owner_id),
                    )
                except (
                    KeyError,
                    ValueError,
                    TypeError,
                    YAMLError,
                    OSError,
                    RecursionError,
                    OverflowError,
                ):
                    private = True
            # Background matching uses the incoming material's privacy class.
            # Interactive reads must still check the current chat mode.
            if match_private is not None:
                if bool(private) != match_private or (
                    not private
                    and not allowed(
                        db, session.vault, identifier, bookmark=True, report=True
                    )
                ):
                    raise ValueError("Different privacy class")
            elif (
                (article or forwarded)
                and not privacy_mode(db, session.bot_id, session.owner_id)[0]
                and (
                    private or not allowed(db, session.vault, identifier, bookmark=True)
                )
            ):
                raise ValueError("Private material requires private mode")
            if article and not forwarded:
                body = f"{fields.get('url', '')}\n\n{body}"
            found = Note(
                identifier,
                path,
                raw,
                body,
                bool(private),
                forwarded,
                article and not forwarded,
            )
    if not found:
        raise ValueError("Missing note")
    return found


def read_subject(db: Connection, session: TaskSession, identifier: UUID) -> Note:
    article = (
        db.execute(
            "SELECT FROM article_jobs WHERE note_id=%s", (identifier,)
        ).fetchone()
        is not None
    )
    return read_note(db, session, identifier, article=article)


def source_address(value: object) -> str:
    if isinstance(value, str) and not re.search(r"[\s\x00-\x1f]", value):
        try:
            check_url(value)
            return value
        except (ValueError, Unavailable):
            pass
    return ""


def task_source_url(session: TaskSession, task: Task) -> str:
    """Resolve the live source with the same checks as opening it from the task."""
    try:
        identifier = UUID(str(task.properties["source_id"]))
        with psycopg.connect(session.database) as db:
            note = read_subject(db, session, identifier)
            if not (note.article or note.forwarded):
                return ""
            fields, _ = frontmatter(note.raw)
            url = fields.get("url")
            if original := task.properties.get("sb_original_source"):
                prior = fields.get("sb_merged", [])
                if not isinstance(prior, list):
                    return ""
                matches = [
                    item
                    for item in prior
                    if isinstance(item, dict) and item.get("id") == original
                ]
                if len(matches) != 1:
                    return ""
                return source_address(matches[0].get("url"))
            if note.forwarded and not url:
                # A hidden sender has no public post address. Only show a single
                # supplied link if it is still present in the accessible copy.
                urls = {
                    u
                    for (links,) in db.execute(
                        "SELECT post->>'links' FROM forward_parts WHERE note_id=%s",
                        (identifier,),
                    )
                    for u in (links or "").splitlines()
                    if u
                }
                if len(urls) != 1:
                    return ""
                url = urls.pop()
                if escape(url) not in note.body and f"]({link(url)})" not in note.body:
                    return ""
            return source_address(url)
    except (
        Unavailable,
        ValueError,
        TypeError,
        KeyError,
        OSError,
        YAMLError,
        OverflowError,
        RecursionError,
    ):
        return ""


def material_label(forwarded: bool) -> str:
    return "Открыть материал" if forwarded else "Ссылка и версии"


def button(label: str, action: str, identifier: UUID) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text=label, callback_data=f"n:{action}:{identifier.hex}"
    )


def note_buttons(
    identifier: UUID, markup: InlineKeyboardMarkup | None = None
) -> InlineKeyboardMarkup:
    rows = list(markup.inline_keyboard) if markup else []
    rows.append(
        [
            button("Открыть заметку", "open", identifier),
            button("🔔 Напомнить", "remind", identifier),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


class View(NamedTuple):
    text: str
    markup: InlineKeyboardMarkup | ForceReply | None = None
    editing: tuple[UUID, bool] | None = None
    reminder: UUID | None = None


def valid_reply(message: Message, session: TaskSession) -> bool:
    question = message.reply_to_message
    return bool(
        question
        and question.from_user
        and question.from_user.id == session.bot_id
        and question.chat.id == session.owner_id
        and question.chat.type == "private"
        and not question.forward_origin
        and not message.forward_origin
    )


def private_reply(db: Connection, session: TaskSession, message: Message) -> bool:
    owner = session.bot_id, session.owner_id
    enabled, once = privacy_mode(db, *owner)
    # A delayed message may have been sent before private mode was disabled.
    current = db.execute(
        "UPDATE capture_privacy SET once=false WHERE bot_id=%s AND owner_id=%s AND last_command<%s",
        (*owner, message.message_id),
    )
    return enabled or once or not current.rowcount
