"""Read-only projection of the current Vault."""

import re
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

from ruamel.yaml.error import YAMLError

from second_brain.article_http import Unavailable, check_url
from second_brain.privacy import open_folder, reply_sources
from second_brain.task_versions import Connection, TaskSession
from second_brain.tasks import frontmatter
from second_brain.vault import read_document, walk_active


@dataclass(frozen=True)
class Document:
    id: UUID
    version: str
    path: Path
    fields: dict[str, object]
    body: str
    private: bool = False
    sources: tuple[UUID, ...] = ()

    @property
    def kind(self) -> str:
        return str(self.fields.get("type", "note"))

    def saved(self, zone: str) -> date | None:
        value = self.fields.get("created") or self.fields.get("saved_at")
        if value is None:
            return None
        try:
            when = datetime.fromisoformat(str(value))
            return (when.astimezone(ZoneInfo(zone)) if when.tzinfo else when).date()
        except (ValueError, OverflowError):
            return None

    @property
    def url(self) -> str:
        value = self.fields.get("url")
        if isinstance(value, str) and not re.search(r"[\s\x00-\x1f]", value):
            try:
                check_url(value)
                return value
            except (ValueError, Unavailable):
                pass
        return ""

    @property
    def title(self) -> str:
        heading = re.search(r"^#\s+(.+)", self.body, re.MULTILINE)
        return str(
            self.fields.get("title") or (heading[1] if heading else self.path.stem)
        )


@dataclass(frozen=True)
class Passage:
    field: str
    section: str
    start: int
    end: int
    text: str


def passages(doc: Document) -> Iterator[Passage]:
    yield Passage("title", "", 0, len(doc.title), doc.title)
    for key in (
        "tags",
        "categories",
        "aliases",
        "author",
        "channel",
        "identifier",
        "site",
        "published",
        "year",
        "source_kind",
        "original_message",
        "transcript",
        "comment",
        "status",
        "due",
    ):
        value = doc.fields.get(key)
        values = value if isinstance(value, list) else [value]
        text = " ".join(
            str(item) for item in values if isinstance(item, (str, int, date))
        )
        if text:
            yield Passage("meta." + key, "", 0, len(text), text)
    if url := doc.url:
        yield Passage("url", "", 0, len(url), url)
        if doc.fields.get("source_kind") == "github":
            name = urlsplit(url).path.strip("/").split("/")[-1].removesuffix(".git")
            if name:
                yield Passage("repository", "", 0, len(name), name)
    for first, last, section, field in sections(doc):
        for block in re.finditer(r"[^\n]+(?:\n[^\n]+)*", doc.body[first:last]):
            start = first + block.start()
            while start < first + block.end():
                end = min(start + 1200, first + block.end())
                if end < first + block.end():
                    split = max(
                        doc.body.rfind(" ", start, end),
                        doc.body.rfind("\n", start, end),
                    )
                    if split > start:
                        end = split + 1
                text = doc.body[start:end]
                if text.strip() and not text.startswith("![["):
                    yield Passage(field, section, start, end, text)
                start = end


def sections(doc: Document) -> Iterator[tuple[int, int, str, str]]:
    headings: dict[int, str] = {}
    fence = ""
    start = 0
    field = {"article": "author", "forward": "author", "summary": "summary"}.get(
        doc.kind, "body"
    )
    for line in re.finditer(r"^.*$", doc.body, re.MULTILINE):
        text = line[0].lstrip(" ")
        if fence:
            if text.startswith(fence) and not text.strip(fence[0]).strip():
                fence = ""
            continue
        if marker := re.match(r"`{3,}|~{3,}", text):
            fence = marker[0]
            continue
        if heading := re.match(r"^(#{1,6})[ \t]+(.+)", text):
            if line.start() > start:
                yield start, line.start(), " › ".join(headings.values()), field
            start = line.start()
            level = len(heading[1])
            headings = {n: s for n, s in headings.items() if n < level}
            headings[level] = heading[2].strip()
            if headings[level] == "Мой комментарий" and start >= int(
                str(doc.fields.get("source_length", 0))
            ):
                field = "comment"
    yield start, len(doc.body), " › ".join(headings.values()), field


EXCLUDED = {
    ".trash",
    ".obsidian",
    ".stfolder",
    "сводки",
    "черновики",
    "drafts",
    "settings",
    "настройки",
    "chats",
    "диалоги",
    "logs",
    "журналы",
    "08 вложения",
}


