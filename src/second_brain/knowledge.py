"""Owner-approved vocabulary and local classification of Markdown documents."""

import re
from dataclasses import dataclass, field
from hashlib import sha256
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb
from ruamel.yaml.error import YAMLError

from second_brain import mentions, personal_rules, vocabulary
from second_brain.ai import AI
from second_brain.privacy import capture_ids, open_folder, privacy_mode
from second_brain.search_documents import Document, scan
from second_brain.task_versions import Connection, TaskSession, head, remember
from second_brain.task_write import patch_header, replace_document
from second_brain.tasks import frontmatter, parse_task
from second_brain.vault import read_document
from second_brain.vocabulary import Tags

matches = vocabulary.matches
normalized = vocabulary.normalized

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
    personal_rules.initialize(db)
    db.execute("""
        CREATE TABLE IF NOT EXISTS archive_analysis (
            bot_id bigint, owner_id bigint, binding text NOT NULL,
            sample uuid[] NOT NULL, active boolean NOT NULL DEFAULT false, epoch bigint NOT NULL DEFAULT 0,
            PRIMARY KEY(bot_id,owner_id)
        );
        CREATE TABLE IF NOT EXISTS archive_tasks (
            bot_id bigint, owner_id bigint, path text, task_id uuid, version text NOT NULL,
            activated timestamptz, PRIMARY KEY(bot_id,owner_id,path)
        );
        CREATE TABLE IF NOT EXISTS archive_documents (
            bot_id bigint, owner_id bigint, note_id uuid, digest text NOT NULL,
            closed boolean NOT NULL, PRIMARY KEY(bot_id,owner_id,note_id)
        );
        CREATE TABLE IF NOT EXISTS knowledge_notes (
            bot_id bigint, owner_id bigint, note_id uuid, content text NOT NULL,
            observed jsonb NOT NULL, blocked jsonb NOT NULL DEFAULT '{}',
            origins jsonb NOT NULL DEFAULT '{}', pending boolean NOT NULL,
            PRIMARY KEY(bot_id,owner_id,note_id)
        );
        ALTER TABLE knowledge_notes ADD COLUMN IF NOT EXISTS source_stamp text;
        ALTER TABLE knowledge_notes ADD COLUMN IF NOT EXISTS example_revision uuid,
                                    ADD COLUMN IF NOT EXISTS example_scope boolean;
        CREATE TABLE IF NOT EXISTS knowledge_operations (
            bot_id bigint, owner_id bigint, note_id uuid, operation uuid PRIMARY KEY,
            path text NOT NULL, before_hash text NOT NULL, after_hash text NOT NULL,
            added jsonb NOT NULL, removed jsonb NOT NULL, reason text NOT NULL,
            status text NOT NULL DEFAULT 'pending', manual boolean NOT NULL,
            created timestamptz NOT NULL DEFAULT now()
        );
        ALTER TABLE knowledge_operations ADD COLUMN IF NOT EXISTS inherited_from uuid;
        ALTER TABLE knowledge_operations ADD COLUMN IF NOT EXISTS batch uuid;
        ALTER TABLE knowledge_operations ADD COLUMN IF NOT EXISTS choice_scope boolean;
        CREATE INDEX IF NOT EXISTS knowledge_operations_by_note ON knowledge_operations
            (bot_id,owner_id,note_id,status);
        CREATE TABLE IF NOT EXISTS knowledge_suggestions (
            bot_id bigint, owner_id bigint, note_id uuid, content text, private boolean,
            field text, value text, reason text NOT NULL, status text NOT NULL DEFAULT 'pending',
            PRIMARY KEY(bot_id,owner_id,note_id,content,private,field,value)
        );
        ALTER TABLE knowledge_suggestions ADD COLUMN IF NOT EXISTS examples uuid[] NOT NULL DEFAULT '{}',
            ADD COLUMN IF NOT EXISTS decisions uuid[],
            ADD COLUMN IF NOT EXISTS ai_job uuid;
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
        documents = scan(db, session).documents
        for doc in documents.values():
            if eligible(doc, projects=True):
                try:
                    state = observe(db, session, doc, baseline=True)
                    if source := reading_source(doc, documents):
                        state.source_stamp = source_stamp(session, doc, source)
                        state.save(db, session, doc.id)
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


def study_task(fields: dict[str, object], body: str) -> bool:
    return (
        fields.get("status") == "active"
        and "repeat" not in fields
        and "series_id" not in fields
        and (
            ("source_id" in fields and body.startswith("Вернуться к заметке"))
            or bool(
                re.match(
                    r"(?:(?:сегодня|завтра|послезавтра|утром|вечером|в \d{1,2}(?::\d\d)?)\s+)*"
                    r"(?:пройти курс|изучить|изучать|исследовать|разобрать|разобраться|прочитать|почитать|study|research|read|learn)\b",
                    body.strip(),
                    re.IGNORECASE,
                )
            )
        )
    )


def imported(db: Connection, session: TaskSession) -> dict[UUID, str]:
    return dict(
        db.execute(
            "SELECT note_id,digest FROM archive_documents WHERE bot_id=%s AND owner_id=%s",
            session[2:],
        )
    )


def close_archive(
    db: Connection, session: TaskSession, docs: dict[UUID, Document]
) -> None:
    """Losing an observed privacy marker must not reopen an old paid result."""
    closed = [i for i, d in docs.items() if d.private]
    if closed:
        db.execute(
            """UPDATE archive_documents SET closed=true
            WHERE bot_id=%s AND owner_id=%s AND note_id=ANY(%s) AND NOT closed""",
            (*session[2:], closed),
        )
        db.execute(
            """DELETE FROM knowledge_suggestions s USING archive_documents a
            WHERE (s.bot_id,s.owner_id,s.note_id,s.content)=(a.bot_id,a.owner_id,a.note_id,a.digest)
            AND s.bot_id=%s AND s.owner_id=%s AND a.closed AND s.ai_job IS NOT NULL AND s.status='pending'""",
            session[2:],
        )


def eligible(doc: Document, *, projects: bool = False) -> bool:
    if doc.kind == "note" and "sb_entity" in doc.fields:
        return False
    if doc.kind == "task":
        if not study_task(doc.fields, doc.body):
            return False
    elif doc.kind not in {"note", "article", "bookmark", "forward"} and not (
        projects and doc.kind == "project"
    ):
        return False
    return not any(
        p.casefold() in {"09 архив", "архив", "archive", "trash", "корзина"}
        or p.startswith(".")
        for p in doc.path.parts[:-1]
    )


def reading_source(doc: Document, documents: dict[UUID, Document]) -> Document | None:
    if doc.kind != "task" or "source_id" not in doc.fields:
        return None
    source = documents[UUID(str(doc.fields["source_id"]))]
    if source.kind == "task" or not eligible(source):
        raise ValueError("Invalid reading source")
    return source


def protected(session: TaskSession, doc: Document) -> bool:
    # The projected privacy includes ancestors. The destination itself must be closed.
    return bool(doc.fields.get("private")) or not open_folder(
        session.vault, doc.path.parent
    )


def source_stamp(session: TaskSession, doc: Document, source: Document) -> str:
    values = (
        source.id,
        labels(source)["categories"],
        source.private,
        protected(session, doc),
    )
    return sha256(repr(values).encode()).hexdigest()


def material_lines(doc: Document) -> str:
    body = doc.body
    if doc.fields.get("source_kind") == "github":
        body = body.replace("Языки и технологии — нет сведений", "")
    if doc.kind == "bookmark":
        body = body.removeprefix(str(doc.fields.get("reason", "")))
    return "\n".join(
        [str(doc.fields.get(k, "")) for k in ("title", "comment", "transcript")]
        + [body]
    )


def text(doc: Document) -> str:
    return " ".join(material_lines(doc).split())


def matching_text(material: str) -> str:
    return re.sub(r"https?://\S+|!\[\[.*?\]\]|\x60[^\x60]*\x60", " ", material)


def content(doc: Document) -> str:
    material = re.sub(
        r"!\[\[.*?\]\]|!\[[^\]\n]*\]\([^\n)]*\)", " ", material_lines(doc)
    )
    plain = re.sub(
        r"(?m)^[ \t]*(?:>[ \t]*)*(?:#{1,6}[ \t]+|[-+*][ \t]+)?", "", material
    )
    meaningful = normalized(re.sub(r"[*~\x60]", "", plain))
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


def caption(values: Labels) -> str:
    lines = []
    if values["categories"]:
        lines.append(
            "📂 " + " · ".join(v.replace("/", " → ") for v in values["categories"][:2])
        )
    if values["tags"]:
        lines.append("🏷 " + " · ".join(values["tags"][:5]))
    return "\n".join(lines)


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

    source_stamp: str | None = None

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
            """INSERT INTO knowledge_notes(bot_id,owner_id,note_id,content,observed,pending,blocked,origins,source_stamp)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT(bot_id,owner_id,note_id) DO UPDATE SET content=excluded.content,
            observed=excluded.observed,pending=excluded.pending,blocked=excluded.blocked,origins=excluded.origins,source_stamp=excluded.source_stamp""",
            (
                *session[2:],
                identifier,
                self.content,
                Jsonb(self.observed),
                self.pending,
                Jsonb(self.blocked),
                Jsonb(self.origins),
                self.source_stamp,
            ),
        )


def complete(
    db: Connection, session: TaskSession, operation: UUID, doc: Document, updated: bytes
) -> None:
    if doc.kind == "task":
        key = (*session[2:], doc.id)
        task = parse_task(doc.path, updated)
        version = head(db, key)
        if version and not version.conflict and version.path == str(doc.path):
            if db.execute(
                "SELECT 1 FROM knowledge_operations WHERE operation=%s AND before_hash=%s",
                (operation, version.version),
            ).fetchone():
                remember(db, key, task, local_edit=True)
            # Preserve live reminder and card controls across a label-only change.
            db.execute(
                """UPDATE task_actions a SET version=o.after_hash FROM knowledge_operations o
                  WHERE o.operation=%s AND a.bot_id=o.bot_id AND a.owner_id=o.owner_id
                  AND a.task_id=o.note_id AND a.path=o.path AND a.version=o.before_hash
                  AND NOT a.finished AND a.clicked IS NULL AND a.decision IS NULL
                  AND a.action IN ('open','completed','snooze','snooze15','reschedule','reminders','confirm_cancel')""",
                (operation,),
            )
    if doc.kind == "bookmark":
        # A retry checks the entire bookmark against its last published bytes.
        db.execute(
            """UPDATE article_jobs j SET content=%s
            FROM knowledge_operations o WHERE o.operation=%s AND j.note_id=o.note_id
            AND j.path=o.path AND j.bookmark AND j.notified AND j.previous IS NULL
            AND encode(sha256(convert_to(j.content,'UTF8')),'hex')=o.before_hash""",
            (updated.decode(), operation),
        )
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
        """SELECT content,observed,pending,blocked,origins,source_stamp FROM knowledge_notes
                    WHERE bot_id=%s AND owner_id=%s AND note_id=%s""",
        key,
    ).fetchone()
    current = labels(doc)
    digest = content(doc)
    state = State(*row) if row else State(digest, current, not baseline)
    interrupted = db.execute(
        """SELECT operation,before_hash,after_hash,batch,choice_scope,added,removed FROM knowledge_operations
        WHERE bot_id=%s AND owner_id=%s AND note_id=%s AND status='pending'""",
        key,
    ).fetchone()
    if interrupted:
        operation, before, after, batch, choice_scope, added, removed = interrupted
        db.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (str(doc.id),)
        )
        published = read_document(session.vault, doc.path)
        if sha256(bytes(doc.path) + b"\0" + published).hexdigest() != doc.version:
            raise ValueError("Stale recovery snapshot")
        version = sha256(published).hexdigest()
        if version == after:
            if choice_scope == doc.private:
                personal_rules.remember(
                    db, session, doc, state.observed, current, batch
                )
            state.update(current, operation)
            complete(db, session, operation, doc, published)
            state.pending = False
        elif version == before:
            db.execute(
                "UPDATE knowledge_operations SET status='skipped' WHERE operation=%s",
                (operation,),
            )
        else:
            # Replay the intended delta in memory, then treat any divergence
            # as an owner edit. Surviving additions need confirmation to undo.
            expected = difference(state.observed, removed)
            for key, values in added.items():
                expected.setdefault(key, []).extend(values)
            state.update(expected, operation)
            state.pending = False
            db.execute(
                "UPDATE knowledge_operations SET status='uncertain' WHERE operation=%s",
                (operation,),
            )
    if state.observed != current:
        if not interrupted:
            personal_rules.remember(db, session, doc, state.observed, current)
        state.update(current)
    if state.content != digest:
        state.content = digest
        state.pending = True
    if baseline or uncertain(db, session, doc.id):
        state.pending = False
    if (
        not row
        or (
            state.content,
            state.observed,
            state.pending,
            state.blocked,
            state.origins,
            state.source_stamp,
        )
        != row
        or interrupted
    ):
        state.save(db, session, doc.id)
    return state


def uncertain(db: Connection, session: TaskSession, identifier: UUID) -> bool:
    return bool(
        db.execute(
            """SELECT 1 FROM knowledge_operations WHERE bot_id=%s AND owner_id=%s
           AND note_id=%s AND status='uncertain'""",
            (*session[2:], identifier),
        ).fetchone()
    )


def apply(
    db: Connection,
    session: TaskSession,
    doc: Document,
    state: State,
    target: Labels,
    reason: str,
    *,
    manual: bool = False,
    source: Document | None = None,
    batch: UUID | None = None,
    examples: set[UUID] | None = None,
    withdrawal: bool = False,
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
        (bot_id,owner_id,note_id,operation,path,before_hash,after_hash,added,removed,reason,manual,inherited_from,batch,choice_scope)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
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
            source.id if source and not manual else None,
            batch,
            doc.private if manual and not withdrawal else None,
        ),
    )
    db.commit()
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (str(doc.id),))

    def authorized() -> bool:
        if doc.kind == "task":
            current = head(db, (*session[2:], doc.id))
            if (
                not current
                or current.conflict
                or current.path != str(doc.path)
                or current.version != sha256(raw).hexdigest()
            ):
                return False
        # A retry cannot start between the final state check and publication.
        db.execute(
            "SELECT note_id FROM article_jobs WHERE note_id=ANY(%s) ORDER BY note_id FOR SHARE",
            ([doc.id, *doc.sources],),
        )
        if waiting_sources(db, session).intersection((doc.id, *doc.sources)):
            return False
        live = scan(db, session).documents
        linked = reading_source(doc, live)
        if linked:
            if source and linked != source:
                return False
            if state.source_stamp != source_stamp(session, doc, linked):
                return False
            if (
                linked.private
                and not protected(session, doc)
                and any(difference(target, state.observed).values())
            ):
                return False
        return (
            settings(db, session).enabled
            and privacy_mode(db, *session[2:])[0] == mode
            and live.get(doc.id) == doc
            and personal_rules.accessible(live, doc.private, examples or set())
        )

    replace_document(session.vault, doc.path, raw, updated, authorize=authorized)
    if manual and not withdrawal:
        personal_rules.remember(db, session, doc, state.observed, target, batch)
    state.update(target, operation)
    state.save(db, session, doc.id)
    complete(db, session, operation, doc, updated)
    return operation


def suggest(
    db: Connection,
    session: TaskSession,
    doc: Document,
    field: str,
    value: str,
    reason: str,
    examples: list[UUID] | None = None,
    decisions: list[UUID] | None = None,
    *,
    ai_job: UUID | None = None,
) -> None:
    if field in mentions.KINDS and not mentions.grounded(text(doc), value):
        return
    db.execute(
        """INSERT INTO knowledge_suggestions
              (bot_id,owner_id,note_id,content,private,field,value,reason,examples,decisions,ai_job)
              VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
        (
            *session[2:],
            doc.id,
            content(doc),
            doc.private,
            field,
            value,
            reason,
            examples or [],
            decisions,
            ai_job,
        ),
    )


