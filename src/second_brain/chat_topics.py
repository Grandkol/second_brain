"""Resolve a discussion by reply, named project, pinned topic or recent activity."""

import re
from datetime import datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from second_brain import (
    chat_archive,
    chat_decisions,
    chat_history,
    chat_sources,
    graph,
    knowledge,
)
from second_brain.ai import AI
from second_brain.ai_provider import Object
from second_brain.chat_history import Turn
from second_brain.preferences import read_preferences
from second_brain.search_documents import Document, Passage, scan
from second_brain.task_versions import Connection

DURATIONS = {
    30: "30 минут",
    60: "1 час",
    120: "2 часа",
    -1: "До конца дня",
    -2: "Бессрочно",
}
FOLLOW = re.compile(
    r"(?i)^(?:а |подробнее|почему|объясни подробнее|что дальше|что (?:мы |я )?решил|верн[её]мся)"
)


def topic(turn: Turn) -> str:
    return str(turn.content.get("topic", turn.id))


def pin(db: Connection, ai: AI, turn: Turn, minutes: int) -> None:
    now = ai.clock()
    expires = None
    if minutes > 0:
        expires = now + timedelta(minutes=minutes)
    if minutes == -1:
        zone = ZoneInfo(read_preferences(db, *ai.owner[:2], ai.zone).zone)
        expires = datetime.combine(
            now.astimezone(zone).date() + timedelta(days=1), time(), zone
        )
    db.execute(
        """INSERT INTO chat_focus(conversation,anchor,minutes,expires) VALUES (%s,%s,%s,%s)
                  ON CONFLICT (conversation) DO UPDATE SET anchor=excluded.anchor,
                  minutes=excluded.minutes, expires=excluded.expires""",
        (turn.conversation, turn.id, minutes, expires),
    )


def pinned(db: Connection, ai: AI, turn: Turn) -> bool:
    row = db.execute(
        """SELECT coalesce(t.content->>'topic',t.id::text) FROM chat_focus f
        JOIN chat_turns t ON f.anchor=t.id WHERE f.conversation=%s AND f.minutes<>0 AND
        (f.expires IS NULL OR f.expires>%s)""",
        (turn.conversation, ai.clock()),
    ).fetchone()
    return bool(row and row[0] == topic(turn))


def project(docs: dict[UUID, Document], doc: Document, ai: AI) -> Object:
    passage = Passage("body", "", 0, len(doc.body), doc.body)
    return chat_sources.citation(docs, doc, passage, ai.zone)


def answers(
    ai: AI,
    turn: Turn,
    docs: dict[UUID, Document],
    history: dict[str, Turn],
    content: Object,
) -> None:
    key = content.get("subject", "")
    selected = docs.get(UUID(content.get("topic", str(turn.id))))
    related = [
        t
        for t in history.values()
        if t.message_id < turn.message_id
        and (
            topic(t) == content.get("topic")
            or (not selected and key and key == t.content.get("subject"))
        )
    ]
    restrict = (
        selected
        and sum(
            d.kind == "project" and d.title.casefold() == selected.title.casefold()
            for d in docs.values()
            if turn.private or not d.private
        )
        > 1
    )
    chat_decisions.timeline(
        ai,
        turn,
        docs,
        related,
        content,
        key,
        selected.id if selected and restrict else None,
    )
    if selected:
        content["refs"].append(project(docs, selected, ai))


def choose(
    db: Connection, ai: AI, turn: Turn, index: int, docs: dict[UUID, Document]
) -> Turn:
    ref = turn.content["refs"][index]
    content = turn.content | {"intent": "project", "topic": ref["id"], "refs": [ref]}
    if chat_sources.DECISION.search(turn.question) or chat_decisions.RECALL.search(
        turn.question
    ):
        answers(
            ai, turn, docs, chat_archive.visible(db, ai, turn.private, docs), content
        )
    if graph.enabled():
        snapshot = scan(db, ai.session, chat=True)
        waiting = knowledge.waiting_sources(db, ai.session)
        available = {
            k: d
            for k, d in docs.items()
            if not set(map(UUID, chat_sources.provenance(docs, d))) & waiting
        }
        chat_sources.connected(db, ai, turn, snapshot, available, content)
    db.execute(
        "UPDATE chat_turns SET content=%s WHERE id=%s", (Jsonb(content), turn.id)
    )
    db.execute("DELETE FROM chat_buttons WHERE turn_id=%s", (turn.id,))
    selected = chat_history.load(db, ai, turn.id)
    assert selected
    return selected


