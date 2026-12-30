"""Owner review of local duplicate candidates."""

import re
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any, NamedTuple
from uuid import UUID, uuid4

from second_brain import (
    embeddings,
    graph_archive,
    graph_entities,
    graph_merge,
    graph_review,
    knowledge,
)
from second_brain.graph_write import scope
from second_brain.knowledge_chat import View
from second_brain.privacy import chat_copy
from second_brain.search_documents import Document, Snapshot
from second_brain.source_matches import address
from second_brain.task_versions import Connection, TaskSession
from second_brain.vault import read_document

GROUPS = ("Точная копия", "Один источник", "Близкий смысл")


class Facts(NamedTuple):
    text: str
    sources: set[str]
    words: set[str]
    decision_fingerprint: str
    source_digest: str


def facts(doc: Document) -> Facts:
    text = " ".join(re.sub(r"(?m)^# .*?$", "", doc.body).split())
    sources = {v for k, v in graph_entities.family(doc) if k in {"url", "post"}}
    if doc.url:
        sources.add(address(doc.url))
    if doc.kind == "note":
        sources.update(
            address(u.rstrip(".,!")) for u in re.findall(r"https?://[^\s<>()]+", text)
        )
    words = set(re.findall(r"\w{3,}", text.casefold()))
    decision_fingerprint = sha256(
        str(
            (
                text,
                sorted(sources),
                doc.fields.get("comment"),
                doc.fields.get("attachment_digests"),
            )
        ).encode()
    ).hexdigest()
    return Facts(
        text,
        sources,
        words,
        decision_fingerprint,
        str(doc.fields.get("source_digest", "")) if graph_merge.material(doc) else "",
    )


def similar(
    db: Connection, session: TaskSession, docs: list[Document]
) -> dict[int, set[int]]:
    if len(docs) < 2:
        return {}
    try:
        model = embeddings.configured(session)
    except embeddings.Unavailable:
        return {}
    if not model:
        return {}
    # Only the document marker gives the version of all reused text chunks.
    # Limit the inputs to one review scope before computing any distances.
    rows = db.execute(
        """
        WITH current AS (
            SELECT v.document_id, d.n FROM search_vectors v
            JOIN unnest(%s::uuid[],%s::text[]) WITH ORDINALITY AS d(id,version,n)
              ON v.document_id=d.id AND v.version=d.version
            WHERE v.bot_id=%s AND v.owner_id=%s AND v.model=%s AND v.field='$document'
        ), texts AS MATERIALIZED (
            SELECT n, avg(embedding) AS embedding
            FROM search_vectors JOIN current USING(document_id)
            WHERE bot_id=%s AND owner_id=%s AND model=%s
              AND field IN ('body','author','comment','meta.transcript','meta.comment')
            GROUP BY n
        )
        SELECT a.n-1,b.n-1 FROM texts a JOIN texts b ON a.n>b.n
        WHERE (a.embedding <=> b.embedding) <= 0.12
        """,
        (
            [d.id for d in docs],
            [d.version for d in docs],
            *session[2:],
            model.key,
            *session[2:],
            model.key,
        ),
    )
    pairs: dict[int, set[int]] = {}
    for i, j in rows:
        pairs.setdefault(i, set()).add(j)
    return pairs


def reasons(a: Facts, b: Facts, semantic: bool) -> list[str]:
    result = []
    if a.text and a.text == b.text:
        result.append(GROUPS[0] + " · совпадает текст")
    elif a.source_digest and a.source_digest == b.source_digest:
        result.append(GROUPS[0] + " · совпадает исходный текст, сравните дополнения")
    if shared := a.sources & b.sources:
        result.append(GROUPS[1] + " · " + min(shared))
    common = a.words & b.words
    if (
        a.text != b.text
        and len(common) >= 5
        and 2 * len(common) >= 0.8 * (len(a.words) + len(b.words))
    ):
        result.append(GROUPS[2] + " · общие слова " + ", ".join(sorted(common)[:5]))
    elif semantic and a.text != b.text and not result:
        result.append(GROUPS[2] + " · близкие векторы текста")
    return result


