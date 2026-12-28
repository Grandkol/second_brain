"""Owner-approved vocabulary and local classification of Markdown documents."""

import re
from dataclasses import dataclass, field
from hashlib import sha256
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb
from ruamel.yaml.error import YAMLError

from second_brain import mentions
from second_brain.privacy import privacy_mode
from second_brain.search_documents import Document, scan
from second_brain.task_versions import Connection, TaskSession
from second_brain.task_write import patch_header, replace_document
from second_brain.tasks import frontmatter
from second_brain.vault import read_document
from second_brain.vocabulary import Tags
from second_brain.vocabulary import matches as matches
from second_brain.vocabulary import normalized as normalized

type Labels = dict[str, list[str]]
FIELDS = ("categories", "tags", *mentions.KINDS)

STARTER = {
    "categories": [
        "Разработка",
        "Разработка/Backend",
        "Искусственный интеллект",
        "Искусственный интеллект/AI-агенты",
        "Обучение",
        "Работа и бизнес",
        "Финансы",
        "Здоровье",
        "Личное",
        "Идеи",
    ],
    "tags": ["Python", "FastAPI"],
}


def initialize(db: Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_notes (
            bot_id bigint, owner_id bigint, note_id uuid, content text NOT NULL,
            observed jsonb NOT NULL, blocked jsonb NOT NULL DEFAULT '{}',
            origins jsonb NOT NULL DEFAULT '{}', pending boolean NOT NULL,
            PRIMARY KEY(bot_id,owner_id,note_id)
        );
        CREATE TABLE IF NOT EXISTS knowledge_operations (
            bot_id bigint, owner_id bigint, note_id uuid, operation uuid PRIMARY KEY,
            path text NOT NULL, before_hash text NOT NULL, after_hash text NOT NULL,
            added jsonb NOT NULL, removed jsonb NOT NULL, reason text NOT NULL,
            status text NOT NULL DEFAULT 'pending', manual boolean NOT NULL,
            created timestamptz NOT NULL DEFAULT now()
        );
        ALTER TABLE knowledge_operations ADD COLUMN IF NOT EXISTS batch uuid;
        CREATE INDEX IF NOT EXISTS knowledge_operations_by_note ON knowledge_operations
            (bot_id,owner_id,note_id,status);
        CREATE TABLE IF NOT EXISTS knowledge_suggestions (
            bot_id bigint, owner_id bigint, note_id uuid, content text, private boolean,
            field text, value text, reason text NOT NULL, status text NOT NULL DEFAULT 'pending',
            PRIMARY KEY(bot_id,owner_id,note_id,content,private,field,value)
        );
        CREATE TABLE IF NOT EXISTS knowledge_receipts (
            bot_id bigint, owner_id bigint, note_id uuid,
            message_id bigint NOT NULL, answer text NOT NULL, markup jsonb NOT NULL,
            PRIMARY KEY(bot_id,owner_id,note_id)
        );
        CREATE TABLE IF NOT EXISTS knowledge_settings (
            bot_id bigint, owner_id bigint, revision uuid NOT NULL,
            vocabulary jsonb NOT NULL, enabled boolean NOT NULL,
            PRIMARY KEY(bot_id,owner_id)
        );
        ALTER TABLE knowledge_settings ADD COLUMN IF NOT EXISTS synonyms jsonb NOT NULL DEFAULT '{}';
        CREATE TABLE IF NOT EXISTS knowledge_actions (
            bot_id bigint, owner_id bigint, token uuid PRIMARY KEY,
            message_id bigint, command text NOT NULL, payload jsonb NOT NULL
        );
        CREATE INDEX IF NOT EXISTS knowledge_prompts ON knowledge_actions
            (bot_id,owner_id,message_id) WHERE command='reply'
    """)


@dataclass
class Settings:
    vocabulary: Labels
    revision: UUID | None = None
    enabled: bool = False
    synonyms: Labels = field(default_factory=dict)

    @property
    def tags(self) -> Tags:
        return Tags(self.vocabulary["tags"], self.synonyms)


def settings(db: Connection, session: TaskSession) -> Settings:
    row = db.execute(
        """SELECT vocabulary,revision,enabled,synonyms FROM knowledge_settings
           WHERE bot_id=%s AND owner_id=%s""",
        session[2:],
    ).fetchone()
    return Settings(*row) if row else Settings(STARTER)


def lock(db: Connection, session: TaskSession) -> None:
    db.execute(
        "SELECT pg_advisory_lock(hashtextextended(%s,0))",
        (f"knowledge:{session.bot_id}:{session.owner_id}",),
    )


def configure(
    db: Connection,
    session: TaskSession,
    vocabulary: Labels,
    enabled: bool,
    synonyms: Labels | None = None,
) -> None:
    config = settings(db, session)
    if synonyms is None:
        synonyms = config.synonyms
    if enabled and not config.enabled:
        for doc in scan(db, session).documents.values():
            if eligible(doc):
                try:
                    observe(db, session, doc, baseline=True)
                except INVALID:
                    continue
    db.execute(
        """INSERT INTO knowledge_settings (bot_id,owner_id,revision,vocabulary,enabled,synonyms) VALUES(%s,%s,%s,%s,%s,%s)
                  ON CONFLICT(bot_id,owner_id) DO UPDATE SET revision=excluded.revision,
                  vocabulary=excluded.vocabulary,enabled=excluded.enabled,synonyms=excluded.synonyms""",
        (*session[2:], uuid4(), Jsonb(vocabulary), enabled, Jsonb(synonyms)),
    )


def parse(text: str) -> Labels:
    labels: Labels = {"categories": [], "tags": []}
    for line in text.splitlines():
        for item in line.split(","):
            value = " ".join(item.split())
            if not value:
                continue
            field = "tags" if value.startswith("#") else "categories"
            value = value.removeprefix("#")
            parts = value.split("/")
            if (
                not value
                or len(value) > 80
                or any(not part or part != part.strip() for part in parts)
                or (field == "categories" and len(parts) > 3)
            ):
                raise ValueError("Invalid label")
            if value not in labels[field]:
                labels[field].append(value)
    if not any(labels.values()) or len(text) > 1500:
        raise ValueError("Invalid list")
    return labels


def dictionary(text: str) -> tuple[Labels, Labels]:
    if len(text) > 1500:
        raise ValueError("Invalid list")
    names = []
    synonyms: Labels = {}
    seen = set()
    for item in re.split(r"[,\n]", text):
        item = item.strip()
        if not item.startswith("#"):
            names.append(item)
            continue
        name, *aliases = [" ".join(part.split()) for part in item[1:].split("=")]
        if " " in name:
            aliases.insert(0, name)
            name = name.replace(" ", "-")
        if normalized(name) in seen or any(not v or len(v) > 80 for v in aliases):
            raise ValueError("Invalid tag")
        seen.add(normalized(name))
        names.append("#" + name)
        if aliases:
            synonyms[name] = list(dict.fromkeys(aliases))
    if any(normalized(alias) in seen for group in synonyms.values() for alias in group):
        raise ValueError("A primary tag cannot be an alias")
    return parse(",".join(names)), synonyms


INVALID = (
    OSError,
    ValueError,
    TypeError,
    YAMLError,
    RecursionError,
    OverflowError,
    KeyError,
)


def eligible(doc: Document) -> bool:
    return doc.kind == "note" and not any(
        p.casefold() in {"09 архив", "архив", "archive", "trash", "корзина"}
        or p.startswith(".")
        for p in doc.path.parts[:-1]
    )


def text(doc: Document) -> str:
    return " ".join((str(doc.fields.get("title", "")) + " " + doc.body).split())


def content(doc: Document) -> str:
    meaningful = re.sub(r"[*~\x60]|(?m:^[#]+ )", "", text(doc).casefold())
    return sha256(meaningful.encode()).hexdigest()


def labels(doc: Document) -> Labels:
    result = {}
    for key in FIELDS:
        value = doc.fields.get(key, [])
        if key not in mentions.KINDS and isinstance(value, str):
            value = [value]
        if not isinstance(value, list) or any(
            not isinstance(item, str) for item in value
        ):
            raise ValueError("Invalid classification field")
        result[key] = value
    return result


def difference(left: Labels, right: Labels) -> Labels:
    return {
        k: [v for v in values if v not in right.get(k, [])]
        for k, values in left.items()
    }


@dataclass
class State:
    content: str
    observed: Labels
    pending: bool
    blocked: Labels = field(default_factory=dict)
    origins: dict[str, dict[str, str]] = field(default_factory=dict)

    def update(self, current: Labels, operation: UUID | None = None) -> None:
        for key, removed in difference(self.observed, current).items():
            for value in removed:
                self.origins.setdefault(key, {}).pop(value, None)
                blocks = self.blocked.setdefault(key, [])
                if normalized(value) not in blocks:
                    blocks.append(normalized(value))
        for key, added in difference(current, self.observed).items():
            for value in added:
                if operation:
                    self.origins.setdefault(key, {})[value] = str(operation)
                if normalized(value) in self.blocked.get(key, []):
                    self.blocked[key].remove(normalized(value))
        self.observed = current

    def save(self, db: Connection, session: TaskSession, identifier: UUID) -> None:
        db.execute(
            """INSERT INTO knowledge_notes(bot_id,owner_id,note_id,content,observed,pending,blocked,origins)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT(bot_id,owner_id,note_id) DO UPDATE SET content=excluded.content,
            observed=excluded.observed,pending=excluded.pending,blocked=excluded.blocked,origins=excluded.origins""",
            (
                *session[2:],
                identifier,
                self.content,
                Jsonb(self.observed),
                self.pending,
                Jsonb(self.blocked),
                Jsonb(self.origins),
            ),
        )


def complete(db: Connection, operation: UUID) -> None:
    db.execute(
        """UPDATE capture_creations c SET version=o.after_hash
        FROM knowledge_operations o WHERE o.operation=%s AND c.item=o.note_id
        AND c.version=o.before_hash AND c.path=o.path AND c.state='created'""",
        (operation,),
    )
    db.execute(
        "UPDATE knowledge_operations SET status='applied' WHERE operation=%s",
        (operation,),
    )


def observe(
    db: Connection, session: TaskSession, doc: Document, *, baseline: bool = False
) -> State:
    key = (*session[2:], doc.id)
    row = db.execute(
        """SELECT content,observed,pending,blocked,origins FROM knowledge_notes
                    WHERE bot_id=%s AND owner_id=%s AND note_id=%s""",
        key,
    ).fetchone()
    current = labels(doc)
    digest = content(doc)
    state = State(*row) if row else State(digest, current, not baseline)
    interrupted = db.execute(
        """SELECT operation,after_hash FROM knowledge_operations
        WHERE bot_id=%s AND owner_id=%s AND note_id=%s AND status='pending'""",
        key,
    ).fetchone()
    if interrupted:
        operation, after = interrupted
        if sha256(read_document(session.vault, doc.path)).hexdigest() == after:
            state.update(current, operation)
            complete(db, operation)
            state.pending = False
        else:
            db.execute(
                "UPDATE knowledge_operations SET status='skipped' WHERE operation=%s",
                (operation,),
            )
    if state.observed != current:
        state.update(current)
    if state.content != digest:
        state.content = digest
        state.pending = True
    if baseline:
        state.pending = False
    if (
        not row
        or (state.content, state.observed, state.pending, state.blocked, state.origins)
        != row
        or interrupted
    ):
        state.save(db, session, doc.id)
    return state


def apply(
    db: Connection,
    session: TaskSession,
    doc: Document,
    state: State,
    target: Labels,
    reason: str,
    *,
    manual: bool = False,
    batch: UUID | None = None,
) -> UUID | None:
    """Commit intent before publication. Caller holds the session lock until commit."""
    target = state.observed | target
    changes = {k: v for k, v in target.items() if v != state.observed.get(k, [])}
    if not changes:
        return None
    if any(key not in FIELDS for key in changes):
        raise ValueError("Invalid classification field")
    if not manual:
        config = settings(db, session)
        approved = config.vocabulary
        blocked = state.blocked | {
            "tags": list(config.tags.excluded(state.blocked.get("tags", [])))
        }
        if any(difference(state.observed, target).values()) or any(
            value not in approved.get(key, [])
            or normalized(value) in blocked.get(key, [])
            for key, added in difference(target, state.observed).items()
            for value in added
        ):
            raise ValueError("Unapproved classification")
    raw = read_document(session.vault, doc.path)
    if sha256(bytes(doc.path) + b"\0" + raw).hexdigest() != doc.version:
        raise ValueError("Stale document")
    updated = patch_header(raw, dict(changes), keep_comments=True)
    props, body = frontmatter(raw)
    if frontmatter(updated) != (props | changes, body):
        raise ValueError("Unexpected patch")
    operation = uuid4()
    mode = privacy_mode(db, *session[2:])[0]
    db.execute(
        """INSERT INTO knowledge_operations
        (bot_id,owner_id,note_id,operation,path,before_hash,after_hash,added,removed,reason,manual,batch)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            *session[2:],
            doc.id,
            operation,
            str(doc.path),
            sha256(raw).hexdigest(),
            sha256(updated).hexdigest(),
            Jsonb(difference(target, state.observed)),
            Jsonb(difference(state.observed, target)),
            reason,
            manual,
            batch,
        ),
    )
    db.commit()
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (str(doc.id),))

    def authorized() -> bool:
        return (
            settings(db, session).enabled
            and privacy_mode(db, *session[2:])[0] == mode
            and scan(db, session).documents.get(doc.id) == doc
        )

    replace_document(session.vault, doc.path, raw, updated, authorize=authorized)
    state.update(target, operation)
    state.save(db, session, doc.id)
    complete(db, operation)
    return operation


