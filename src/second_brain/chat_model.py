"""One bounded generation using the shared reservation and settlement path."""

import json
import re
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo

import psycopg

from second_brain import chat_history as history
from second_brain import chat_sources, chat_web
from second_brain.ai import AI, CHAT_KINDS, STATES, dollars, restricted
from second_brain.ai_provider import Object, request_body
from second_brain.chat_history import Turn
from second_brain.task_versions import Connection

ASK = re.compile(r"/ask\s+(.+)", re.DOTALL)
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


def cost(ai: AI, label: str, *jobs: UUID) -> str:
    paid = reserved = Decimal(0)
    for job in jobs:
        amount, held = ai.cost(job)
        paid += amount
        reserved += held
    text = f"{label} · {dollars(paid, exact=True)}"
    if reserved:
        text += " · Резерв " + dollars(reserved, exact=True)
    return text


def generate(
    ai: AI,
    turn: Turn,
    content: Object,
    *,
    approved: bool = False,
    temporary: Callable[[Connection], bool] | None = None,
) -> Object:
    if turn.private or chat_sources.SECRET.search(turn.question):
        return content | {"notice": "🔒 Только локально."}
    if content["intent"] in ("week", "choice", "project", "continuation", "timeline"):
        return content
    query = chat_web.direct(turn.question)
    with psycopg.connect(ai.session.database) as db:
        state = ai.lock(db)
        if query is not None:
            if not state.web or not ai.provider or not ai.provider.web:
                return content | {
                    "notice": "Веб-поиск отключён. Проверка не состоялась."
                }
            if not chat_web.public(query):
                draft = chat_web.draft(query)
                return content | {
                    "draft": draft,
                    "notice": "Проверьте публичную фразу. Для правки отправьте команду с нужным текстом\n/ask Поищи в интернете "
                    + (draft or "…"),
                }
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
        payload: Object = (
            chat_sources.payload(turn, content, docs)
            if query is None
            else {"question": query, "sources": [], "intent": "explanation"}
        )
        if query is None and (context := content.get("context")):
            previous = history.load(db, ai, UUID(context))
            if previous and not restricted(previous.question):
                payload["previous_question"] = previous.question[:220]
        if temporary and query is None and content.get("previous"):
            payload["previous_question"] = content["previous"]
        if query is None and content.get("shared"):
            from second_brain import chat_memory

            payload["preferences"] = chat_memory.outbound(db, ai, content)
        if query is None and not payload["sources"] and content["intent"] == "facts":
            return content
        kind = turn.content["kind"]
        model = ai.model(state, kind)
        instructions = (
            chat_sources.INSTRUCTIONS if query is None else chat_web.INSTRUCTIONS
        )
        price = None
        if model:
            body = request_body(
                model.name,
                json.dumps(payload, ensure_ascii=False),
                instructions,
                LIMIT,
            )
            inputs = model.chat_input_bound(body)
            if inputs is None:
                return content | {
                    "notice": "Вопрос с фрагментами не помещается в лимит модели."
                }
            # Web snippets are unknown until the paid lookup has completed.
            price = model.price(model.max_input if query is not None else inputs, LIMIT)
        if not model or price is None:
            available = [
                level
                for key, (_, level) in CHAT_KINDS.items()
                if key != "web"
                and (other := ai.model(state, key))
                and other.price(other.max_input, LIMIT) is not None
            ]
            hint = (
                f" Попробуйте /ask [{available[0]}] с текстом вопроса."
                if available
                else ""
            )
            return content | {"notice": STATES["unavailable"] + "." + hint}
        day = ai.today(db)
        remaining = state.monthly - sum(ai.totals(db, day), Decimal(0))
        total = price
        if query is not None:
            web = ai.model(state, "web")
            fee = web.price(0, 0) if web else None
            if fee is None:
                return content | {
                    "notice": "Нет тарифа веб-поиска. Проверка не состоялась."
                }
            total += fee
        if total > remaining:
            return content | {"notice": STATES["budget"]}
        if total > Decimal("0.10"):
            quote = {
                "maximum": str(total),
                "generation": str(price),
                "month": day.strftime("%Y-%m"),
                "fingerprint": sha256(json.dumps(body).encode()).hexdigest(),
            }
            if not approved or turn.content.get("approval") != quote:
                return (
                    content
                    | turn.content
                    | {"approval": quote, "remaining": str(remaining)}
                )

    def allowed(db: Connection) -> bool:
        return (
            ai.lock(db) == state
            and ai.today(db).replace(day=1) == day.replace(day=1)
            and (temporary(db) if temporary else history.load(db, ai, turn.id) == turn)
            and chat_sources.current(db, ai, content) is not None
        )

    start = ai.clock() if approved else turn.created
    bounded = replace(ai, expires=start + timedelta(seconds=30))
    search_id = uuid5(turn.id, "web")
    try:
        if query is not None:
            search = bounded.ask(
                search_id,
                "web",
                {"query": query},
                "",
                allowed,
                interactive=True,
                answer=(turn.id, price),
            )
            if (
                search.status != "ready"
                or not search.value
                or not search.value["pages"]
            ):
                return content | {
                    "cost": cost(ai, "Веб-поиск", search_id),
                    "notice": "Проверка в интернете не состоялась. "
                    + STATES[search.status]
                    if search.status != "ready"
                    else "В интернете нет результатов.",
                }
            pages = search.value["pages"]
            content["pages"] = [{"url": p["url"], "date": p["date"]} for p in pages]
            content["checked_at"] = (
                ai.clock().astimezone(ZoneInfo(ai.zone)).isoformat(timespec="minutes")
            )
            payload["sources"] = [
                {
                    "id": f"W{i}",
                    "text": page["text"],
                    "author": "интернет",
                    "date": page["date"],
                }
                for i, page in enumerate(pages, 1)
                if page["text"]
                and not restricted(page["text"])
                and not chat_sources.SECRET.search(page["text"])
            ]
            body["input"][1]["content"] = json.dumps(payload, ensure_ascii=False)
            if not payload["sources"] or model.chat_input_bound(body) is None:
                return content | {
                    "cost": cost(ai, "Веб-поиск", search_id),
                    "notice": "Найдены только ссылки. Нет подходящих фрагментов для ответа.",
                }
        result = bounded.ask(
            turn.id,
            kind,
            payload,
            instructions,
            allowed,
            interactive=True,
            max_output=LIMIT,
        )
    finally:
        if query is not None:
            with psycopg.connect(ai.session.database) as db:
                ai.lock(db)
                ai.release_answer(db, turn.id)
    content["cost"] = (
        cost(ai, f"Веб-поиск + {model.level}", search_id, turn.id)
        if query is not None
        else cost(ai, model.level, turn.id)
    )
    if result.status != "ready" or result.value is None:
        if "pages" in content:
            with psycopg.connect(ai.session.database) as db:
                current = ai.lock(db)
                if allowed(db) and ai.current_locked(db, current, search_id):
                    return content | {
                        "notice": "Ответ не получен. " + STATES[result.status],
                        "epoch": [state.access_epoch, state.chat_epoch],
                        "search_only": True,
                    }
            content.pop("pages")
        return content | {"notice": STATES[result.status]}
    check = chat_web.checked if query is not None else chat_sources.checked
    checked = check(result.value, payload)
    return content | checked | {"epoch": [state.access_epoch, state.chat_epoch]}