def inherited_categories(
    db: Connection, session: TaskSession, identifier: UUID
) -> set[str]:
    return {
        value
        for (value,) in db.execute(
            """SELECT c.key FROM knowledge_notes n
            CROSS JOIN LATERAL jsonb_each_text(n.origins->'categories') c
            JOIN knowledge_operations o ON o.operation=c.value::uuid
            WHERE n.bot_id=%s AND n.owner_id=%s AND n.note_id=%s
            AND o.status='applied' AND o.inherited_from IS NOT NULL""",
            (*session[2:], identifier),
        )
    }


def inherit(
    db: Connection,
    session: TaskSession,
    doc: Document,
    state: State,
    vocabulary: Labels,
    source: Document,
) -> UUID | None:
    state.source_stamp = source_stamp(session, doc, source)
    categories = state.observed["categories"].copy()
    restricted = source.private and not protected(session, doc)
    source_categories = [] if restricted else labels(source)["categories"]
    inherited = inherited_categories(db, session, doc.id)
    disputed = [
        value
        for value in categories
        if value in inherited and value not in source_categories
    ]
    db.execute(
        """DELETE FROM knowledge_suggestions WHERE bot_id=%s AND owner_id=%s AND note_id=%s
           AND field IN ('categories','remove:categories') AND status='pending'""",
        (*session[2:], doc.id),
    )
    for value in disputed:
        suggest(
            db,
            session,
            doc,
            "remove:categories",
            value,
            "Источник стал приватным"
            if restricted
            else "Категория удалена из источника",
        )
    if not restricted:
        excluded = set(map(normalized, categories)) | set(
            state.blocked.get("categories", [])
        )
        for value in source_categories:
            if value in vocabulary["categories"] and normalized(value) not in excluded:
                if disputed:
                    suggest(
                        db,
                        session,
                        doc,
                        "categories",
                        value,
                        "Категории источника изменились",
                    )
                else:
                    categories.append(value)
                excluded.add(normalized(value))
    target = {**state.observed, "categories": categories}
    operation = apply(
        db, session, doc, state, target, "Категории источника", source=source
    )
    state.pending = False
    state.save(db, session, doc.id)
    return operation


