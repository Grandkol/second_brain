"""Review a fixed set of suggestions through message-bound Telegram actions."""

import re
from dataclasses import asdict, dataclass, field
from typing import Any, NamedTuple
from uuid import UUID, uuid4

import psycopg
from aiogram.types import Message
from psycopg.types.json import Jsonb

from second_brain import knowledge, mentions, personal_rules
from second_brain.knowledge_chat import REVIEW_PROMPT, STALE, View
from second_brain.notes import private_reply
from second_brain.privacy import privacy_mode
from second_brain.search_documents import Document, scan
from second_brain.task_versions import Connection, TaskSession

PAGE_SIZE = 8


class Key(NamedTuple):
    private: bool
    field: str
    value: str


class Candidate(NamedTuple):
    doc: Document
    reason: str
    spellings: list[str]
    examples: list[UUID]
    source: Document | None

    @property
    def version(self) -> str:
        return self.doc.version + (self.source.version if self.source else "")


type Groups = dict[Key, dict[str, Candidate]]


def groups(db: Connection, session: TaskSession) -> Groups:
    rows = db.execute(
        """SELECT note_id,s.content,private,field,value,reason,n.source_stamp,s.ai_job,n.blocked,s.examples,s.decisions FROM knowledge_suggestions s
           LEFT JOIN knowledge_notes n USING(bot_id,owner_id,note_id)
           WHERE bot_id=%s AND owner_id=%s AND status='pending' ORDER BY value""",
        session[2:],
    ).fetchall()
    if not rows:
        return {}
    docs = scan(db, session).documents
    knowledge.close_archive(db, session, docs)
    result: Groups = {}
    config = knowledge.settings(db, session)
    confirmed = {}
    if any(row[-1] for row in rows):
        confirmed = {
            (c.doc.id, c.field, c.value): c.decision
            for c in personal_rules.choices(db, session, config.vocabulary, docs)
            if c.positive
        }
    for (
        identifier,
        digest,
        private,
        prop,
        value,
        reason,
        stamp,
        ai_job,
        blocked,
        examples,
        decisions,
    ) in rows:
        if ai_job:
            if prop not in mentions.KINDS and value not in config.vocabulary.get(
                prop, []
            ):
                continue
            excluded = blocked.get(prop, []) if blocked else []
            if knowledge.normalized(value) in (
                config.tags.excluded(excluded) if prop == "tags" else excluded
            ):
                continue
        if (
            decisions
            and [confirmed.get((i, prop, value)) for i in examples] != decisions
        ):
            continue
        doc = docs.get(identifier)
        if (
            doc
            and doc.private == private
            and knowledge.eligible(doc, projects=prop in mentions.KINDS)
            and knowledge.content(doc) == digest
            and personal_rules.accessible(docs, private, examples)
        ):
            if prop in mentions.KINDS and not mentions.grounded(
                knowledge.text(doc), value
            ):
                continue
            try:
                source = knowledge.reading_source(doc, docs)
                if source:
                    if knowledge.source_stamp(session, doc, source) != stamp:
                        continue
                    if prop == "categories" and (
                        value not in knowledge.labels(source)["categories"]
                        or value not in config.vocabulary["categories"]
                        or knowledge.normalized(value) in blocked.get("categories", [])
                        or source.private
                        and not knowledge.protected(session, doc)
                    ):
                        continue
                if stamp and not source:
                    continue
                if prop == "remove:categories" and (
                    not source
                    or value not in knowledge.inherited_categories(db, session, doc.id)
                    or value not in knowledge.labels(doc)["categories"]
                    or (
                        value in knowledge.labels(source)["categories"]
                        and (not source.private or knowledge.protected(session, doc))
                    )
                ):
                    continue
            except knowledge.INVALID:
                continue
            name = knowledge.normalized(value)
            if prop in knowledge.FIELDS or prop == "remove:categories":
                try:
                    current = knowledge.labels(doc)[prop.removeprefix("remove:")]
                except ValueError:
                    continue
                if (name in map(knowledge.normalized, current)) != prop.startswith(
                    "remove:"
                ):
                    continue
            members = result.setdefault(Key(private, prop, name), {})
            members.setdefault(
                str(doc.id), Candidate(doc, reason, [], examples, source)
            ).spellings.append(value)
    return result


