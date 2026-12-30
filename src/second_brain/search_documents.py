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

from second_brain import graph_block
from second_brain.mentions import KINDS
from second_brain.notes import source_address
from second_brain.privacy import capture_ids, open_folder, reply_sources, saved_copies
from second_brain.task_versions import Connection, TaskSession
from second_brain.tasks import frontmatter, parse_task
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
    unverified: bool = False
    relations: tuple[str, ...] = ()

    @property
    def kind(self) -> str:
        return str(self.fields.get("type", "note"))

    def saved(self, zone: str) -> date | None:
        value = self.fields.get("saved_at") or self.fields.get("created")
        if value is None:
            return None
        try:
            when = datetime.fromisoformat(str(value))
            return (when.astimezone(ZoneInfo(zone)) if when.tzinfo else when).date()
        except (ValueError, OverflowError):
            return None

    @property
    def url(self) -> str:
        return source_address(self.fields.get("url"))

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


def external_excerpt(doc: Document, field: str, offset: int, text: str) -> str:
    """Keep contiguous prose only, checking links against the unsplit body."""
    if field in {"body", "author", "comment", "summary"}:
        # The opening brackets may be in an earlier chunk or straddle the cut.
        opening = doc.body.rfind("[[", 0, offset + 1)
        if opening > doc.body.rfind("]]", 0, offset):
            return ""
    prefix = text.partition("[[")[0].rstrip()
    return "" if "]]" in prefix else prefix


