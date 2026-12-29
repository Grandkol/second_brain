"""Owner controls for relation proposals and changes."""

from datetime import datetime
from typing import Any
from uuid import UUID

import psycopg
from aiogram.types import Message

from second_brain import graph, graph_block, graph_write
from second_brain.graph_chat import title
from second_brain.graph_write import Choice
from second_brain.knowledge_chat import STALE, View
from second_brain.privacy import privacy_mode
from second_brain.search_documents import Document, Snapshot, scan
from second_brain.task_versions import Connection, TaskSession
from second_brain.tasks import fit


def context(db: Connection, session: TaskSession, *docs: Document) -> dict[str, Any]:
    return {
        "graph": str(session.vault),
        "mode": privacy_mode(db, *session[2:])[0],
        "revision": str(graph_write.mode(db, session).revision),
        "docs": [[str(d.id), d.version, d.private] for d in docs],
    }


def controls(db: Connection, session: TaskSession) -> View:
    mode = graph_write.mode(db, session)
    status = "Автоматически" if mode.enabled else "Только чтение"
    view = View(
        f"Граф знаний · {status}\n\nАвтоматическая запись добавляет однозначные связи и карточки только для новых и содержательно изменённых материалов. Старый архив остаётся без изменений. Например, подтверждённое упоминание технологии можно связать с её карточкой.\n\nЯвный выбор доступен в обоих режимах. Для отмены откройте /review → Связи → История."
    )
    if not mode.revision and graph_write.restored(db, session, scan(db, session)):
        view.text += "\n\nНайдены связи или карточки без истории. До сверки запретов и отмен с резервной копией PostgreSQL фоновая запись приостановлена."
        view.button(db, session, "История сверена", "verified", **context(db, session))
    else:
        view.button(
            db,
            session,
            "Только чтение" if mode.enabled else "Автоматически",
            "toggle",
            **context(db, session),
        )
    return view


def shortcut(
    db: Connection, session: TaskSession, doc: Document, message: int | None = None
) -> View:
    view = View("")
    view.button(db, session, "Связать", "start", **context(db, session, doc))
    if message:
        db.execute(
            "UPDATE knowledge_actions SET message_id=%s WHERE token=%s",
            (message, view.tokens[0]),
        )
    return view


def opened(
    session: TaskSession,
    key: UUID,
    version: str | None = None,
    private: bool | None = None,
) -> View | None:
    if not graph.enabled():
        return None
    with psycopg.connect(session.database) as db:
        doc = scan(db, session).documents.get(key)
        if (
            doc
            and doc.kind != "summary"
            and (version is None or (doc.version == version and doc.private == private))
        ):
            return shortcut(db, session, doc)
    return None


def describe(choice: Choice) -> str:
    return f"{title(choice.source)} → {graph.LABELS[choice.kind][0]} → {title(choice.target)}"


def types(
    db: Connection,
    session: TaskSession,
    first: Document,
    other: Document,
    original: dict[str, Any] | None = None,
) -> View:
    view = View(
        f"Как связаны «{title(first)}» и «{title(other)}»? Выберите направление от первой записи."
    )
    payload = context(db, session, first, other) | {"original": original}
    for kind, labels in graph.LABELS.items():
        for reverse, label in enumerate(dict.fromkeys(labels)):
            view.button(
                db,
                session,
                label.capitalize(),
                "type",
                kind=kind,
                reverse=bool(reverse),
                **payload,
            )
    return view


def stamp(choice: Choice) -> dict[str, Any]:
    return {
        "docs": [
            [str(d.id), d.version, d.private]
            for d in (choice.source, choice.target, choice.host)
        ],
        "kind": choice.kind,
        "basis": choice.basis,
    }


