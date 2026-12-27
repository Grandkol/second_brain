"""Compare the last generated Markdown, the owner's copy and a new proposal locally."""

import re
from difflib import SequenceMatcher
from hashlib import sha256
from pathlib import Path
from textwrap import indent
from typing import NamedTuple
from uuid import UUID, uuid4, uuid5

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from second_brain.ai import AI, dollars
from second_brain.article_documents import Receipt, check_identity, source_link
from second_brain.source_versions import check_files, delta, history, summary_file
from second_brain.summary_source import Source, chunks
from second_brain.task_versions import Connection
from second_brain.task_write import replace_document
from second_brain.tasks import frontmatter
from second_brain.vault import publish_file, task_markdown


def linked(vault: Path, material: Source, base: str) -> str:
    fields, body = frontmatter(base.encode())
    fields["source_link"] = source_link(vault, material.note.path)
    return task_markdown(fields, body)


def merge_lines(before: str, owner: str, proposal: str) -> str | None:
    original = before.split("\n")
    edits: list[tuple[int, int, list[str]]] = []
    for version in (owner, proposal):
        lines = version.split("\n")
        for tag, i, j, a, b in SequenceMatcher(
            None, original, lines, autojunk=False
        ).get_opcodes():
            if tag != "equal" and (i, j, lines[a:b]) not in edits:
                edits.append((i, j, lines[a:b]))
    end = len(original) + 1
    for i, j, text in sorted(edits, reverse=True):
        if j > end or (i == j == end):
            return None
        original[i:j] = text
        end = i
    return "\n".join(original)


class Comparison(NamedTuple):
    stamp: str
    text: str
    combined: str | None
    proposal: str
    both: str
    owner: bytes


def compare(
    db: Connection,
    ai: AI,
    material: Source,
    base: str,
    parent: UUID | None,
    saved: str | None = None,
) -> Comparison | None:
    vault = ai.session.vault
    identifier = material.note.identifier
    previous = material.version if parent else material.version - 1
    if not previous:
        return None
    owner = (
        saved.encode()
        if saved is not None and parent
        else summary_file(vault, identifier, previous, False)
    )
    archived = b""
    if not parent and owner:
        archived = history(vault, material.note, False)[previous]
        check_files(vault, *frontmatter(archived), identifier, False)
    if not owner:
        return None
    row = db.execute(
        """SELECT base,id FROM source_summaries WHERE bot_id=%s AND owner_id=%s AND test=%s AND source_id=%s AND version=%s AND state='ready'""",
        (*ai.owner, identifier, previous),
    ).fetchone()
    old = row[0] if row else None
    if parent and (not row or row[1] != parent):
        raise ValueError("Stale edition")
    if not parent and old and owner == old.encode():
        return None
    proposed = linked(vault, material, base)
    fields, new = frontmatter(proposed.encode())
    props, live = (
        frontmatter(owner)
        if owner.removeprefix(b"\xef\xbb\xbf").startswith(b"---")
        else ({}, owner.decode("utf-8-sig"))
    )
    combined = None
    before = ""
    if parent and old:
        # Keep older citations within their own edition even if the new
        # summary selected entirely different passages.
        previous_fields, _ = frontmatter(old.encode())
        earlier = previous_fields.get("earlier_evidence", [])
        previous_claims = previous_fields["evidence"]
        if not isinstance(earlier, list) or not isinstance(previous_claims, list):
            raise TypeError("Invalid history")
        fields["earlier_evidence"] = list(
            {
                (item["block"], item["text"]): item
                for item in earlier + previous_claims
            }.values()
        )
        proposed = task_markdown(fields, new)
    fields.update(
        {k: v for k, v in props.items() if k not in fields and k != "earlier_evidence"}
    )
    if not old or owner != old.encode():
        fields["source"] = "AI и владелец"
    if old:
        original, before = frontmatter(old.encode())
        if original.get("id") != props.get("id"):
            raise ValueError("Unknown summary")
        merged = merge_lines(before, live, new)
        if merged is not None and all(
            props.get(k) == v
            for k, v in original.items()
            if k not in ("source_link", "source")
        ):
            combined = task_markdown(fields, merged)

    def numbers(value: str) -> str:
        return ", ".join(re.findall(r"(?<!\w)\d+(?:[.,]\d+)?(?!\w)", value)) or "—"

    text = "\n\n".join(
        (
            "Прежний AI\n" + (before if old else "Нет базы сравнения"),
            "Моя редакция\n" + live,
            "Предложение\n" + new,
            "Правки владельца\n" + (delta(before, live) or "Текст без изменений"),
            "Свойства владельца · "
            + (
                ", ".join(
                    str(k) for k in props if not old or original.get(k) != props[k]
                )
                or "без изменений"
            ),
            f"Числа · {numbers(before)} → {numbers(new)}",
            "Цитаты и текст · − удалено, + добавлено\n" + delta(before, new),
            "Можно объединить независимые правки."
            if combined
            else "Конфликт. Можно добавить мою редакцию отдельным разделом или отменить запись.",
        )
    )
    stamp = sha256(
        repr(
            (material.note.version, material.path, old, owner, archived, proposed)
        ).encode()
    ).hexdigest()[:16]
    if props:
        header = (
            owner.decode("utf-8-sig").replace("\r\n", "\n")[4:].split("\n---\n", 1)[0]
        )
        live = "Мои свойства YAML\n\n" + indent(header, "    ") + "\n\n" + live
    both = task_markdown(
        fields, new + f"\n\n## Моя редакция · версия {previous}\n\n" + live
    )
    return Comparison(stamp, text, combined, proposed, both, owner)