def passages(doc: Document) -> Iterator[Passage]:
    yield Passage("title", "", 0, len(doc.title), doc.title)
    for key in (
        "tags",
        "categories",
        *KINDS,
        "aliases",
        "author",
        "channel",
        "identifier",
        "site",
        "published",
        "year",
        "source_kind",
        "revision",
        "duration",
        "video_id",
        "completeness",
        "publication_ids",
        "reason",
        "final_url",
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
        # Empty lines split the block without shifting offsets in the original.
        content = re.sub(
            r"!\[\[[^\]\n]+\]\]", lambda m: "\n" * len(m[0]), doc.body[first:last]
        )
        for block in re.finditer(r"[^\n]+(?:\n[^\n]+)*", content):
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
                if text.strip():
                    yield Passage(field, section, start, end, text)
                start = end


def prose_lines(body: str) -> Iterator[tuple[int, str]]:
    fence = ""
    for line in re.finditer(r"^.*$", body, re.MULTILINE):
        text = line[0].lstrip(" ")
        if fence:
            if text.startswith(fence) and not text.strip(fence[0]).strip():
                fence = ""
            continue
        if marker := re.match(r"`{3,}|~{3,}", text):
            fence = marker[0]
            continue
        if not line[0].startswith(("    ", "\t")):
            yield line.start(), text


MERGED_SOURCE = re.compile(
    r"^## Объединение[ \t]*\n(?:\n[^\n]*\n\n[^\n]* · ([0-9a-f-]{36}) · [^\n]*\n\n)?",
    re.MULTILINE,
)


def sections(doc: Document) -> Iterator[tuple[int, int, str, str]]:
    originals = doc.fields.get("sb_merged")
    if doc.kind not in {"article", "bookmark", "forward"} or not isinstance(
        originals, list
    ):
        yield from source_sections(doc)
        return
    # A missing closing code fence in a comment must not hide a new source.
    # Parse every source separately, using its own captured length or summary.
    headers = {
        str(item.get("id")): item for item in originals if isinstance(item, dict)
    }
    fields = doc.fields
    start = 0
    for marker in MERGED_SOURCE.finditer(doc.body):
        piece = replace(doc, fields=fields, body=doc.body[start : marker.start()])
        yield from source_sections(piece, start)
        yield marker.start(), marker.end(), "Объединение", "provenance"
        fields = headers.get(marker[1], {"type": "article"})
        start = marker.end()
    yield from source_sections(
        replace(doc, fields=fields, body=doc.body[start:]), start
    )


def source_sections(
    doc: Document, base: int = 0
) -> Iterator[tuple[int, int, str, str]]:
    headings: dict[int, str] = {}
    start = 0
    field = {"article": "author", "forward": "author", "summary": "summary"}.get(
        doc.kind, "body"
    )
    boundary = len(doc.body)
    if doc.kind == "bookmark":
        boundary = 0
    elif field == "author":
        marker = "!" + str(doc.fields.get("summary_link", ""))
        if marker != "!" and marker in doc.body:
            boundary = doc.body.rindex(marker) + len(marker)
        elif isinstance(length := doc.fields.get("source_length"), int):
            boundary = length
    for offset, text in prose_lines(doc.body):
        if heading := re.match(r"^(#{1,6})[ \t]+(.+)", text):
            if offset > start:
                yield base + start, base + offset, " › ".join(headings.values()), field
            start = offset
            level = len(heading[1])
            headings = {n: s for n, s in headings.items() if n < level}
            headings[level] = heading[2].strip()
            if headings[level] == "Мой комментарий" and start >= boundary:
                field = "comment"
    yield base + start, base + len(doc.body), " › ".join(headings.values()), field


TEMPLATES = {"шаблоны", "templates"}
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
    unavailable: set[Path]
    conflicts: tuple[tuple[tuple[Path, bool], ...], ...] = ()


def indexed_words(db: Connection, session: TaskSession) -> dict[UUID, str]:
    return dict(
        db.execute(
            """SELECT document_id,version FROM search_passages
               WHERE bot_id=%s AND owner_id=%s AND field='title'""",
            (session.bot_id, session.owner_id),
        )
    )


def scan(
    db: Connection,
    session: TaskSession,
    previous: Snapshot | None = None,
    *,
    chat: bool = False,
    merging: bool = False,
) -> Snapshot:
    cached = (
        {doc.version: doc for doc in previous.documents.values()} if previous else {}
    )
    vault = session.vault
    if vault.resolve() != vault:
        raise OSError("Unsafe vault")
    archive_parents: dict[UUID, set[UUID]] = {}
    closed: set[UUID] = set()
    archive = db.execute("SELECT to_regclass('archive_binding')").fetchone() != (None,)
    if archive:
        from second_brain.archive_registry import bound

        manifest = bound(db, session)
        closed = {
            UUID(entry["id"])
            for entry in manifest["files"]
            if entry["id"] and entry["private"]
        }
        closed.update(
            key
            for (key,) in db.execute(
                "SELECT note_id FROM archive_documents WHERE bot_id=%s AND owner_id=%s AND closed",
                session[2:],
            )
        )
        archive_parents = {
            UUID(entry["id"]): {UUID(key) for key in entry["parents"]}
            for entry in manifest["files"]
            if entry["id"]
        }
    documents: dict[UUID, Document] = {}
    paths: set[Path] = set()
    seen: dict[UUID, list[tuple[Path, bool]]] = {}
    incomplete = False
    verified: dict[UUID, str] = (
        dict(
            db.execute(
                "SELECT task_id,version FROM task_heads WHERE bot_id=%s AND owner_id=%s",
                (session.bot_id, session.owner_id),
            )
        )
        if chat
        else {}
    )
    for root, dirs, names in walk_active(vault):
        dirs[:] = [
            d
            for d in dirs
            if d.casefold() not in EXCLUDED
            and not (archive and (d.startswith(".") or d.casefold() in TEMPLATES))
        ]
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
            paths.add(path)
            try:
                raw = read_document(vault, path)
                version = sha256(bytes(path) + b"\0" + raw).hexdigest()
                known = cached.get(version)
                if known:
                    fields, body = known.fields, known.body
                else:
                    fields, body = frontmatter(raw)
                identifier = UUID(str(fields["id"]))
                hidden = (
                    identifier in closed
                    or fields.get("private", False) is not False
                    or not open_folder(vault, path.parent)
                )
                copies = seen.setdefault(identifier, [])
                copies.append(
                    (path, hidden or "source_id" in fields or "source_link" in fields)
                )
                duplicate = len(copies) > 1
                if (
                    duplicate
                    or ".sync-conflict-" in name.casefold()
                    or name.casefold() in conflicts
                ):
                    documents.pop(identifier, None)
                    incomplete = True
                    continue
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
                if fields.get("type") == "task" and not known:
                    parse_task(path, raw)
                # A later Telegram comment is appended without changing the
                # header. Trust the captured length only for a matching prefix.
                if (
                    not known
                    and fields.get("type") in ("forward", "article")
                    and "source_length" not in fields
                    and "summary_link" not in fields
                    and "\n\n## Мой комментарий\n" in body
                ):
                    saved = db.execute(
                        """SELECT content FROM article_jobs JOIN telegram_captures USING(note_id)
                           WHERE bot_id=%s AND chat_id=%s AND note_id=%s AND content IS NOT NULL""",
                        (session.bot_id, session.owner_id, identifier),
                    ).fetchone()
                    if saved:
                        original = saved[0].partition("\n---\n")[2]
                        if original and body.startswith(
                            original + "\n\n## Мой комментарий\n"
                        ):
                            fields = fields | {"source_length": len(original)}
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
                relations: tuple[str, ...] = ()
                if fields.get("type", "note") in ("note", "project"):
                    if known:
                        relations = known.relations
                    else:
                        body, relations = graph_block.split(body)
                documents[identifier] = Document(
                    identifier,
                    version,
                    path,
                    fields,
                    body,
                    hidden
                    or (
                        chat
                        and identifier in verified
                        and verified.get(identifier) != sha256(raw).hexdigest()
                    ),
                    relations=relations,
                    unverified=chat
                    and fields.get("type") == "task"
                    and identifier not in verified,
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
        for note, source, plan, article, private, parents in db.execute(
            """
        SELECT c.note_id,c.source_id,c.plan,c.article_plan,c.private,array_remove(array_append(array_agg(f.reply_to),c.reply_to),NULL)
        FROM telegram_captures c LEFT JOIN forward_parts f ON f.note_id=c.note_id
        WHERE c.bot_id=%s AND c.chat_id=%s
        GROUP BY c.bot_id,c.chat_id,c.message_id""",
            owner,
        )
        for key in capture_ids(note, source, plan, article)
    }
    derived = saved_copies(db, owner)
    visible: dict[UUID, Document] = {}

    unresolved: set[UUID] = set()

    def resolve(key: UUID) -> Document:
        if key in visible:
            return visible[key]
        if key in unresolved:
            raise ValueError("Cyclic or unavailable source")
        unresolved.add(key)
        doc = documents[key]
        if key in derived and "chat_turn_ids" not in doc.fields:
            # Offline metadata edits cannot turn an assistant response into owner evidence.
            doc = replace(doc, fields=doc.fields | {"chat_turn_ids": []})
        private, parents = captures.get(key, (False, []))
        sources = set(archive_parents.get(key, ()))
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

    if not merging:
        for (key,) in db.execute(
            """SELECT unnest(nodes) FROM graph_merges WHERE bot_id=%s AND owner_id=%s AND vault=%s AND state IN ('installing','restoring')""",
            (*owner, str(vault)),
        ):
            incomplete = True
            documents.pop(key, None)
    for key in documents:
        try:
            resolve(key)
        except (ValueError, TypeError, KeyError, RecursionError):
            continue
    return Snapshot(
        visible,
        incomplete or len(documents) != len(visible),
        paths - {doc.path for doc in visible.values()},
        tuple(
            tuple(
                sorted(
                    (path, locked or bool(private or parents))
                    for path, locked in copies
                )
            )
            for key, copies in seen.items()
            if len(copies) > 1
            for private, parents in [captures.get(key, (False, []))]
        ),
    )