def suggest(
    db: Connection,
    session: TaskSession,
    doc: Document,
    field: str,
    value: str,
    reason: str,
) -> None:
    if field in mentions.KINDS and not mentions.grounded(text(doc), value):
        return
    db.execute(
        """INSERT INTO knowledge_suggestions
              (bot_id,owner_id,note_id,content,private,field,value,reason)
              VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
        (*session[2:], doc.id, content(doc), doc.private, field, value, reason),
    )


def classify(
    db: Connection,
    session: TaskSession,
    doc: Document,
    state: State,
    vocabulary: Labels,
) -> UUID | None:
    material = text(doc)
    body = normalized(
        re.sub(r"https?://\S+|!\[\[.*?\]\]|\x60[^\x60]*\x60", " ", material)
    )
    uncertain = bool(
        re.search(
            r"\?|\b(?:не|нет|без|или|возможно|наверное|вероятно|сомневаюсь|может быть|not|no|or|maybe|without)\b",
            body,
        )
    )
    dictionary_tags = settings(db, session).tags
    tags = []
    contested: set[str] = set()
    for term, options in dictionary_tags.by_term.items():
        if matches(body, term):
            if len(options) > 1:
                contested.update(options)
            for name in options:
                if name not in tags:
                    tags.append(name)
    categories = []
    for category in vocabulary["categories"]:
        leaf = category.split("/")[-1]
        if matches(body, leaf) or (
            category == "Разработка/Backend"
            and "FastAPI" in tags
            and "FastAPI" not in contested
        ):
            categories.append(category)
    target: Labels = {}
    for key, values in (("categories", categories), ("tags", tags)):
        current = state.observed[key]
        excluded = set(map(normalized, current)) | set(state.blocked.get(key, []))
        if key == "tags":
            excluded = dictionary_tags.excluded(list(excluded))
        target[key] = current.copy()
        for value in values:
            if normalized(value) in excluded:
                continue
            leaf = normalized(value.split("/")[-1])
            ambiguous = sum(normalized(v.split("/")[-1]) == leaf for v in values) > 1
            ambiguous = ambiguous or (key == "tags" and value in contested)
            if ambiguous or uncertain:
                suggest(
                    db,
                    session,
                    doc,
                    key,
                    value,
                    "Несколько трактовок" if ambiguous else "Неясный контекст",
                )
            else:
                target[key].append(value)
                excluded.add(normalized(value))
    known = (
        set(dictionary_tags.by_term)
        | set(map(normalized, state.observed["tags"]))
        | set(state.blocked.get("tags", []))
    )
    for value in set(re.findall(r"(?<![\w#])#([\w-]{1,80})(?![\w-])", material)):
        if normalized(value) not in known:
            suggest(db, session, doc, "tags", value, "Новый тег в тексте")
    for key, value, reason in mentions.proposals(material):
        if normalized(value) not in map(normalized, state.observed[key]):
            suggest(db, session, doc, key, value, reason)
    operation = apply(db, session, doc, state, target, "Совпало со словарём")
    state.pending = False
    state.save(db, session, doc.id)
    return operation


def process(session: TaskSession) -> None:
    with psycopg.connect(session.database) as db:
        if not settings(db, session).enabled:
            return
        lock(db, session)
        config = settings(db, session)
        if not config.enabled:
            return
        snapshot = scan(db, session)
        waiting = {
            row[0]
            for row in db.execute(
                """SELECT note_id FROM telegram_captures
            WHERE bot_id=%s AND chat_id=%s AND NOT answered""",
                session[2:],
            )
        }
        verified = {
            identifier: (digest, values)
            for identifier, digest, values in db.execute(
                """SELECT note_id,content,observed FROM knowledge_notes n
            WHERE bot_id=%s AND owner_id=%s AND NOT pending AND NOT EXISTS
                (SELECT 1 FROM knowledge_operations o WHERE o.note_id=n.note_id AND o.status='pending')
            """,
                session[2:],
            )
        }
        for doc in snapshot.documents.values():
            if not eligible(doc) or doc.id in waiting:
                continue
            try:
                if verified.get(doc.id) == (content(doc), labels(doc)):
                    continue
                state = observe(db, session, doc)
                if state.pending:
                    classify(db, session, doc, state, config.vocabulary)
                db.commit()
            except INVALID:
                db.rollback()


def undo(
    db: Connection, session: TaskSession, doc: Document, state: State, operation: UUID
) -> UUID | None:
    target = {
        key: [v for v in values if state.origins.get(key, {}).get(v) != str(operation)]
        for key, values in state.observed.items()
    }
    return apply(db, session, doc, state, target, "Отмена разметки", manual=True)