def count(session: TaskSession) -> int:
    # A busy classifier must not delay the morning digest or task reminders.
    with psycopg.connect(session.database) as db:
        return (
            len(groups(db, session)) + len(personal_rules.proposals(db, session))
            if knowledge.settings(db, session).enabled
            else 0
        )


@dataclass
class Review:
    key: Key
    versions: dict[str, str]
    mode: bool
    value: str
    start: int = 0
    excluded: list[str] = field(default_factory=list)
    batch: str = field(default_factory=lambda: str(uuid4()))

    def can_expand(self, config: knowledge.Settings) -> bool:
        return (
            not self.key.private
            and not self.mode
            and self.key.field in config.vocabulary
            and (self.key.field != "tags" or not config.tags.options(self.value))
            and knowledge.normalized(self.value)
            not in map(knowledge.normalized, config.vocabulary[self.key.field])
        )

    def alias(
        self, config: knowledge.Settings, candidates: dict[str, Candidate]
    ) -> str:
        if (
            self.key.private
            or self.mode
            or self.key.field != "tags"
            or self.value not in config.vocabulary["tags"]
            or config.tags.options(self.key.value)
        ):
            return ""
        for identifier, version in self.versions.items():
            item = candidates.get(identifier)
            if item and item.version == version and identifier not in self.excluded:
                return item.spellings[0]
        return ""

    def save(self, db: Connection, session: TaskSession) -> dict[str, str]:
        token = uuid4()
        db.execute(
            """INSERT INTO knowledge_actions(bot_id,owner_id,token,command,payload)
            VALUES(%s,%s,%s,'review',%s)""",
            (
                *session[2:],
                token,
                Jsonb(asdict(self) | {"versions": list(self.versions.items())}),
            ),
        )
        return {
            "review": str(token),
            "rev": str(knowledge.settings(db, session).revision),
        }

    def show(
        self, db: Connection, session: TaskSession, candidates: dict[str, Candidate]
    ) -> View:
        payload = self.save(db, session)
        total = len(self.versions)
        label = {
            "tags": "добавить тег",
            "categories": "добавить категорию",
            "remove:categories": "убрать категорию",
        }.get(self.key.field, "добавить упоминание")
        if self.key.field in mentions.KINDS:
            label += " · " + mentions.KINDS[self.key.field]
        view = View(
            ("🔒 " if self.key.private else "")
            + f"Предложения · {label} «{self.value}»\n"
            f"Выбрано {total - len(self.excluded)} из {total}\n"
        )
        if self.key.field in mentions.KINDS:
            view.text += "Для тёзок уточните имя в скобках через «Изменить».\n"
        end = self.start + PAGE_SIZE
        for i, (identifier, version) in enumerate(
            list(self.versions.items())[self.start : end], self.start + 1
        ):
            item = candidates.get(identifier)
            if not item or item.version != version:
                view.text += f"\n{i}. Версия недоступна"
                continue
            excluded = identifier in self.excluded
            view.text += f"\n{i}. {item.doc.title[:85]} · {item.reason[:80]}" + (
                " · исключено" if excluded else ""
            )
            view.button(
                db,
                session,
                f"Вернуть {i}" if excluded else f"Исключить {i}",
                "exclude",
                item=identifier,
                **payload,
            )
        if self.start:
            view.button(
                db,
                session,
                "Предыдущие записи",
                "page",
                start=self.start - PAGE_SIZE,
                **payload,
            )
        if end < total:
            view.button(db, session, "Ещё записи", "page", start=end, **payload)
        elif total > len(self.excluded):
            view.text += "\n\n«Принять» изменит только выбранные записи."
            view.button(db, session, "Принять", "apply", **payload)
            if self.key.field != "remove:categories":
                view.button(db, session, "Изменить", "edit", **payload)
            view.button(db, session, "Отклонить", "reject", **payload)
            config = knowledge.settings(db, session)
            if alias := self.alias(config, candidates):
                view.text += f" Синоним «{alias}» для «{self.value}» расширит поиск без изменения файлов."
                view.button(db, session, "Добавить синоним", "alias", **payload)
            if self.can_expand(config):
                view.text += " Добавление в словарь действует на будущие совпадения и не меняет эти файлы."
                view.button(db, session, "Добавить в словарь", "expand", **payload)
        view.button(db, session, "Далее", "next", **payload)
        return view


