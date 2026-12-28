"""Actions on a newly captured source, its task and its first summary."""

import re
from uuid import UUID

import psycopg
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from second_brain.ai import AI
from second_brain.article_access import allowed
from second_brain.article_documents import Receipt
from second_brain.delivery import MessageKey
from second_brain.notes import button, material_label
from second_brain.source_matches import INVALID
from second_brain.summary_source import source
from second_brain.task_versions import Connection
from second_brain.undo import stop_summary, undo


def material_button(label: str, action: str, operation: UUID) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text=label, callback_data=f"material:{action}:{operation.hex}"
    )


def abort(ai: AI, operation: UUID, card: int) -> Receipt:
    with psycopg.connect(ai.session.database) as db:
        db.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (str(operation),)
        )
        row = db.execute(
            """UPDATE article_jobs j SET receipt='Обработка отменена.',notified=true
            FROM telegram_captures c JOIN capture_privacy p ON p.bot_id=c.bot_id AND p.owner_id=c.chat_id
            WHERE c.note_id=j.note_id AND j.note_id=%s AND c.progress_id=%s AND c.bot_id=%s AND c.chat_id=%s
            AND c.voice_mode=p.enabled AND j.receipt IS NULL AND j.path IS NULL AND NOT c.answered
            RETURNING c.message_id,j.receipt""",
            (operation, card, *ai.owner[:2]),
        ).fetchone()
        if not row:
            return Receipt("")
        db.execute(
            "UPDATE telegram_captures SET pending_text=NULL,answered=true WHERE note_id=%s",
            (operation,),
        )
        db.execute("DELETE FROM article_images WHERE note_id=%s", (operation,))
        return Receipt(row[1], card=MessageKey(*ai.owner[:2], row[0]))


def can_publish(db: Connection, operation: UUID) -> bool:
    db.execute("SELECT pg_advisory_lock(hashtextextended(%s,0))", (str(operation),))
    if db.execute(
        "SELECT 1 FROM article_jobs WHERE note_id=%s AND NOT notified", (operation,)
    ).fetchone():
        return True
    db.execute("DELETE FROM article_images WHERE note_id=%s", (operation,))
    return False


def material_card(
    db: Connection, operation: UUID, receipt: Receipt, *, summary: bool = False
) -> Receipt:
    row = db.execute(
        """SELECT bot_id,chat_id,message_id,j.receipt,
        (SELECT state FROM capture_creations WHERE operation=c.note_id AND kind='task'),
        (SELECT state FROM source_summaries WHERE origin=c.note_id AND version=1 AND parent IS NULL
          ORDER BY position DESC LIMIT 1), d.state
        FROM telegram_captures c JOIN article_jobs j USING(note_id)
        LEFT JOIN capture_creations d ON d.item=c.note_id
        WHERE c.note_id=%s AND progress_id IS NOT NULL AND NOT j.partial""",
        (operation,),
    ).fetchone()
    if not row:
        return receipt
    bot, owner, message, saved, task, state, created = row
    if summary and (state == "cancelled" or created and created != "created"):
        return Receipt("")
    if "🔒" in receipt.text and not receipt.markup:
        return receipt._replace(card=MessageKey(bot, owner, message))
    rows = list(receipt.markup.inline_keyboard) if receipt.markup else []
    text = receipt.text
    if summary:
        text = saved + "\n\n" + text
    if created == "created":

        def action(label: str, choice: str) -> None:
            rows.append([material_button(label, choice, operation)])

        source_button = button(material_label(False), "open", operation)
        if not any(
            b.callback_data == source_button.callback_data
            for line in rows
            for b in line
        ):
            rows.append([source_button])
        if state in ("waiting", "running", "paused", "publishing"):
            text += "\nГотовлю конспект…"
            action("Остановить анализ", "stop")
        if summary and state in ("ready", "preview"):
            action("Подробнее", "details")
        if task == "created":
            action("Отменить чтение", "reading")
        elif task == "cancelled":
            text = (
                text.partition("Задача сохранена")[0]
                + "Чтение отменено.\n"
                + receipt.text
                if summary
                else "Чтение отменено. Материал сохранён."
            )
        if task or state == "ready":
            text += (
                "\nОтмена затронет материал"
                + (", задачу" if task == "created" else "")
                + (" и конспект" if state == "ready" else "")
                + "."
            )
            action("Отменить всё", "all")
        else:
            action("Отменить", "all")
    return receipt._replace(
        text=text,
        markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None,
        card=MessageKey(bot, owner, message),
    )