def classify(
    db: Connection,
    session: TaskSession,
    doc: Document,
    state: State,
    vocabulary: Labels,
    *,
    propose_only: bool = False,
) -> UUID | None:
    if doc.kind == "task" and "source_id" in doc.fields:
        if propose_only:
            return None
        source = reading_source(doc, scan(db, session).documents)
        assert source is not None
        return inherit(db, session, doc, state, vocabulary, source)
    material = text(doc)
    for key, value, mention_reason in mentions.proposals(material):
        if normalized(value) not in map(normalized, state.observed[key]):
            suggest(db, session, doc, key, value, mention_reason)
    if doc.kind == "project":
        state.pending = False
        state.save(db, session, doc.id)
        return None
    body = normalized(matching_text(material))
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
    rules = personal_rules.matching(db, session, doc, body, vocabulary)
    examples: set[UUID] = set()
    reason = "Совпало со словарём"
    target = state.observed.copy()
    for key, values in (("categories", categories), ("tags", tags)):
        current = state.observed[key]
        excluded = set(map(normalized, current)) | set(state.blocked.get(key, []))
        if key == "tags":
            excluded = dictionary_tags.excluded(list(excluded))
        target[key] = current.copy()
        for saved in rules:
            rule = saved.rule
            if rule.field == key and normalized(rule.value) not in excluded:
                conflicts = [
                    s
                    for s in rules
                    if s.rule.field == key
                    and s.rule.value != rule.value
                    and (
                        normalized(s.rule.term) == normalized(rule.term)
                        or normalized(s.rule.value.split("/")[-1])
                        == normalized(rule.value.split("/")[-1])
                    )
                ]
                if conflicts:
                    suggest(
                        db,
                        session,
                        doc,
                        key,
                        rule.value,
                        "Конфликт правил",
                        [i for s in [saved, *conflicts] for i in s.examples],
                    )
                    excluded.add(normalized(rule.value))
                    continue
                target[key].append(rule.value)
                excluded.add(normalized(rule.value))
                reason = "Совпало с правилом " + rule.term
                examples.update(saved.examples)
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
    for value in set(
        re.findall(r"(?<![\w#])#(\.?[\w-]{1,80}(?:\+\+|#)?)(?![\w+#-])", material)
    ):
        if len(value) <= 80 and normalized(value) not in known:
            suggest(db, session, doc, "tags", value, "Новый тег в тексте")
    if propose_only:
        for key, additions in difference(target, state.observed).items():
            for value in additions:
                suggest(db, session, doc, key, value, reason, list(examples))
        return None
    operation = apply(db, session, doc, state, target, reason, examples=examples)
    state.pending = False
    state.save(db, session, doc.id)
    db.execute(
        """UPDATE knowledge_notes n SET example_revision=s.revision,example_scope=%s
        FROM knowledge_settings s WHERE n.bot_id=%s AND n.owner_id=%s AND n.note_id=%s
        AND s.bot_id=n.bot_id AND s.owner_id=n.owner_id AND s.enabled
        AND EXISTS(SELECT FROM knowledge_choices c WHERE c.bot_id=n.bot_id
                   AND c.owner_id=n.owner_id AND c.positive AND c.private=%s)""",
        (doc.private, *session[2:], doc.id, doc.private),
    )
    return operation