def select(
    db: Connection, ai: AI, turn: Turn, docs: dict[UUID, Document], content: Object
) -> None:
    history = chat_archive.visible(db, ai, turn.private, docs)
    prior = {
        key: t
        for key, t in history.items()
        if t.conversation == turn.conversation
        and t.message_id < turn.message_id
        and t.content.get("intent") not in ("choice", "week")
    }
    focus = db.execute(
        """SELECT anchor,minutes FROM chat_focus WHERE conversation=%s
                        AND (expires IS NULL OR expires>%s)""",
        (turn.conversation, turn.created),
    ).fetchone()
    pinned_turn = prior.get(str(focus[0])) if focus else None
    parent = prior.get(turn.content.get("parent", ""))
    key = chat_decisions.subject(turn.question)
    variant = key if re.match(r"(?i)^а (?:что )?насч[её]т ", turn.question) else ""
    confirm = (
        chat_decisions.CONFIRM.match(turn.question)
        and chat_decisions.category(turn.question) == "Принято"
    )
    if not parent:
        projects = [
            d
            for d in docs.values()
            if d.kind == "project"
            and (turn.private or not d.private)
            and re.search(
                r"(?<!\w)" + re.escape(d.title) + r"(?!\w)",
                turn.question,
                re.IGNORECASE,
            )
        ]
        if projects:
            content.update(
                intent="choice" if len(projects) > 1 else "project",
                refs=[project(docs, d, ai) for d in projects],
            )
            if len(projects) == 1:
                content["topic"] = str(projects[0].id)
        elif key and not variant:
            parent = next(
                (
                    t
                    for t in reversed(prior.values())
                    if t.content.get("subject") == key
                ),
                None,
            )
        elif FOLLOW.match(turn.question) or confirm:
            parent = pinned_turn or next(
                (
                    t
                    for t in reversed(prior.values())
                    if turn.created - t.created < timedelta(hours=2)
                ),
                None,
            )
    if parent:
        content.update(
            origins=[str(parent.id)], history_private=turn.private, topic=topic(parent)
        )
        key = parent.content.get("subject", key)
        if (
            parent.content.get("intent") in ("explanation", "advice")
            and not parent.content.get("pages")
            and not any(r["private"] for r in parent.content["refs"])
            and (FOLLOW.match(turn.question) or turn.content.get("parent"))
            and not confirm
        ):
            anchor = prior.get(parent.content.get("context", ""), parent)
            content["context"] = str(anchor.id)
            if anchor.id != parent.id:
                content["origins"].append(str(anchor.id))
            if re.fullmatch(r"(?i)(?:а )?(?:почему|подробнее)[!?.]*", turn.question):
                content["intent"] = "explanation"
            if content["intent"] == "explanation":
                content["refs"] = parent.content["refs"][:5]
        if content["intent"] == "facts":
            content["refs"] = parent.content["refs"][:5]
            content["intent"] = "continuation"
            if variant and parent.content.get("timeline"):
                refs = parent.content["refs"]
                events = [
                    event
                    for event in parent.content["timeline"]
                    if "ref" in event
                    and chat_decisions.mentions(
                        chat_sources.fragment(
                            docs[UUID(refs[event["ref"]]["id"])], refs[event["ref"]]
                        ),
                        variant,
                    )
                ]
                content.update(timeline=events, refs=refs)
                if not events:
                    content["summary"] = "В доступных материалах ответа нет."
    if key:
        content["subject"] = key
    if content["intent"] == "choice":
        return
    if confirm:
        content.update(
            statement=chat_decisions.ACCEPTED,
            summary="Принято · " + turn.question,
            intent="continuation",
        )
    elif chat_sources.DECISION.search(turn.question) or chat_decisions.RECALL.search(
        turn.question
    ):
        answers(ai, turn, docs, history, content)
    if pinned_turn and focus and content.get("topic") == topic(pinned_turn):
        if focus[1] > 0:
            db.execute(
                "UPDATE chat_focus SET expires=greatest(expires,%s) WHERE conversation=%s AND anchor=%s",
                (
                    turn.created + timedelta(minutes=focus[1]),
                    turn.conversation,
                    pinned_turn.id,
                ),
            )
        elif focus[1] == 0:
            db.execute(
                "DELETE FROM chat_focus WHERE conversation=%s AND minutes=0",
                (turn.conversation,),
            )