def related_passages(blocks: dict[str, str]) -> str:
    """Suggest one connection supported by a shared phrase in two distinct passages."""
    seen: dict[str, str] = {}
    for paragraph in blocks.values():
        for phrase in re.findall(
            r"(?=\b([^\W\d_]{4,} [^\W\d_]{4,})\b)", paragraph.casefold()
        ):
            first = seen.setdefault(phrase, paragraph)
            if first != paragraph:
                return f"Возможная связь по фразе «{phrase}»\n• {first[:180]}\n• {paragraph[:180]}"
    return ""


def material_choice(
    ai: AI, operation: UUID, card: int, action: str, categories: tuple[str, ...]
) -> Receipt:
    from second_brain.summaries import CLOSED, summary_menu

    if action == "abort":
        return abort(ai, operation, card)
    session = ai.session
    with psycopg.connect(session.database, autocommit=True) as db:
        row = db.execute(
            """SELECT c.message_id,j.receipt, s.id,s.state,d.state,c.private FROM telegram_captures c
            JOIN capture_privacy p ON p.bot_id=c.bot_id AND p.owner_id=c.chat_id
            JOIN article_jobs j USING(note_id)
            JOIN capture_creations d ON c.note_id=d.item AND d.kind='material'
            LEFT JOIN source_summaries s ON s.origin=c.note_id AND s.version=1 AND s.parent IS NULL
              AND s.test=%s AND NOT s.direct
            WHERE c.bot_id=%s AND c.chat_id=%s AND c.note_id=%s AND c.progress_id=%s
              AND c.voice_mode=p.enabled AND j.previous IS NULL""",
            (ai.owner[2], *ai.owner[:2], operation, card),
        ).fetchone()
        if not row:
            return CLOSED
        message, saved, key, state, created, private = row
        target = MessageKey(*ai.owner[:2], message)
        if (
            created == "created"
            and not private
            and not allowed(db, session.vault, operation, bookmark=True)
        ):
            return Receipt("🔒 Сверьте права доступа и версию материала.", card=target)
        if action in ("all", "reading"):
            result = undo(session, operation, ai.clock(), reading=action == "reading")
            if result.text:
                return Receipt(result.text, result.markup, card=target)
        if action == "stop":
            db.execute(
                "SELECT pg_advisory_lock(hashtextextended(%s,0))", (str(operation),)
            )
            if not stop_summary(db, operation) and state != "cancelled":
                return CLOSED
            saved += "\nАнализ остановлен."
            state = "cancelled"
        if private or created != "created":
            return CLOSED
        if key and state in ("ready", "preview", "disk"):
            summary = summary_menu(ai, f"sm:card:{key.hex}")
            if summary == CLOSED:
                return CLOSED
            if action == "details":
                try:
                    material = source(db, session, operation)
                except INVALID:
                    return CLOSED
                text = "\n".join(material.blocks.values())
                hints = [
                    f"Возможная категория · {name}"
                    for name in categories
                    if re.search(
                        r"(?<!\w)" + re.escape(name) + r"(?!\w)", text, re.IGNORECASE
                    )
                ]
                if hint := related_passages(material.blocks):
                    hints.append(hint)
                back = InlineKeyboardButton(
                    text="К карточке", callback_data=f"material:back:{operation.hex}"
                )
                return Receipt(
                    "\n".join([material.title, material.scope, *hints])[:1800],
                    InlineKeyboardMarkup(inline_keyboard=[[back]]),
                    card=target,
                )
            return material_card(db, operation, summary, summary=True)
        return material_card(db, operation, Receipt(saved))