def waiting_sources(db: Connection, session: TaskSession) -> set[UUID]:
    return {
        identifier
        for row in db.execute(
            """SELECT note_id,source_id,plan,article_plan FROM telegram_captures LEFT JOIN article_jobs USING(note_id)
            WHERE bot_id=%s AND chat_id=%s AND (NOT answered OR NOT notified OR partial
            OR EXISTS (SELECT FROM source_revisions r WHERE r.note_id=telegram_captures.note_id
            AND r.state IN ('publishing','resume')))""",
            session[2:],
        )
        for identifier in capture_ids(*row)
    }


def process(session: TaskSession, ai: AI | None = None) -> None:
    from second_brain import knowledge_ai, personal_examples

    candidates = []

    with psycopg.connect(session.database) as db:
        if not settings(db, session).enabled:
            return
        lock(db, session)
        config = settings(db, session)
        if not config.enabled:
            return
        snapshot = scan(db, session)
        waiting = waiting_sources(db, session)
        archive = imported(db, session)
        if archive:
            close_archive(db, session, snapshot.documents)
            db.commit()
        verified = {
            identifier: (digest, values, stamp)
            for identifier, digest, values, stamp in db.execute(
                """SELECT note_id,content,observed,source_stamp FROM knowledge_notes n
            WHERE bot_id=%s AND owner_id=%s AND NOT pending AND NOT EXISTS
                (SELECT 1 FROM knowledge_operations o WHERE o.note_id=n.note_id AND o.status='pending')
            """,
                session[2:],
            )
        }
        # Classify sources first so a new reading task can inherit in the same pass.
        refreshed = False
        for doc in sorted(snapshot.documents.values(), key=lambda d: d.kind == "task"):
            if (
                not eligible(doc, projects=True)
                or doc.id in waiting
                or waiting.intersection(doc.sources)
            ):
                continue
            try:
                if doc.kind == "task" and "source_id" in doc.fields and not refreshed:
                    snapshot = scan(db, session, snapshot)
                    refreshed = True
                source = reading_source(doc, snapshot.documents)
                stamp = source_stamp(session, doc, source) if source else None
                if verified.get(doc.id) == (content(doc), labels(doc), stamp):
                    continue
                historical = archive.get(doc.id) == content(doc)
                state = observe(db, session, doc, baseline=historical)
                if historical:
                    state.source_stamp = stamp
                    state.save(db, session, doc.id)
                elif (
                    source
                    and (state.pending or state.source_stamp != stamp)
                    and not uncertain(db, session, doc.id)
                ):
                    inherit(db, session, doc, state, config.vocabulary, source)
                elif state.pending:
                    classify(db, session, doc, state, config.vocabulary)
                    if ai and not (
                        doc.private
                        or doc.kind in {"task", "project"}
                        or any(state.blocked.values())
                        or any(state.observed.values())
                    ):
                        candidates.append(doc)
                db.commit()
            except INVALID:
                db.rollback()
    personal_examples.process(session)
    if ai and candidates:
        knowledge_ai.queue(ai, candidates, config)


def undo(
    db: Connection, session: TaskSession, doc: Document, state: State, operation: UUID
) -> UUID | None:
    target = {
        key: [v for v in values if state.origins.get(key, {}).get(v) != str(operation)]
        for key, values in state.observed.items()
    }
    return apply(
        db, session, doc, state, target, "Отмена разметки", manual=True, withdrawal=True
    )