def options(snapshot: Snapshot, private: bool) -> list[Document]:
    return sorted(
        (
            d
            for d in snapshot.documents.values()
            if d.private == private
            and d.kind not in {"task", "summary"}
            and not chat_copy(d.fields)
        ),
        key=lambda d: (d.title, d.path),
    )


def conflicts(snapshot: Snapshot, private: bool) -> str:
    lines = []
    for group in snapshot.conflicts:
        paths = [str(path) for path, locked in group if locked == private]
        if paths:
            lines.extend(["Конфликт UUID · сверьте файлы в Obsidian", *paths])
            if len(paths) < len(group):
                lines.append("Проверьте также копии в другом режиме приватности.")
    return "\n".join(lines)


def listing(
    db: Connection, session: TaskSession, snapshot: Snapshot, private: bool, start: int
) -> View:
    skipped = set(
        db.execute(
            """SELECT facts FROM graph_feedback WHERE bot_id=%s AND owner_id=%s AND vault=%s AND private=%s AND kind='duplicates'""",
            (*scope(session), private),
        )
    )
    groups: dict[str, list[tuple[Document, Document, list[str]]]] = {
        k: [] for k in GROUPS
    }
    items = options(snapshot, private)
    neighbors = similar(db, session, items)
    lookup: dict[str, list[int]] = {}
    seen: list[Facts] = []
    for i, doc in enumerate(items):
        b = facts(doc)
        vectors = neighbors.get(i, set())
        candidates = vectors.copy()
        for key in {b.text, b.source_digest, *b.sources, *b.words} - {""}:
            bucket = lookup.setdefault(key, [])
            candidates.update(bucket)
            bucket.append(i)
        for j in sorted(candidates):
            if (why := reasons(seen[j], b, j in vectors)) and (
                pair_key(items[j], doc),
            ) not in skipped:
                groups[why[0].split(" · ")[0]].append((items[j], doc, why))
        seen.append(b)
    pairs = [p for group in groups.values() for p in group]
    view = View("Дубликаты" if pairs else "Дубликаты · нет предложений.")
    if report := conflicts(snapshot, private):
        if len(report) < 800:
            view.text += "\n\n" + report
        else:
            view.button(
                db,
                session,
                "Конфликты UUID",
                "duplicates",
                duplicate="conflicts",
                **graph_review.context(db, session),
            )
    labels: set[str] = set()
    for a, d, why in pairs[start : start + 5]:
        label = f"{a.title[:24]} + {d.title[:24]}"
        if label in labels:
            label += " · " + str(len(labels) + 1)
        labels.add(label)
        view.text += f"\n\n{label}\n" + "\n".join(x[:160] for x in why)
        view.button(
            db,
            session,
            "Сравнить" + (" · " + label if len(pairs) > 1 else ""),
            "duplicates",
            duplicate="compare",
            **graph_review.context(db, session, a, d),
        )
    if start + 5 < len(pairs):
        view.button(
            db,
            session,
            "Дальше",
            "duplicates",
            start=start + 5,
            **graph_review.context(db, session),
        )
    view.button(
        db,
        session,
        "Выбрать пару",
        "duplicates",
        duplicate="select",
        **graph_review.context(db, session),
    )
    view.button(
        db,
        session,
        "История",
        "duplicates",
        duplicate="history",
        **graph_review.context(db, session),
    )
    return view


def pair_key(a: Document, b: Document) -> str:
    return "|".join(sorted(str(d.id) + facts(d).decision_fingerprint for d in (a, b)))