def listing(
    db: Connection, session: TaskSession, snapshot: Snapshot, start: int
) -> View:
    items = sorted(
        graph_write.pending(db, session, snapshot),
        key=lambda c: (c.source.path, c.target.path, c.kind),
    )
    page = items[start : start + 5]
    common = context(db, session)
    view = View("Связи" if page else "Связи · нет предложений.")
    if db.execute(
        """SELECT 1 FROM graph_operations WHERE bot_id=%s AND owner_id=%s AND vault=%s AND status='uncertain' LIMIT 1""",
        graph_write.scope(session),
    ).fetchone():
        view.text += "\nНужен разбор после прерванной записи. Сверьте строки в Obsidian. Повтор заблокирован."
    docs = snapshot.documents
    public = {key for key, doc in docs.items() if not doc.private}
    for key in sorted(public & graph.restricted_blocks(docs, public))[:5]:
        view.text += f"\nСверьте блок связей в «{title(docs[key])}». Доступ или основание изменились."
    names = graph.addresses(snapshot)
    for change in graph_write.history(db, session, snapshot):
        item = graph_block.parse(change.line)
        if item and item.origin == "auto" and item.other in snapshot.documents:
            other = snapshot.documents[item.other]
            new = f"[[{other.path.with_suffix('')}]]"
            if (
                item.link != new
                and graph.resolve(names, item.link, item.other) == item.other
                and graph.resolve(names, new) == item.other
            ):
                host = change.choice.host
                view.text += (
                    f"\nСсылка в «{title(host)}» изменилась. {item.link} → {new}"
                )
                view.button(
                    db,
                    session,
                    "Исправить путь",
                    "repair",
                    op=str(change.operation),
                    **context(db, session, host, other),
                )
                break
    for doc in snapshot.documents.values():
        if any(
            (item := graph_block.parse(line)) is None
            or graph.resolve(names, item.link) != item.other
            for line in doc.relations
        ):
            view.text += (
                "\nНужен разбор в Obsidian. Сверьте строку и адрес в «"
                + title(doc)
                + "»."
            )
            break
    for i, choice in enumerate(page, 1):
        label = f"{i} · " + ("🔒 " if choice.source.private else "")
        view.text += "\n" + label + describe(choice)
        view.button(
            db,
            session,
            label + title(choice.source),
            "inspect",
            pairs=[stamp(choice)],
            **common,
        )
    if len(page) > 1:
        for label, action in (
            ("Принять группу", "approve"),
            ("Отклонить группу", "reject"),
        ):
            view.button(
                db, session, label, action, pairs=[stamp(c) for c in page], **common
            )
    if start + 5 < len(items):
        view.button(db, session, "Далее", "relations", start=start + 5, **common)
    view.button(db, session, "Гипотезы", "hyp_list", **common)
    view.button(db, session, "История", "history", **common)
    return view


def decide(
    db: Connection, session: TaskSession, command: str, payload: dict[str, Any]
) -> View:
    done = 0
    pairs = payload["pairs"]
    for index, pair in enumerate(pairs):
        snapshot = scan(db, session)
        choice = next(
            (c for c in graph_write.pending(db, session, snapshot) if stamp(c) == pair),
            None,
        )
        if not choice:
            continue
        if command == "inspect":
            fragment = fit(" ".join(choice.source.body.split()), 300)
            view = View(describe(choice) + "\n" + choice.reason + "\n" + fragment)
            for label, action in (
                ("Принять", "approve"),
                ("Отклонить", "reject"),
                ("Исправить", "correct"),
            ):
                view.button(db, session, label, action, **payload)
            return view
        if command == "correct":
            return types(db, session, choice.source, choice.target, pair)
        if command == "reject":
            graph_write.block(db, session, choice, "rejected")
        else:
            installed = graph_write.apply(db, session, choice, manual=True)
            # Advance only the exact revision installed by this group action.
            # Independent edits still fail the next snapshot comparison.
            for remaining in pairs[index + 1 :]:
                for item in remaining["docs"]:
                    if item == pair["docs"][2]:
                        item[1] = installed
        done += 1
    if not done:
        return View(STALE)
    action = "Отклонено" if command == "reject" else "Сохранено"
    text = f"{action} связей — {done}."
    if done < len(pairs):
        text += f" Пропущено устарелых версий — {len(pairs) - done}."
    return View(text + " Продолжить в /review.")


