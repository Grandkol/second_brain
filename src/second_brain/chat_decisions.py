"""Reconstruct owner decisions locally from dated passages and immutable turns."""

import re
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg

from second_brain import chat_sources, dialogues
from second_brain.ai import AI
from second_brain.ai_provider import Object
from second_brain.chat_history import Turn
from second_brain.privacy import privacy_mode
from second_brain.search_documents import Document, passages

CONFIRM = re.compile(
    r"(?i)^(?:да[,! ]+)?(?:теперь |окончательно )?(?:я |мы )?(?:выбираю|подтверждаю|принимаю|решил[аи]?|выбрал[аи]?|останавливаемся на|бер[её]м)\b[\s:—-]+\w"
)
RECALL = re.compile(r"(?i)обсуждал|говорил|обсужден|разговор|переписк")
REPLACE = re.compile(r"(?i)\b(?:теперь|вместо|заменяю|окончательно|передумал[аи]?)\b")
ACCEPTED = "Принято"
OPEN = "Открытый вопрос"
OPTION = "Обсуждалось"


def responding(ai: AI) -> bool:
    with psycopg.connect(ai.session.database) as db:
        mode, once = privacy_mode(db, *ai.owner[:2])
        return bool(
            db.execute(
                """SELECT 1 FROM chat_turns WHERE conversation=%s
                        AND status='done' AND created>%s::timestamptz-interval '2 hours'""",
                (dialogues.current(db, ai, mode or once), ai.clock()),
            ).fetchone()
        )


def category(text: str) -> str:
    if re.search(r"(?i)открыт|не решил|не определ|осталось решить|не реш[её]н", text):
        return OPEN
    if re.search(
        r"(?i)рассматривал|отложил|предлага|возможн|гипотез|обсуждал|может быть|если|думаю|\?",
        text,
    ):
        return OPTION
    if CONFIRM.match(text) or re.search(
        r"(?i)\b(?:я|мы) (?:решил[аи]?|выбрал[аи]?|подтвердил[аи]?|выбираю|остановил(?:ся|ась|ись) на)\b\s+\w",
        text,
    ):
        return ACCEPTED
    return ""


def subject(question: str) -> str:
    # Preserve the stem across common Russian project-name inflections.
    marker = re.search(
        r"(?i)\b(?:про|для|по|о|об|насч[её]т)\s+(?:проект[еау]?\s+)?[«\"]?([\w+-]{3,})",
        question,
    )
    if not marker:
        return ""
    return re.sub(
        r"(?<=[а-яё]{4})(?:ая|ой|ую|ые|ом|ов|а|у|е|ы|и)$", "", marker[1].casefold()
    )


def mentions(text: str, key: str) -> bool:
    return bool(
        key
        and re.search(
            r"(?i)(?<!\w)" + re.escape(key) + r"(?:ая|ой|ую|ые|ом|ов|а|у|е|ы|и)?(?!\w)",
            text,
        )
    )


def timeline(
    ai: AI,
    turn: Turn,
    docs: dict[UUID, Document],
    related: list[Turn],
    content: Object,
    key: str,
    project: UUID | None,
) -> None:
    recall = RECALL.search(turn.question)
    events: list[Object] = []
    refs: list[Object] = []
    seen = set()
    for source in reversed(related):
        label = source.content.get("statement")
        if not label and not recall:
            continue
        if source.content["intent"] == "timeline" and not label:
            continue
        if source.question in seen:
            continue
        seen.add(source.question)
        events.append(
            {
                "turn": str(source.id),
                "label": label or OPTION,
                "date": source.created.astimezone(ZoneInfo(ai.zone)).date().isoformat(),
                "replacement": bool(
                    REPLACE.search(source.question)
                    or re.match("(?i)подтверждаю", source.question)
                ),
            }
        )
    if not recall:
        for doc in docs.values():
            if project and doc.id != project and project not in doc.sources:
                continue
            if doc.private and not turn.private or doc.fields.get("source") == "chat":
                continue
            if doc.kind not in ("note", "project", "task", "article", "forward"):
                continue
            named = mentions(
                doc.title + " " + str(doc.fields.get("sb_projects", "")), key
            )
            for passage in passages(doc):
                if not named and not mentions(passage.text, key):
                    continue
                ref = chat_sources.citation(docs, doc, passage, ai.zone)
                if ref["author"] != "владелец" or passage.text in seen:
                    continue
                if doc.kind == "task":
                    label = (
                        "Открытая задача" if doc.fields["status"] == "active" else ""
                    )
                else:
                    label = category(passage.text)
                if label:
                    seen.add(passage.text)
                    events.append(
                        {
                            "ref": len(refs),
                            "label": label,
                            "date": ref["date"],
                            "replacement": bool(REPLACE.search(passage.text)),
                        }
                    )
                    refs.append(ref)
    events.sort(key=lambda e: e["date"], reverse=True)
    decisions = [e for e in events if e["label"] == ACCEPTED]
    if not recall:
        if len(decisions) > 1:
            if decisions[0]["replacement"]:
                for event in decisions[1:]:
                    event["label"] = "Прежнее решение"
            else:
                content["summary"] = (
                    "Есть противоречие. Какой вариант вы подтверждаете?"
                )
                for event in decisions:
                    event["label"] = "Требует уточнения"
        if not decisions:
            content["summary"] = "В доступных материалах ответа нет."
        events.sort(key=lambda e: e not in decisions)
    elif not events:
        content["summary"] = "В доступных диалогах совпадений нет."
    origins = [e["turn"] for e in events if "turn" in e]
    if (parent := turn.content.get("parent")) and parent not in origins:
        origins.append(parent)
    content.update(
        intent="timeline",
        timeline=events,
        refs=refs,
        origins=origins,
        history_private=turn.private,
    )