def control(label: str, action: str, key: UUID) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=label, callback_data=f"sm:{action}:{key.hex}")


def regenerate(
    db: Connection,
    ai: AI,
    key: UUID,
    material: Source,
    origin: UUID,
    action: str,
    token: str,
) -> Receipt:
    pending = db.execute(
        """SELECT id,state FROM source_summaries WHERE parent=%s ORDER BY position DESC LIMIT 1""",
        (key,),
    ).fetchone()
    if pending and pending[1] not in ("cancelled", "stale", "invalid", "denied"):
        return Receipt(
            "Повтор уже запрошен.",
            InlineKeyboardMarkup(
                inline_keyboard=[[control("Открыть", "card", pending[0])]]
            ),
        )
    account = ai.lock(db)
    model = ai.model(account, "summary")
    price = model.price(model.max_input, 1024) if model else None
    if not model or price is None or not ai.connected(account):
        return Receipt("Нет модели или тарифа.")
    sections = chunks(material.blocks)
    total = price * len(sections)
    stamp = uuid5(
        key,
        repr(
            (
                account.revision,
                account.access_epoch,
                model.name,
                total,
                material.digest,
                pending,
            )
        ),
    ).hex[:16]
    if action == "again":
        return Receipt(
            f"Повторный анализ оплачивается отдельно. Версия {material.version} · {model.name} · до {dollars(total, exact=True)}. Запись после сравнения.",
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [control("Подтвердить повтор", "pay" + stamp, key)],
                    [control("Назад", "card", key)],
                ]
            ),
        )
    if token != stamp:
        return Receipt("Оценка устарела. Снова откройте конспект.")
    request = uuid4()
    db.execute(
        """INSERT INTO source_summaries(id,bot_id,owner_id,test,access_epoch,source_id,origin,version,digest,jobs,direct,parent,file_id,quote_revision,model)
    SELECT %s,bot_id,owner_id,test,%s,source_id,%s,version,digest,%s,true,id,coalesce(file_id,id),%s,%s
    FROM source_summaries WHERE id=%s""",
        (
            request,
            account.access_epoch,
            origin,
            [uuid5(request, str(i)) for i in range(len(sections))],
            account.revision,
            model.name,
            key,
        ),
    )
    return Receipt("Конспект в очереди.")


class ReviewState(NamedTuple):
    parent: UUID | None
    token: str | None
    snapshot: str | None
    previous: str | None
    writing: str | None


