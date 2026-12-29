"""Owner-local turn retrieval. Rank only a freshly authorized history snapshot."""

import re
from itertools import batched
from uuid import UUID

import psycopg

from second_brain import (
    chat_memory,
    chat_policy,
    chat_sources,
    dialogues,
    embeddings,
    knowledge,
)
from second_brain.ai import AI
from second_brain.chat_history import Turn
from second_brain.privacy import privacy_mode
from second_brain.search_documents import Document, scan
from second_brain.task_versions import Connection


def visible(
    db: Connection, ai: AI, private: bool, docs: dict[UUID, Document]
) -> dict[str, Turn]:
    state = ai.lock(db)
    if not chat_policy.ready(db, ai):
        return {}
    waiting = knowledge.waiting_sources(db, ai.session)
    allowed: dict[str, Turn] = {}
    rows = db.execute(
        """SELECT id,conversation,created,message_id,question,private,mode,status,progress,content
           FROM chat_turns WHERE bot_id=%s AND owner_id=%s AND private=%s AND status='done' AND NOT excluded AND content->>'intent'<>'memory'
           ORDER BY message_id""",
        (*ai.owner[:2], private),
    )
    for row in rows:
        turn = Turn(*row)
        content = turn.content
        if (
            not chat_memory.valid(db, ai, content)
            or chat_sources.SECRET.search(text(turn))
            or not chat_sources.valid(docs, waiting, content)
        ):
            continue
        if content.get("epoch") and (
            content["epoch"] != [state.access_epoch, state.chat_epoch]
            or not state.chat
            or not ai.current_locked(db, state, turn.id)
        ):
            continue
        if all(key in allowed for key in content.get("origins", [])):
            allowed[str(turn.id)] = turn
    return allowed


def text(turn: Turn) -> str:
    return "\n".join(
        [turn.question, turn.content.get("answer", ""), turn.content.get("quote", "")]
    )


def scores(ai: AI, turns: list[Turn], query: str) -> tuple[dict[UUID, float], bool]:
    terms = set(re.findall(r"\w+", query.casefold()))
    ranked = {
        t.id: 1.0
        for t in turns
        if terms and terms.issubset(re.findall(r"\w+", text(t).casefold()))
    }
    try:
        model = embeddings.configured(ai.session)
        if not model or not turns:
            return ranked, False
        (vector,) = embeddings.vectors(model, [query], query=True)
        ids = [t.id for t in turns]
        with psycopg.connect(ai.session.database, autocommit=True) as db:
            ready = {
                row[0]
                for row in db.execute(
                    "SELECT turn_id FROM chat_vectors WHERE model=%s AND turn_id=ANY(%s::uuid[])",
                    (model.key, ids),
                )
            }
            for batch in batched((t for t in turns if t.id not in ready), 32):
                data = embeddings.vectors(model, [text(t) for t in batch], query=False)
                with db.cursor() as cur:
                    cur.executemany(
                        """INSERT INTO chat_vectors SELECT id,%s,%s::vector FROM chat_turns
                        WHERE id=%s AND status='done' AND NOT excluded ON CONFLICT DO NOTHING""",
                        [
                            (model.key, str(v), t.id)
                            for t, v in zip(batch, data, strict=True)
                        ],
                    )
            for key, score in db.execute(
                """SELECT turn_id, 1-(embedding <=> %s::vector) FROM chat_vectors
                   WHERE model=%s AND turn_id=ANY(%s::uuid[])""",
                (str(vector), model.key, ids),
            ):
                if score >= model.threshold:
                    ranked[key] = ranked.get(key, 0) + score
    except embeddings.Unavailable:
        return ranked, True
    return ranked, False


def search(ai: AI, query: str) -> tuple[list[Turn], bool, bool]:
    with psycopg.connect(ai.session.database) as db:
        ai.lock(db)
        private = privacy_mode(db, *ai.owner[:2])[0]
        turns = list(visible(db, ai, private, scan(db, ai.session).documents).values())
    ranked, partial = scores(ai, turns, query)
    with psycopg.connect(ai.session.database) as db:
        ai.lock(db)
        if privacy_mode(db, *ai.owner[:2])[0] != private:
            return [], private, True
        fresh = visible(db, ai, private, scan(db, ai.session).documents)
        groups: dict[UUID, list[Turn]] = {}
        for turn in sorted(
            turns, key=lambda t: (ranked.get(t.id, 0), t.message_id), reverse=True
        ):
            if turn.id in ranked and fresh.get(str(turn.id)) == turn:
                groups.setdefault(turn.conversation, []).append(turn)
        return [t for group in groups.values() for t in group], private, partial


def open_turn(ai: AI, key: str) -> Turn | None:
    with psycopg.connect(ai.session.database) as db:
        ai.lock(db)
        mode = privacy_mode(db, *ai.owner[:2])[0]
        return visible(db, ai, mode, scan(db, ai.session).documents).get(key)


def resume(db: Connection, ai: AI, turn: Turn) -> None:
    dialogues.activate(db, ai, turn.private, turn.conversation)
    from second_brain import chat_topics

    chat_topics.pin(db, ai, turn, 0)