def action(
    db: Connection,
    session: TaskSession,
    command: str,
    payload: dict[str, Any],
    data: str | Message,
    now: datetime,
) -> View:
    mode = graph_write.mode(db, session)
    if (
        payload["graph"] != str(session.vault)
        or payload["mode"] != privacy_mode(db, *session[2:])[0]
        or payload["revision"] != str(mode.revision)
    ):
        return View(STALE)
    snapshot = scan(db, session)
    docs = []
    for key, version, private in payload["docs"]:
        current = snapshot.documents.get(UUID(key))
        if not current or current.version != version or current.private != private:
            return View(STALE)
        docs.append(current)
    if command == "duplicates" or "duplicate" in payload:
        from second_brain import graph_duplicates

        return graph_duplicates.action(db, session, snapshot, docs, payload, now)
    if command == "cards" or "card_action" in payload:
        from second_brain import graph_card_review

        return graph_card_review.action(db, session, snapshot, payload, data)
    if command in ("toggle", "verified"):
        if (
            command == "toggle"
            and not mode.revision
            and graph_write.restored(db, session, snapshot)
        ):
            return controls(db, session)
        graph_write.configure(db, session, command == "toggle" and not mode.enabled)
        return controls(db, session)
    if command in ("undo", "repair"):
        change = next(
            (
                x
                for x in graph_write.history(db, session, snapshot)
                if str(x.operation) == payload["op"]
            ),
            None,
        )
        if not change or change.choice.host.relations.count(change.line) != 1:
            return View(
                "Строка изменена. Сверьте её в Obsidian и откройте /review заново."
            )
        if command == "repair":
            graph_write.apply(db, session, change.choice, manual=True, repair=change)
            return View("Путь исправлен.")
        graph_write.apply(db, session, change.choice, manual=True, undo=change)
        return View("Связь отменена. Независимые основания сохранены.")
    graph_write.observe(db, session, snapshot)
    if command == "relations":
        return listing(db, session, snapshot, payload.get("start", 0))
    if command.startswith("hyp_"):
        from second_brain import graph_hypotheses

        return graph_hypotheses.action(db, session, snapshot, command, payload)
    if "pairs" in payload:
        return decide(db, session, command, payload)
    if command == "history":
        changes = list(graph_write.history(db, session, snapshot))
        if not changes:
            return View("В истории нет доступных изменений.")
        index = payload.get("index", 0) % len(changes)
        change = changes[index]
        view = View("История\n" + describe(change.choice))
        if len(changes) > 1:
            view.button(
                db, session, "Далее", "history", index=index + 1, **context(db, session)
            )
        view.button(
            db,
            session,
            "Отменить",
            "undo",
            op=str(change.operation),
            **context(db, session),
        )
        return view
    first = docs[0]
    if command == "start":
        view = View(
            f"Связать «{title(first)}». Пришлите в ответ название второй записи."
        )
        view.button(db, session, "", "reply", **context(db, session, first))
        return view
    if isinstance(data, Message):
        query = graph.canonical(data.text or "")
        hits = [
            d
            for d in snapshot.documents.values()
            if d.id != first.id
            and d.private == first.private
            and d.kind != "summary"
            and (len(docs) == 1 or d.kind in ("note", "project"))
            and query
            and query in graph.canonical(title(d))
        ]
        view = View(
            (
                "Выберите вторую запись."
                if len(docs) == 1
                else "Выберите заметку для связи."
            )
            if hits
            else "Совпадений нет. Повторите поиск через /search."
        )
        for hit in hits[:10]:
            view.button(
                db,
                session,
                title(hit),
                "pick" if len(docs) == 1 else "type",
                **(payload | context(db, session, *docs, hit)),
            )
        return view
    other = docs[1]
    if command == "pick":
        return types(db, session, first, other)
    source, target = (other, first) if payload["reverse"] else (first, other)
    host = next((d for d in docs if d.kind in ("note", "project")), None)
    if not host:
        view = View(
            "Укажите в ответ название отдельной заметки для этой связи. Оба исходника сохранятся без изменений."
        )
        view.button(db, session, "", "reply", **payload)
        return view
    choice = Choice(source, target, payload["kind"], "manual", "Выбор владельца", host)
    if command == "type":
        view = View(
            "Проверьте направление\n"
            + describe(choice)
            + "\nЗапись в «"
            + title(host)
            + "»."
        )
        view.button(db, session, "Принять", "confirm", **payload)
        return view
    original = None
    if payload.get("original"):
        original = next(
            (
                c
                for c in graph_write.pending(db, session, snapshot)
                if stamp(c) == payload["original"]
            ),
            None,
        )
        if not original:
            return View(STALE)
    graph_write.apply(db, session, choice, manual=True)
    if original and (original.kind != choice.kind or original.source != choice.source):
        graph_write.block(db, session, original, "corrected")
    return View("Связь сохранена. " + describe(choice))
