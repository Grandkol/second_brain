"""Owner choices and local rules within a single privacy scope."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import NamedTuple
from uuid import UUID, uuid4

from second_brain import knowledge
from second_brain.search_documents import Document, scan
from second_brain.task_versions import Connection, TaskSession


def initialize(db: Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_choices (
            bot_id bigint, owner_id bigint, note_id uuid, field text, value text,
            private boolean NOT NULL, content text NOT NULL, decision uuid NOT NULL,
            positive boolean NOT NULL,
            PRIMARY KEY(bot_id,owner_id,note_id,field,value)
        );
        CREATE TABLE IF NOT EXISTS knowledge_rules (
            bot_id bigint, owner_id bigint, identifier uuid PRIMARY KEY,
            revision uuid NOT NULL, definition jsonb NOT NULL, initial jsonb NOT NULL,
            examples uuid[] NOT NULL, status text NOT NULL
        )
    """)


def remember(
    db: Connection,
    session: TaskSession,
    doc: Document,
    before: knowledge.Labels,
    after: knowledge.Labels,
    batch: UUID | None = None,
) -> None:
    decision = batch or uuid4()
    for field in ("categories", "tags"):
        old = set(map(knowledge.normalized, before[field]))
        new = set(map(knowledge.normalized, after[field]))
        for value in old ^ new:
            if not 0 < len(value) <= 80:
                continue
            db.execute(
                """
                INSERT INTO knowledge_choices VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT(bot_id,owner_id,note_id,field,value)
                DO UPDATE SET private=excluded.private,content=excluded.content,
                    decision=excluded.decision,positive=excluded.positive
            """,
                (
                    *session[2:],
                    doc.id,
                    field,
                    value,
                    doc.private,
                    knowledge.content(doc),
                    decision,
                    value in new,
                ),
            )


class Rule(NamedTuple):
    private: bool
    term: str
    field: str
    value: str

    def describe(self) -> str:
        scope = "🔒 Закрытые материалы" if self.private else "Обычные материалы"
        label = "категорию" if self.field == "categories" else "тег"
        return f"Правило · {scope}\nПри упоминании «{self.term}» добавить {label} «{self.value}»."


class Choice(NamedTuple):
    doc: Document
    field: str
    value: str
    decision: UUID
    positive: bool


def choices(
    db: Connection,
    session: TaskSession,
    vocabulary: knowledge.Labels,
    docs: dict[UUID, Document] | None = None,
) -> list[Choice]:
    rows = db.execute(
        """
        SELECT note_id,private,content,field,value,decision,positive FROM knowledge_choices
        WHERE bot_id=%s AND owner_id=%s ORDER BY note_id
    """,
        session[2:],
    ).fetchall()
    if not rows:
        return []
    if docs is None:
        docs = scan(db, session).documents
    approved = {
        (k, knowledge.normalized(v)): v
        for k in ("categories", "tags")
        for v in vocabulary[k]
    }
    result = []
    for identifier, private, digest, field, name, decision, positive in rows:
        doc = docs.get(identifier)
        value = approved.get((field, name))
        if (
            not doc
            or doc.private != private
            or not value
            or not knowledge.eligible(doc)
            or knowledge.content(doc) != digest
        ):
            continue
        try:
            current = knowledge.labels(doc)[field]
        except ValueError:
            continue
        if positive == (name in map(knowledge.normalized, current)):
            result.append(Choice(doc, field, value, decision, positive))
    return result


def term_for(doc: Document, vocabulary: knowledge.Labels) -> str | None:
    text = re.sub(r"https?://\S+|!\[\[.*?\]\]|`[^`]*`", " ", knowledge.text(doc))
    body = knowledge.normalized(text)
    tags = [t for t in vocabulary["tags"] if knowledge.matches(body, t)]
    if tags:
        return tags[0] if len(tags) == 1 else None
    names = set(re.findall(r"(?<![\w.+])([A-ZА-ЯЁ][\w-]{2,79})(?![\w+#])", text))
    return names.pop() if len(names) == 1 else None


def proposals(db: Connection, session: TaskSession) -> dict[Rule, list[Document]]:
    vocabulary = knowledge.settings(db, session).vocabulary
    evidence: dict[Rule, dict[UUID, Document]] = defaultdict(dict)
    alternatives: dict[tuple[bool, str, str], set[str]] = defaultdict(set)
    opposed = set()
    for choice in choices(db, session, vocabulary):
        term = term_for(choice.doc, vocabulary)
        if not term or knowledge.normalized(term) == knowledge.normalized(choice.value):
            continue
        rule = Rule(choice.doc.private, term, choice.field, choice.value)
        if choice.positive:
            evidence[rule].setdefault(choice.decision, choice.doc)
            alternatives[rule.private, rule.term, rule.field].add(rule.value)
        else:
            opposed.add(rule)
    for item in saved(db, session):
        if item.status in {"active", "disabled"} or all(
            doc.id in item.examples for doc in evidence.get(item.initial, {}).values()
        ):
            opposed.update((item.initial, item.rule))
    return {
        r: list(docs.values())
        for r, docs in evidence.items()
        if len(docs) >= 3
        and r not in opposed
        and len(alternatives[r.private, r.term, r.field]) == 1
    }


class Saved(NamedTuple):
    identifier: UUID
    revision: UUID
    rule: Rule
    initial: Rule
    examples: list[UUID]
    status: str


def saved(db: Connection, session: TaskSession) -> list[Saved]:
    return [
        Saved(identifier, revision, Rule(*definition), Rule(*initial), examples, status)
        for identifier, revision, definition, initial, examples, status in db.execute(
            """
        SELECT identifier,revision,definition,initial,examples,status FROM knowledge_rules
        WHERE bot_id=%s AND owner_id=%s ORDER BY identifier
    """,
            session[2:],
        )
    ]


def accessible(
    docs: dict[UUID, Document], private: bool, examples: set[UUID] | list[UUID]
) -> bool:
    return all(
        i in docs and docs[i].private == private and knowledge.eligible(docs[i])
        for i in examples
    )


def matching(
    db: Connection,
    session: TaskSession,
    doc: Document,
    body: str,
    vocabulary: knowledge.Labels,
) -> list[Saved]:
    rules = [
        s
        for s in saved(db, session)
        if s.status == "active"
        and s.rule.private == doc.private
        and s.rule.value in vocabulary[s.rule.field]
        and knowledge.matches(body, s.rule.term)
    ]
    if not rules:
        return []
    docs = scan(db, session).documents
    return [s for s in rules if accessible(docs, doc.private, s.examples)]