def open_queue(db: Connection, session: TaskSession, after: Key | None = None) -> View:
    if not knowledge.settings(db, session).enabled:
        return View("Предложения недоступны. Проверьте /settings.")
    queue = groups(db, session)
    rules = {
        Key(r.private, "rule", str(r)): (r, docs)
        for r, docs in personal_rules.proposals(db, session).items()
    }
    keys = [*queue, *rules]
    if not keys:
        return View("Предложений пока нет.")
    if after and keys == [after]:
        return View("Предложение отложено. Вернуться можно через /review.")
    key = min((k for k in keys if after is None or k > after), default=min(keys))
    if key in rules:
        rule, examples = rules[key]
        view = View(
            rule.describe()
            + "\nПримеры\n"
            + "\n".join(d.title[:80] for d in examples[:3])
        )
        view.text += "\nТолько для будущих решений."
        payload = {
            "rev": str(knowledge.settings(db, session).revision),
            "rule": list(rule),
            "mode": privacy_mode(db, *session[2:])[0],
            "examples": {str(doc.id): doc.version for doc in examples},
        }
        view.button(db, session, "Принять", "approve", **payload)
        view.button(db, session, "Отклонить", "reject", **payload)
        view.button(db, session, "Далее", "next", **payload)
        return view
    items = sorted(queue[key].items(), key=lambda pair: str(pair[1].doc.path))
    review = Review(
        key,
        {i: item.version for i, item in items},
        privacy_mode(db, *session[2:])[0],
        items[0][1].spellings[0],
    )
    if key.field == "tags":
        options = knowledge.settings(db, session).tags.options(review.value)
        if len(options) == 1:
            review.value = options[0]
    return review.show(db, session, queue[key])