@dataclass
class Snapshot:
    documents: dict[UUID, Document]
    incomplete: bool


def scan(db: Connection, session: TaskSession) -> Snapshot:
    vault = session.vault
    if vault.resolve() != vault:
        raise OSError("Unsafe vault")
    documents: dict[UUID, Document] = {}
    seen: set[UUID] = set()
    incomplete = False
    for root, dirs, names in walk_active(vault):
        dirs[:] = [d for d in dirs if d.casefold() not in EXCLUDED]
        conflicts = {
            name.casefold().split(".sync-conflict-", 1)[0] + ".md"
            for name in names
            if ".sync-conflict-" in name.casefold() and name.lower().endswith(".md")
        }
        for name in names:
            path = (root / name).relative_to(vault)
            if (
                path.suffix.casefold() != ".md"
                or name.startswith((".", "~"))
                or name.lower().endswith((".tmp.md", ".bak.md", ".swp.md"))
                or (root / name).is_symlink()
            ):
                continue
            try:
                raw = read_document(vault, path)
                fields, body = frontmatter(raw)
                if fields.get("type", "note") not in (
                    "note",
                    "task",
                    "article",
                    "bookmark",
                    "project",
                    "forward",
                    "summary",
                ):
                    continue
                identifier = UUID(str(fields["id"]))
                duplicate = identifier in seen
                seen.add(identifier)
                if (
                    duplicate
                    or ".sync-conflict-" in name.casefold()
                    or name.casefold() in conflicts
                ):
                    documents.pop(identifier, None)
                    incomplete = True
                    continue
                size = fields.get("source_length", 0)
                if type(size) is not int or not 0 <= size <= len(body) or b"\0" in raw:
                    raise ValueError("Invalid source")
                if not isinstance(fields.get("private", False), bool):
                    incomplete = True
                    continue
                # YAML escapes can still produce values PostgreSQL cannot store.
                str(path).encode()
                for value in fields.values():
                    for scalar in value if isinstance(value, list) else [value]:
                        if isinstance(scalar, str) and b"\0" in scalar.encode():
                            raise ValueError("Invalid metadata")
                documents[identifier] = Document(
                    identifier,
                    sha256(bytes(path) + b"\0" + raw).hexdigest(),
                    path,
                    fields,
                    body,
                    bool(fields.get("private")) or not open_folder(vault, path.parent),
                )
            except (
                OSError,
                YAMLError,
                ValueError,
                TypeError,
                KeyError,
                RecursionError,
                OverflowError,
            ):
                incomplete = True
    owner = session.bot_id, session.owner_id
    for (key,) in db.execute(
        """SELECT task_id FROM task_heads
           WHERE bot_id=%s AND owner_id=%s AND conflict IS NOT NULL""",
        owner,
    ):
        if documents.pop(key, None):
            incomplete = True
    captures = {
        key: (private, parents)
        for key, private, parents in db.execute(
            """
        SELECT c.note_id,c.private,array_remove(array_append(array_agg(f.reply_to),c.reply_to),NULL)
        FROM telegram_captures c LEFT JOIN forward_parts f ON f.note_id=c.note_id
        WHERE c.bot_id=%s AND c.chat_id=%s
        GROUP BY c.note_id,c.private,c.reply_to""",
            owner,
        )
    }
    visible: dict[UUID, Document] = {}

    unresolved: set[UUID] = set()

    def resolve(key: UUID) -> Document:
        if key in visible:
            return visible[key]
        if key in unresolved:
            raise ValueError("Cyclic or unavailable source")
        unresolved.add(key)
        doc = documents[key]
        private, parents = captures.get(key, (False, []))
        sources = set()
        for parent in set(parents):
            ids = reply_sources(
                db, *owner, parent, include_private=True, direct_only=True
            )
            if ids is None:
                raise ValueError("Unknown reply")
            sources.update(ids)
        if "source_id" in doc.fields or "source_link" in doc.fields:
            sources.add(UUID(str(doc.fields["source_id"])))
        for source in sources:
            ancestor = resolve(source)
            private = private or ancestor.private
        visible[key] = replace(
            doc, private=doc.private or private, sources=tuple(sorted(sources))
        )
        return visible[key]

    for key in documents:
        try:
            resolve(key)
        except (ValueError, TypeError, KeyError, RecursionError):
            continue
    return Snapshot(visible, incomplete or len(documents) != len(visible))