def history(
    db: Connection,
    session: TaskSession,
    private: bool,
    start: int,
    snapshot: Snapshot,
    now: datetime,
) -> View:
    view = View("История объединений")
    rows = db.execute(
        """SELECT operation,state,expires,nodes[1] FROM graph_merges
        WHERE bot_id=%s AND owner_id=%s AND vault=%s AND private=%s
        ORDER BY created DESC LIMIT 6 OFFSET %s""",
        (*scope(session), private, start),
    ).fetchall()
    for i, (op, state, expires, primary) in enumerate(rows[:5], start + 1):
        expires = expires.astimezone(now.tzinfo)
        label = {"undone": "Оригиналы восстановлены", "installed": "Объединено"}.get(
            state, "Ожидает восстановления"
        )
        if (doc := snapshot.documents.get(primary)) and doc.private == private:
            label += " · " + str(doc.path)[:160]
        view.text += f"\n{i}. {label} · отмена до {expires:%d.%m.%Y %H:%M:%S %Z}"
        if state != "undone":
            button = "Отменить" if state == "installed" else "Продолжить"
            view.button(
                db,
                session,
                button + (f" · {i}" if len(rows) > 1 else ""),
                "duplicates",
                duplicate="undo" if state == "installed" else "resume",
                op=str(op),
                **graph_review.context(db, session),
            )
    if len(rows) > 5:
        view.button(
            db,
            session,
            "Дальше",
            "duplicates",
            duplicate="history",
            start=start + 5,
            **graph_review.context(db, session),
        )
    return view


def pages(
    db: Connection, session: TaskSession, text: str, page: int, **context: Any
) -> View:
    size = 1900
    view = View(text[page * size : (page + 1) * size])
    for label, next_page in (("Назад", page - 1), ("Дальше", page + 1)):
        if 0 <= next_page * size < len(text):
            view.button(db, session, label, "duplicates", page=next_page, **context)
    return view


def operation(
    db: Connection,
    session: TaskSession,
    snapshot: Snapshot,
    payload: dict[str, Any],
    now: datetime,
) -> View:
    private = payload["mode"]
    step = payload["duplicate"]
    op = UUID(payload["op"])
    context = graph_review.context(db, session)
    row = graph_archive.status(db, session, private, op)
    if not row:
        if step == "cancel":
            db.execute(
                "DELETE FROM knowledge_actions WHERE bot_id=%s AND owner_id=%s AND payload->>'op'=%s",
                (*session[2:], str(op)),
            )
            return View("Предпросмотр отменён. Обе записи сохранены.")
        if step not in ("preview", "confirm"):
            return View("Действие устарело.")
        a, b = [snapshot.documents.get(UUID(k)) for k in payload["pair"]]
        if (
            not a
            or not b
            or a.private != private
            or b.private != private
            or any(d.kind in {"task", "summary"} or chat_copy(d.fields) for d in (a, b))
        ):
            return View(
                "Проверьте конфликт UUID, версии и приватность. Нужен новый предпросмотр."
            )
        plan = graph_merge.build(db, session, snapshot, a, b)
        expiry = now + timedelta(days=90)
        if payload.get("digest", plan.digest()) != plan.digest():
            return View("Версии или ссылки изменились. Нужен новый предпросмотр.")
        if step == "preview":
            context.update(op=str(op), pair=payload["pair"], digest=plan.digest())
            view = pages(
                db,
                session,
                f"Если подтвердить сейчас, отмена доступна до {expiry:%d.%m.%Y %H:%M:%S %Z}.\n"
                + plan.describe(),
                payload.get("page", 0),
                duplicate="preview",
                **context,
            )
            view.button(
                db,
                session,
                "Подтвердить объединение",
                "duplicates",
                duplicate="confirm",
                **context,
            )
            view.button(
                db, session, "Отмена", "duplicates", duplicate="cancel", **context
            )
            return view
        graph_archive.prepare(db, session, private, op, plan, expiry)
    else:
        expiry = row[2].astimezone(now.tzinfo)
    state = graph_archive.execute(db, session, private, op, now, undo=step == "undo")
    if state == "undone":
        return View("Оригиналы восстановлены.")
    view = View(f"Объединено. Отмена до {expiry:%d.%m.%Y %H:%M:%S %Z}.")
    view.button(
        db,
        session,
        "Отменить",
        "duplicates",
        duplicate="undo",
        op=str(op),
        **graph_review.context(db, session),
    )
    return view