def review(
    db: Connection,
    vault: Path,
    key: UUID,
    material: Source,
    comparison: Comparison,
    action: str,
    value: str,
    state: ReviewState,
) -> Receipt | None:
    parent, token, snapshot, _, writing = state
    stamp, text, merged, proposed, both, owner = comparison
    stale = Receipt(
        "Сравнение устарело.",
        InlineKeyboardMarkup(
            inline_keyboard=[[control("Сравнить заново", "compare", key)]]
        ),
    )
    if action == "compare" and not writing:
        token = uuid4().hex[:12]
        db.execute(
            "UPDATE source_summaries SET review=%s,snapshot=%s WHERE id=%s",
            (token, stamp, key),
        )
    elif not token or value[:12] != token:
        return stale
    elif snapshot != stamp:
        db.execute(
            "UPDATE source_summaries SET review=NULL,writing=NULL WHERE id=%s", (key,)
        )
        return stale
    assert token
    if writing:
        if action != "finish":
            return Receipt(
                "Запись уже подтверждена.",
                InlineKeyboardMarkup(
                    inline_keyboard=[
                        [control("Завершить запись", "finish" + token, key)]
                    ]
                ),
            )
        try:
            file_id = UUID(str(frontmatter(proposed.encode())[0]["id"]))
            check_identity(vault, material.path, file_id)
            current = summary_file(
                vault, material.note.identifier, material.version, False
            )
            if current != writing.encode() and parent:
                replace_document(vault, material.path, owner, writing.encode())
            publish_file(vault, material.path, writing.encode(), create=not parent)
        except OSError:
            current = summary_file(
                vault, material.note.identifier, material.version, False
            )
            if current not in (owner if parent else None, writing.encode()):
                db.execute(
                    "UPDATE source_summaries SET review=NULL,writing=NULL WHERE id=%s",
                    (key,),
                )
                return stale
            return Receipt(
                "Не удалось подтвердить запись. Проверьте файл и свободное место.",
                InlineKeyboardMarkup(
                    inline_keyboard=[
                        [control("Завершить запись", "finish" + token, key)]
                    ]
                ),
            )
        if parent:
            db.execute(
                "UPDATE source_summaries SET state='replaced' WHERE id=%s", (parent,)
            )
        db.execute(
            "UPDATE source_summaries SET state='ready',base=%s,writing=NULL WHERE id=%s",
            (proposed, key),
        )
        return Receipt(
            "Конспект сохранён.",
            InlineKeyboardMarkup(
                inline_keyboard=[[control("К карточке", "card", key)]]
            ),
        )
    if action == "dismiss":
        db.execute("UPDATE source_summaries SET review=NULL WHERE id=%s", (key,))
        return Receipt("Запись отменена. Файлы не изменены.")
    if action in ("merge", "accept", "both"):
        result = {"merge": merged, "accept": proposed, "both": both}[action]
        if result is None or (action == "accept" and parent):
            raise ValueError("Conflicting summary")
        db.execute(
            "UPDATE source_summaries SET previous=%s,writing=%s WHERE id=%s",
            (owner.decode(), result, key),
        )
        return None
    rows = []
    page = int(value[12:] or 0)
    pages = [text[i : i + 2000] for i in range(0, len(text), 2000)]
    if not 0 <= page < len(pages):
        raise ValueError("Invalid page")
    if page:
        rows.append([control("Назад", f"page{token}{page - 1}", key)])
    if page + 1 < len(pages):
        rows.append([control("Далее", f"page{token}{page + 1}", key)])
    else:
        if merged:
            rows.append([control("Объединить", "merge" + token, key)])
        else:
            rows.append([control("Сохранить оба", "both" + token, key)])
        if not parent:
            rows.append([control("Сохранить новый", "accept" + token, key)])
    rows.append([control("Отмена", "dismiss" + token, key)])
    return Receipt(pages[page], InlineKeyboardMarkup(inline_keyboard=rows))
