"""One bounded generation using the shared reservation and settlement path."""

import json
import re
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256

import psycopg

from second_brain import chat_history as history
from second_brain import chat_sources
from second_brain.ai import AI, CHAT_KINDS, STATES, dollars
from second_brain.ai_provider import Object, request_body
from second_brain.chat_history import Turn
from second_brain.task_versions import Connection

LIMIT = 1024
LEVELS = {level.casefold(): kind for kind, (_, level) in CHAT_KINDS.items()}


def model_kind(question: str) -> tuple[str, str]:
    if match := re.fullmatch(
        r"\[(Fast|Standard|Advanced)\]\s+(.+)", question, re.IGNORECASE | re.DOTALL
    ):
        return LEVELS[match[1].casefold()], match[2]
    if re.search(r"проанализируй|анализ|подробно разбери", question, re.IGNORECASE):
        return "analysis", question
    if re.search(r"сравни|сопоставь|разница", question, re.IGNORECASE):
        return "comparison", question
    return "chat", question


def generate(ai: AI, turn: Turn, content: Object, *, approved: bool = False) -> Object:
    if turn.private or chat_sources.SECRET.search(turn.question):
        return content | {"notice": "🔒 Только локально."}
    with psycopg.connect(ai.session.database) as db:
        state = ai.lock(db)
        if not state.chat or not ai.connected(state):
            return content | {"notice": "Внешний чат отключён."}
        if (
            turn.content["revision"] != state.revision
            or turn.content["test"] != ai.owner[2]
        ):
            return content | {
                "notice": "Настройки изменились. Обновите ответ через /ask."
            }
        docs = chat_sources.current(db, ai, content)
        if docs is None:
            return content | {
                "notice": "Источники изменились. Обновите ответ через /ask."
            }
        payload = chat_sources.payload(turn, content, docs)
        if not payload["sources"] and content["intent"] == "facts":
            return content
        kind = turn.content["kind"]
        model = ai.model(state, kind)
        price = model.price(model.max_input, LIMIT) if model else None
        if not model or price is None:
            available = [
                level
                for key, (_, level) in CHAT_KINDS.items()
                if (other := ai.model(state, key))
                and other.price(other.max_input, LIMIT) is not None
            ]
            hint = (
                f" Попробуйте /ask [{available[0]}] с текстом вопроса."
                if available
                else ""
            )
            return content | {"notice": STATES["unavailable"] + "." + hint}
        body = request_body(
            model.name,
            json.dumps(payload, ensure_ascii=False),
            chat_sources.INSTRUCTIONS,
            LIMIT,
        )
        encoded = json.dumps(body).encode()
        # A byte per token is conservative for text. Bound fixed-price test models too.
        if len(encoded) + 256 > (model.max_input or 16384):
            return content | {
                "notice": "Вопрос с фрагментами не помещается в лимит модели."
            }
        day = ai.today(db)
        remaining = state.monthly - sum(ai.totals(db, day), Decimal(0))
        if price > remaining:
            return content | {"notice": STATES["budget"]}
        if price > Decimal("0.10"):
            quote = [str(price), day.strftime("%Y-%m"), sha256(encoded).hexdigest()]
            if not approved or turn.content.get("approval") != quote:
                return (
                    content
                    | turn.content
                    | {"approval": quote, "remaining": str(remaining)}
                )

    def allowed(db: Connection) -> bool:
        return (
            ai.lock(db) == state
            and history.load(db, ai, turn.id) == turn
            and chat_sources.current(db, ai, content) is not None
        )

    start = ai.clock() if approved else turn.created
    result = replace(ai, expires=start + timedelta(seconds=30)).ask(
        turn.id,
        kind,
        payload,
        chat_sources.INSTRUCTIONS,
        allowed,
        interactive=True,
        max_output=LIMIT,
    )
    paid, reserved = ai.cost(turn.id)
    cost = f"{model.level} · {dollars(paid, exact=True)}"
    if reserved:
        cost += " · Резерв " + dollars(reserved, exact=True)
    if result.status != "ready" or result.value is None:
        return content | {"notice": STATES[result.status], "cost": cost}
    checked = chat_sources.checked(result.value, payload)
    return (
        content
        | checked
        | {"epoch": [state.access_epoch, state.chat_epoch], "cost": cost}
    )