def rule_action(
    db: Connection, session: TaskSession, command: str, payload: dict[str, Any]
) -> View:
    rule = personal_rules.Rule(*payload["rule"])
    if (
        payload["mode"] != privacy_mode(db, *session[2:])[0]
        or not knowledge.settings(db, session).enabled
    ):
        return View(STALE)
    if command == "next":
        return open_queue(db, session, Key(rule.private, "rule", str(rule)))
    examples = personal_rules.proposals(db, session).get(rule)
    if not examples or payload["examples"] != {
        str(doc.id): doc.version for doc in examples
    }:
        return View(STALE)
    status = "active" if command == "approve" else "rejected"
    db.execute(
        """INSERT INTO knowledge_rules VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            *session[2:],
            uuid4(),
            uuid4(),
            Jsonb(rule),
            Jsonb(rule),
            [doc.id for doc in examples],
            status,
        ),
    )
    if status == "rejected":
        return View("Предложение правила отклонено.")
    return View("Принято. Правило действует только на будущие решения.")


def action(
    db: Connection,
    session: TaskSession,
    command: str,
    payload: dict[str, Any],
    data: str | Message,
) -> View:
    row = db.execute(
        """DELETE FROM knowledge_actions WHERE bot_id=%s AND owner_id=%s
                         AND command='review' AND token=%s RETURNING payload""",
        (*session[2:], UUID(payload["review"])),
    ).fetchone()
    if not row or not knowledge.settings(db, session).enabled:
        return View(STALE)
    review = Review(**row[0])
    review.key = Key(*review.key)
    review.versions = dict(review.versions)
    if review.mode != privacy_mode(db, *session[2:])[0]:
        return View(STALE)
    if command == "next":
        return open_queue(db, session, review.key)
    if command == "undo":
        return undo(db, session, review)
    candidates = groups(db, session).get(review.key, {})
    if not candidates:
        return View(STALE)
    if not any(
        i in candidates and candidates[i].version == version
        for i, version in review.versions.items()
    ):
        return View(STALE)
    if command == "page":
        review.start = payload["start"]
        return review.show(db, session, candidates)
    if command == "edit":
        prefix = "🔒 " if review.key.private else ""
        view = View(prefix + REVIEW_PROMPT + "\n" + review.value)
        if review.key.field == "tags" and not review.key.private and not review.mode:
            view.text += "\nУкажите известный тег, чтобы предложить синоним."
        view.button(db, session, "", "reply", **review.save(db, session))
        return view
    if isinstance(data, Message):
        if private_reply(db, session, data) and not review.key.private:
            return View("🔒 Нельзя внести закрытую правку в открытую запись.")
        try:
            review.value = edit(review.key, data.text or "")
            if review.key.field == "tags":
                options = knowledge.settings(db, session).tags.options(review.value)
                if len(options) > 1:
                    return View(
                        "Укажите основной тег вместо неоднозначного синонима. Вернитесь в /review."
                    )
                review.value = options[0] if options else review.value.replace(" ", "-")
        except ValueError:
            if review.key.field in mentions.KINDS:
                return View(
                    "Сохраните исходное упоминание и добавьте уточнение в скобках. До 80 знаков. Вернитесь в /review."
                )
            return View("Укажите одно значение до 80 знаков. Вернитесь в /review.")
        return review.show(db, session, candidates)
    if command in ("expand", "alias"):
        config = knowledge.settings(db, session)
        if command == "alias":
            alias = review.alias(config, candidates)
            if not alias:
                return View(STALE)
            config.synonyms.setdefault(review.value, []).append(alias)
        elif review.can_expand(config):
            config.vocabulary[review.key.field].append(review.value)
        else:
            return View(STALE)
        knowledge.configure(db, session, config.vocabulary, True, config.synonyms)
        view = review.show(db, session, candidates)
        view.text = "Добавлено в словарь. Файлы не изменены.\n\n" + view.text
        return view
    if command == "exclude":
        identifier = payload["item"]
        if identifier in review.excluded:
            review.excluded.remove(identifier)
        else:
            review.excluded.append(identifier)
        return review.show(db, session, candidates)
    if command == "reject":
        rejected = 0
        for identifier, version in review.versions.items():
            item = candidates.get(identifier)
            if identifier not in review.excluded and item and item.version == version:
                resolve(db, session, review.key, item, "rejected")
                rejected += 1
        return View(
            f"Отклонено {rejected}. Файлы не изменены. Другие предложения в /review."
        )
    if command == "apply":
        return apply(db, session, review, candidates)
    return View(STALE)


def edit(key: Key, text: str) -> str:
    prop = key.field
    if prop in mentions.KINDS:
        value = " ".join(text.split())
        if len(value) > 80 or not re.fullmatch(
            re.escape(key.value) + r"(?: \([^()]+\))?", knowledge.normalized(value)
        ):
            raise ValueError("Invalid mention")
        return value
    if prop == "tags":
        text = "#" + text.strip().removeprefix("#")
    values = knowledge.parse(text)
    if sum(map(len, values.values())) != 1 or not values[prop]:
        raise ValueError("Invalid suggestion")
    return values[prop][0]


def resolve(
    db: Connection, session: TaskSession, key: Key, item: Candidate, status: str
) -> None:
    db.execute(
        """UPDATE knowledge_suggestions SET status=%s WHERE bot_id=%s AND owner_id=%s
                AND note_id=%s AND content=%s AND private=%s AND field=%s AND value=ANY(%s)""",
        (
            status,
            *session[2:],
            item.doc.id,
            knowledge.content(item.doc),
            key.private,
            key.field,
            item.spellings,
        ),
    )


def assign(
    db: Connection,
    session: TaskSession,
    review: Review,
    item: Candidate,
) -> bool:
    doc = item.doc
    prop, value = review.key.field.removeprefix("remove:"), review.value
    state = knowledge.observe(db, session, doc)
    current = state.observed[prop]
    if review.key.field == "remove:categories":
        inherited = knowledge.inherited_categories(db, session, doc.id)
        updated = [v for v in current if v not in item.spellings or v not in inherited]
        if updated == current:
            return False
    elif knowledge.normalized(value) in map(knowledge.normalized, current):
        return False
    else:
        updated = [*current, value]
    target = state.observed | {prop: updated}
    knowledge.apply(
        db,
        session,
        doc,
        state,
        target,
        "Принято предложение",
        manual=True,
        batch=UUID(review.batch),
        examples=set(item.examples),
        source=item.source,
    )
    return True


def published(
    db: Connection, session: TaskSession, review: Review, identifier: UUID
) -> bool:
    """A failed directory sync can still leave the intended bytes in the Vault."""
    db.rollback()
    doc = scan(db, session).documents.get(identifier)
    if (
        not doc
        or doc.private != review.key.private
        or not knowledge.eligible(doc, projects=review.key.field in mentions.KINDS)
    ):
        return False
    try:
        knowledge.observe(db, session, doc)
    except knowledge.INVALID:
        db.rollback()
        return False
    return bool(
        db.execute(
            """SELECT 1 FROM knowledge_operations WHERE bot_id=%s AND owner_id=%s
        AND note_id=%s AND batch=%s AND status='applied'""",
            (*session[2:], identifier, UUID(review.batch)),
        ).fetchone()
    )


def apply(
    db: Connection,
    session: TaskSession,
    review: Review,
    candidates: dict[str, Candidate],
) -> View:
    skipped = disputed = 0
    failed = {}
    for identifier, version in review.versions.items():
        if identifier in review.excluded:
            continue
        item = candidates.get(identifier)
        if (
            not item
            or item.version != version
            or privacy_mode(db, *session[2:])[0] != review.mode
        ):
            disputed += 1
            continue
        try:
            if not assign(db, session, review, item):
                skipped += 1
        except knowledge.INVALID:
            if not published(db, session, review, item.doc.id):
                failed[identifier] = version
                continue
        corrected = knowledge.normalized(review.value) != review.key.value
        resolve(db, session, review.key, item, "corrected" if corrected else "accepted")
        db.commit()
    changed = len(operations(db, session, review))
    view = View(
        f"Изменено {changed} · Пропущено {skipped} · Исключено {len(review.excluded)}\n"
        f"Спорных {disputed} (изменилась версия или доступ) · Ошибок {len(failed)}"
    )
    can_undo = changed and review.key.field != "remove:categories"
    if can_undo or failed:
        review.versions = failed
        payload = review.save(db, session)
        if can_undo:
            view.button(db, session, "Отменить разметку", "undo", **payload)
        if failed:
            view.button(db, session, "Повторить", "apply", **payload)
    return view


def operations(
    db: Connection, session: TaskSession, review: Review
) -> list[tuple[UUID, UUID]]:
    return db.execute(
        """SELECT note_id,operation FROM knowledge_operations
        WHERE bot_id=%s AND owner_id=%s AND batch=%s AND status='applied'""",
        (*session[2:], UUID(review.batch)),
    ).fetchall()


def undo(db: Connection, session: TaskSession, review: Review) -> View:
    rows = operations(db, session, review)
    docs = scan(db, session).documents
    undone = 0
    for identifier, operation in rows:
        doc = docs.get(identifier)
        if (
            doc
            and doc.private == review.key.private
            and knowledge.eligible(doc, projects=review.key.field in mentions.KINDS)
            and privacy_mode(db, *session[2:])[0] == review.mode
        ):
            try:
                state = knowledge.observe(db, session, doc)
                if knowledge.undo(db, session, doc, state, operation):
                    undone += 1
                db.commit()
            except knowledge.INVALID:
                db.rollback()
    return View(f"Отменено {undone} · Пропущено {len(rows) - undone}")