def action(
    db: Connection,
    session: TaskSession,
    snapshot: Snapshot,
    docs: list[Document],
    payload: dict[str, Any],
    now: datetime,
) -> View:
    step = payload.get("duplicate")
    private = payload["mode"]
    if not step:
        return listing(db, session, snapshot, private, payload.get("start", 0))
    if step == "conflicts":
        return pages(
            db,
            session,
            conflicts(snapshot, private) or "Конфликтов UUID нет.",
            payload.get("page", 0),
            duplicate="conflicts",
            **graph_review.context(db, session),
        )
    if step == "select":
        available = [d for d in options(snapshot, private) if d not in docs]
        view = View("Выберите вторую запись." if docs else "Выберите первую запись.")
        start = payload.get("start", 0)
        for doc in available[start : start + 5]:
            label = doc.title[:50]
            if sum(d.title[:50] == label for d in available) > 1:
                label = str(doc.path)
            view.button(
                db,
                session,
                label,
                "duplicates",
                duplicate="compare" if docs else "select",
                **graph_review.context(db, session, *docs, doc),
            )
        if start + 5 < len(available):
            view.button(
                db,
                session,
                "Дальше",
                "duplicates",
                duplicate="select",
                start=start + 5,
                **graph_review.context(db, session, *docs),
            )
        return view
    if step == "history":
        return history(db, session, private, payload.get("start", 0), snapshot, now)
    if "op" in payload:
        try:
            return operation(db, session, snapshot, payload, now)
        except graph_merge.Blocked as exc:
            view = View(str(exc))
        except knowledge.INVALID:
            view = View(
                "Запись приостановлена. Проверьте вложения, версии и доступ. Откройте историю для восстановления."
            )
        if (
            row := graph_archive.status(db, session, private, UUID(payload["op"]))
        ) and row[0] == "installing":
            view.button(
                db,
                session,
                "Вернуть оригиналы",
                "duplicates",
                duplicate="undo",
                op=payload["op"],
                **graph_review.context(db, session),
            )
        if step == "preview" and all(
            UUID(k) in snapshot.documents
            and snapshot.documents[UUID(k)].private == private
            for k in payload["pair"]
        ):
            view.button(
                db,
                session,
                "Связать",
                "duplicates",
                duplicate="link",
                **graph_review.context(
                    db, session, *(snapshot.documents[UUID(k)] for k in payload["pair"])
                ),
            )
        return view
    a, b = docs
    if step == "dismiss":
        db.execute(
            """INSERT INTO graph_feedback VALUES(%s,%s,%s,%s,%s,%s,'duplicates',%s,'dismiss') ON CONFLICT DO NOTHING""",
            (*scope(session), private, a.id, b.id, pair_key(a, b)),
        )
        return listing(db, session, snapshot, private, 0)
    if step == "link":
        return graph_review.types(db, session, a, b)
    if step == "choose":
        view = View("Выберите основную запись. Её путь и UUID останутся в Vault.")
        for d, other in ((a, b), (b, a)):
            label = d.title[:40] if a.title[:40] != b.title[:40] else str(d.path)
            view.button(
                db,
                session,
                "Основная · " + label,
                "duplicates",
                duplicate="preview",
                op=str(uuid4()),
                pair=[str(d.id), str(other.id)],
                **graph_review.context(db, session, d, other),
            )
        return view
    text = (
        "\n".join(reasons(facts(a), facts(b), bool(similar(db, session, docs))))
        or "Выбрано вручную"
    )
    for doc in docs:
        raw = read_document(session.vault, doc.path)
        if sha256(bytes(doc.path) + b"\0" + raw).hexdigest() != doc.version:
            return View("Версии изменились. Сравните записи заново.")
        text += f"\n\n{doc.path}\n{raw.decode()}"
    view = pages(
        db,
        session,
        text,
        payload.get("page", 0),
        duplicate="compare",
        **graph_review.context(db, session, *docs),
    )
    for label, command in (
        ("Связать", "link"),
        ("Оставить оба", "dismiss"),
        ("Объединить", "choose"),
    ):
        view.button(
            db,
            session,
            label,
            "duplicates",
            duplicate=command,
            **graph_review.context(db, session, *docs),
        )
    return view
