"""Owner actions for confirmed entities and their cards."""

from typing import Any

from aiogram.types import Message

from second_brain import (
    graph,
    graph_write,
    mentions,
)
from second_brain import graph_cards as cards
from second_brain import graph_entities as entities
from second_brain.graph_review import context
from second_brain.knowledge_chat import STALE, View
from second_brain.search_documents import Snapshot, scan
from second_brain.task_versions import Connection, TaskSession


def action(
    db: Connection,
    session: TaskSession,
    snapshot: Snapshot,
    payload: dict[str, Any],
    data: str | Message,
) -> View:
    cards.observe(db, session, snapshot)
    groups = entities.groups(snapshot)
    candidates = entities.candidates(snapshot)
    blocked = cards.bans(db, session)
    keys = sorted(
        k
        for k in groups.keys() | candidates.keys() | blocked
        if k.private == payload["mode"]
    )
    if not keys:
        return View("Пока нет подтверждённых упоминаний и карточек.")
    assigned = entities.identities(snapshot)
    disputed = {
        key: [
            d
            for d in groups.get(key, [])
            if (d.id, key.field, key.name) not in assigned
        ]
        for key in keys
        if len(candidates.get(key, [])) > 1
    }
    keys.sort(key=lambda k: not disputed.get(k))
    index = payload.get("index", 0) % len(keys)
    entity = keys[index]
    docs = groups.get(entity, [])
    hits = candidates.get(entity, [])
    pending = disputed.get(entity, [])
    command = payload.get("card_action")
    common = context(db, session, *docs, *hits)
    if command:
        if (
            payload["entity"] != list(entity)
            or payload["docs"] != common["docs"]
            or payload["blocked"] != (entity in blocked)
        ):
            return View(STALE)
        if pending and command == "other":
            view = View(
                "Ответьте уточнённым именем, например «Алексей (тренер)». Создам карточку с исходным вариантом имени и свяжу с этой записью."
            )
            view.button(db, session, "", "reply", **(payload | {"card_action": "name"}))
            return view
        if pending and command in {"choose", "name"}:
            if command == "name":
                title = (data.text or "").strip() if isinstance(data, Message) else ""
                target = entity._replace(name=graph.canonical(title))
                if (
                    not title
                    or len(title) > 120
                    or not title.isprintable()
                    or target in candidates
                    or target in blocked
                ):
                    return View("Укажите новое имя через /review.")
                key = cards.create(
                    db,
                    session,
                    target,
                    [pending[0]],
                    manual=True,
                    title=title,
                    alias=entities.display(entity, pending[0]),
                )
                card = scan(db, session).documents[key]
            else:
                card = next(d for d in hits if str(d.id) == payload["target"])
            choice = graph_write.Choice(
                pending[0], card, "mention", entity.field, "Выбор владельца", card
            )
            graph_write.apply(db, session, choice, manual=True)
            return View("Упоминание связано с карточкой.")
        if pending and command == "skip":
            return View("Упоминание оставлено в очереди.")
        if command in ("ban", "allow"):
            cards.ban(db, session, entity, command == "ban")
            return View("Создание запрещено." if command == "ban" else "Запрет снят.")
        if command == "create" and docs and not hits and entity not in blocked:
            cards.create(db, session, entity, docs, manual=True)
            return View("Карточка создана. Связи можно проверить в /review.")
        if command == "undo" and len(hits) == 1:
            try:
                if cards.undo(db, session, entity, hits[0]):
                    return View("Создание отменено. Повторное создание запрещено.")
            except OSError:
                pass
            return View(
                "Карточка изменена или появились ссылки. Файл сохранён. Проверьте правки в Obsidian или оставьте карточку."
            )
        return View(STALE)
    name = (
        entities.display(entity, docs[0])
        if docs
        else hits[0].title
        if hits
        else entity.name
    )
    voters = entities.independent(
        d for d in docs if entities.substantive(d, entity.name)
    )
    view = View(
        ("🔒 " if entity.private else "")
        + f"{mentions.KINDS[entity.field]} · {name}\nСодержательных источников — {len(voters)}."
    )

    def add(label: str, action: str, **extra: Any) -> None:
        view.button(
            db,
            session,
            label,
            "cards",
            index=index,
            entity=list(entity),
            blocked=entity in blocked,
            card_action=action,
            **common,
            **extra,
        )

    if pending:
        source = pending[0]
        view.text += f"\nУточните упоминание в «{source.title}».\n{source.body[:300]}"
        for card in hits:
            add(card.title, "choose", target=str(card.id))
        if entity.field == "sb_people":
            add("Другой человек", "other")
        add("Пропустить", "skip")
    elif len(hits) == 1:
        view.text += f"\nКарточка «{hits[0].title}»"
        if db.execute(
            """SELECT 1 FROM graph_cards WHERE bot_id=%s AND owner_id=%s AND vault=%s
                AND private=%s AND field=%s AND name=%s AND card=%s AND status='installed'""",
            (*graph_write.scope(session), *entity, hits[0].id),
        ).fetchone():
            add("Отменить создание", "undo")
    elif entity in blocked:
        add("Снять запрет", "allow")
    elif not hits:
        add("Создать карточку", "create")
        add("Не создавать", "ban")
    if len(keys) > 1:
        view.button(
            db, session, "Далее", "cards", index=index + 1, **context(db, session)
        )
    return view
