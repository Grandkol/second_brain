"""Owner actions bound to a specific Telegram message and settings revision."""

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any
from uuid import UUID, uuid4

import psycopg
from aiogram import Bot
from aiogram.types import (
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)
from psycopg.types.json import Jsonb

from second_brain import graph, graph_chat, knowledge, mentions
from second_brain.ai import AI
from second_brain.knowledge import Labels, Settings
from second_brain.notes import private_reply, valid_reply
from second_brain.privacy import privacy_mode
from second_brain.search_documents import Document, scan
from second_brain.search_index import refresh_words
from second_brain.task_versions import Connection, TaskSession
from second_brain.tasks import Task

STALE = "Действие устарело. Откройте /settings, найдите запись через /search или задачу через /tasks."
RULE_PROMPT = "Ответьте в формате «условие → категория» или «условие → #тег»."
REVIEW_PROMPT = "Ответьте одним значением для выбранных записей."
PROMPT = "Ответьте полным списком через запятую. Укажите до трёх уровней категорий через / и поставьте # перед тегами."
SETTINGS = InlineKeyboardMarkup(
    inline_keyboard=[
        [InlineKeyboardButton(text="Организация знаний", callback_data="knowledge")],
        [InlineKeyboardButton(text="Граф знаний", callback_data="graph-settings")],
    ]
)


@dataclass
class View:
    text: str
    rows: list[list[InlineKeyboardButton]] = field(default_factory=list)
    tokens: list[UUID] = field(default_factory=list)
    prompt: bool = False

    def button(
        self,
        db: Connection,
        session: TaskSession,
        label: str,
        command: str,
        **payload: Any,
    ) -> None:
        token = uuid4()
        self.tokens.append(token)
        db.execute(
            """INSERT INTO knowledge_actions(bot_id,owner_id,token,command,payload)
                      VALUES(%s,%s,%s,%s,%s)""",
            (*session[2:], token, command, Jsonb(payload)),
        )
        if command == "reply":
            self.prompt = True
        else:
            self.rows.append(
                [
                    InlineKeyboardButton(
                        text=label, callback_data=f"knowledge:{token.hex}"
                    )
                ]
            )

    @property
    def markup(self) -> ForceReply | InlineKeyboardMarkup | None:
        if self.prompt:
            return ForceReply(force_reply=True)
        return InlineKeyboardMarkup(inline_keyboard=self.rows) if self.rows else None

    def bind(self, session: TaskSession, message: int) -> None:
        with psycopg.connect(session.database) as db:
            db.execute(
                "UPDATE knowledge_actions SET message_id=%s WHERE token=ANY(%s)",
                (message, self.tokens),
            )

    async def send(self, bot: Bot, session: TaskSession) -> None:
        if len(self.text.encode("utf-16-le")) > 8192:
            await bot.send_message(
                session.owner_id,
                "Список не помещается в одном сообщении. Проверьте свойства в Obsidian.",
            )
            return
        sent = await bot.send_message(
            session.owner_id,
            self.text,
            reply_markup=self.markup,
            parse_mode=None,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        if self.tokens:
            await asyncio.to_thread(self.bind, session, sent.message_id)


def display(labels: Labels, synonyms: Labels | None = None) -> str:
    return "\n".join(
        filter(
            None,
            [
                ", ".join(labels["categories"]),
                ", ".join(
                    "#" + " = ".join([t, *(synonyms or {}).get(t, [])])
                    for t in labels["tags"]
                ),
            ],
        )
    )


def setup(
    db: Connection,
    session: TaskSession,
    config: Settings,
    draft: Labels | None = None,
    synonyms: Labels | None = None,
) -> View:
    vocab = draft or config.vocabulary
    if synonyms is None:
        synonyms = config.synonyms
    status = (
        "Включено"
        if config.enabled
        else "На паузе"
        if config.revision
        else "Выберите стартовый словарь"
    )
    if draft:
        status = "Проверьте новый словарь"
    view = View(
        f"Организация знаний · {status}\n\n{display(vocab, synonyms)}\n\nСовпадения в новых записях добавят категории и теги. Существующие записи останутся без изменений.\nВнешняя классификация настраивается отдельно в /ai."
    )
    rev = str(config.revision)
    if draft or not config.revision:
        view.button(
            db, session, "Принять", "accept", rev=rev, labels=vocab, synonyms=synonyms
        )
    else:
        view.button(
            db,
            session,
            "Приостановить" if config.enabled else "Возобновить",
            "toggle",
            rev=rev,
        )
        view.button(
            db,
            session,
            "Правила",
            "list",
            manage="",
            mode=privacy_mode(db, *session[2:])[0],
            rev=rev,
        )
    view.button(
        db, session, "Изменить", "edit", rev=rev, labels=vocab, synonyms=synonyms
    )
    if draft or not config.revision:
        view.button(db, session, "Отложить", "later", rev=rev)
    return view


def action(
    session: TaskSession, message: int, data: str | Message, now: datetime | None = None
) -> View | None:
    from second_brain import graph_review, review

    with psycopg.connect(session.database) as db:
        knowledge.lock(db, session)
        if data == "graph-settings":
            if not graph.enabled():
                return View("Граф отключён на сервере.")
            return graph_review.controls(db, session)
        if data == "/review":
            view = review.open_queue(db, session)
            if not graph.enabled():
                context = graph_review.context(db, session)
                if db.execute(
                    """SELECT 1 FROM graph_merges
                       WHERE bot_id=%s AND owner_id=%s AND vault=%s AND private=%s
                       AND state <> 'undone' LIMIT 1""",
                    (*session[2:], context["graph"], context["mode"]),
                ).fetchone():
                    view.button(
                        db,
                        session,
                        "История объединений",
                        "duplicates",
                        duplicate="history",
                        **context,
                    )
                return view
            view.button(
                db,
                session,
                "Дубликаты",
                "duplicates",
                **graph_review.context(db, session),
            )
            view.button(
                db, session, "Связи", "relations", **graph_review.context(db, session)
            )
            view.button(
                db, session, "Карточки", "cards", **graph_review.context(db, session)
            )
            return view
        if isinstance(data, Message):
            row = db.execute(
                """SELECT token,command,payload FROM knowledge_actions WHERE bot_id=%s AND owner_id=%s
                    AND message_id=%s AND command IN ('reply','answered') FOR UPDATE""",
                (*session[2:], message),
            ).fetchone()
            if not row:
                return None
            token, command, payload = row
            if command == "answered":
                return View(STALE)
            db.execute(
                "UPDATE knowledge_actions SET command='answered' WHERE token=%s",
                (token,),
            )
        elif data == "knowledge":
            return setup(db, session, knowledge.settings(db, session))
        else:
            row = db.execute(
                """SELECT command,payload FROM knowledge_actions WHERE bot_id=%s AND owner_id=%s
                AND message_id=%s AND token=%s AND command NOT IN ('reply','answered')""",
                (*session[2:], message, UUID(data.split(":")[1])),
            ).fetchone()
            if not row:
                return View(STALE)
            command, payload = row
        if "graph" in payload:
            if (
                isinstance(data, Message)
                and payload.get("card_action") == "name"
                and private_reply(db, session, data)
                and not payload["entity"][0]
            ):
                return View("🔒 Нельзя внести закрытое имя в открытую карточку.")
            if not graph.enabled() and payload.get("duplicate") not in {
                "history",
                "resume",
                "undo",
            }:
                return View(STALE)
            return graph_review.action(
                db, session, command, payload, data, now or datetime.now(UTC)
            )
        config = knowledge.settings(db, session)
        if str(config.revision) != payload["rev"]:
            return View(STALE)
        if "manage" in payload:
            from second_brain import personal_rule_chat

            return personal_rule_chat.action(db, session, command, payload, data)
        if "rule" in payload:
            return review.rule_action(db, session, command, payload)
        if "review" in payload:
            return review.action(db, session, command, payload, data)
        if "id" in payload:
            return note_action(db, session, config, command, payload, data)
        if command == "later":
            return View("Настройка отложена. Вернуться можно через /settings.")
        if command == "edit":
            view = View(
                PROMPT
                + " Синонимы укажите через =, например #Python = Питон.\n\n"
                + display(payload["labels"], payload.get("synonyms"))
            )
            view.button(db, session, "", "reply", rev=payload["rev"])
            view.button(
                db, session, "Карточки", "cards", **graph_review.context(db, session)
            )
            return view
        if isinstance(data, Message):
            if private_reply(db, session, data):
                return View("🔒 Закрытые данные нельзя добавить в общий словарь.")
            try:
                labels, synonyms = knowledge.dictionary(data.text or "")
            except ValueError:
                return View(
                    "Проверьте список. Укажите от одного до трёх уровней. До 80 знаков на значение и 1500 на список."
                )
            return setup(db, session, config, labels, synonyms)
        if command == "accept":
            knowledge.configure(
                db,
                session,
                payload["labels"],
                config.enabled or not config.revision,
                payload.get("synonyms"),
            )
        elif command == "toggle":
            knowledge.configure(db, session, config.vocabulary, not config.enabled)
        return setup(db, session, knowledge.settings(db, session))


async def handle(
    bot: Bot,
    session: TaskSession,
    message: int,
    data: str | Message,
    now: datetime | None = None,
) -> bool:
    if isinstance(data, Message) and (
        not valid_reply(data, session) or (data.text or "").lstrip().startswith("/")
    ):
        return False
    try:
        view = await asyncio.to_thread(action, session, message, data, now)
    except psycopg.Error:
        if isinstance(data, Message):
            raise
        view = View(STALE)
    except knowledge.INVALID:
        view = View(STALE)
    if view is None:
        return False
    await view.send(bot, session)
    if view.text == STALE or isinstance(data, str) and data.startswith("knowledge:"):
        with suppress(psycopg.Error, OSError):
            await asyncio.to_thread(refresh_words, session)
    return True


def receipts(session: TaskSession) -> list[tuple[int, View]]:
    from second_brain.capture_reports import report_updates

    results = []
    with psycopg.connect(session.database) as db:
        config = knowledge.settings(db, session)
        for message, report in report_updates(db, session) if config.enabled else ():
            if report.markup:
                results.append(
                    (message, View(report.text, report.markup.inline_keyboard))
                )
        rows = db.execute(
            """SELECT r.note_id,r.message_id,r.answer,r.markup,n.note_id
              FROM knowledge_receipts r LEFT JOIN knowledge_notes n USING(bot_id,owner_id,note_id)
              WHERE r.bot_id=%s AND r.owner_id=%s AND (NOT %s OR n.pending IS NOT TRUE)
              LIMIT 32 FOR UPDATE OF r SKIP LOCKED""",
            (*session[2:], config.enabled),
        ).fetchall()
        if not rows:
            return results
        snapshot = scan(db, session)
        waiting = knowledge.waiting_sources(db, session)
        links = graph.relations(db, session, snapshot, False) if graph.enabled() else {}
        for identifier, message, answer, markup, classified in rows:
            if identifier in waiting:
                continue
            doc = snapshot.documents.get(identifier)
            db.execute(
                "DELETE FROM knowledge_receipts WHERE bot_id=%s AND owner_id=%s AND note_id=%s",
                (*session[2:], identifier),
            )
            if not doc:
                continue
            rows_old = InlineKeyboardMarkup.model_validate(markup).inline_keyboard
            if count := len(links.get(doc.id, {})):
                rows_old.append(
                    [
                        graph_chat.button(
                            db,
                            session,
                            False,
                            f"🔗 Связанные материалы · {count}",
                            "list",
                            [graph_chat.step(doc)],
                            message,
                        )
                    ]
                )
            if not config.enabled or not classified:
                if count:
                    results.append((message, View(answer, rows_old)))
                continue
            try:
                values = knowledge.labels(doc)
            except ValueError:
                continue
            if doc.private and "🔒" not in answer:
                answer = "🔒 " + answer
            if caption := knowledge.caption(values):
                answer += "\n\n" + caption
            if db.execute(
                """SELECT 1 FROM knowledge_suggestions WHERE bot_id=%s AND owner_id=%s
               AND note_id=%s AND content=%s AND private=%s AND status='pending' LIMIT 1""",
                (*session[2:], doc.id, knowledge.content(doc), doc.private),
            ).fetchone():
                answer += "\nЕсть предложения для проверки."
            for row in rows_old:
                for button in row:
                    if button.text == "Изменить":
                        button.text = (
                            "Открыть задачу"
                            if doc.kind == "task"
                            else "Исправить текст"
                        )
            view = View(answer[:2000], rows_old)
            controls(db, session, config, doc, view, receipt=True)
            results.append((message, view))
    return results


async def run(bot: Bot, session: TaskSession, ai: AI | None = None) -> None:
    from aiogram.exceptions import TelegramAPIError

    from second_brain import graph_write
    from second_brain.notifications import heading

    await asyncio.to_thread(knowledge.process, session, ai)
    if graph.enabled():
        await asyncio.to_thread(graph_write.process, session)
    for message, view in await asyncio.to_thread(receipts, session):
        try:
            assert isinstance(view.markup, InlineKeyboardMarkup)
            await bot.edit_message_text(
                view.text,
                chat_id=session.owner_id,
                message_id=message,
                entities=heading(view.text),
                reply_markup=view.markup,
                parse_mode=None,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            await asyncio.to_thread(view.bind, session, message)
        except (TelegramAPIError, OSError):
            continue


def note_payload(
    db: Connection, session: TaskSession, config: Settings, doc: Document
) -> dict[str, object]:
    return {
        "rev": str(config.revision),
        "id": str(doc.id),
        "version": doc.version,
        "private": doc.private,
        "mode": privacy_mode(db, *session[2:])[0],
    }


def task_button(session: TaskSession, task: Task) -> View | None:
    with psycopg.connect(session.database) as db:
        config = knowledge.settings(db, session)
        if not config.enabled:
            return None
        doc = scan(db, session).documents.get(task.id)
        version = sha256(bytes(task.path) + b"\0" + task.raw).hexdigest()
        if not doc or doc.version != version or not knowledge.eligible(doc):
            return None
        view = View("")
        view.button(
            db, session, "Разметка", "card", **note_payload(db, session, config, doc)
        )
        return view


def controls(
    db: Connection,
    session: TaskSession,
    config: Settings,
    doc: Document,
    view: View,
    *,
    receipt: bool = False,
) -> None:
    if not receipt:
        labels = knowledge.labels(doc)
        view.text += "\n\n" + (display(labels) or "Категорий и тегов пока нет.")
        for prop, label in mentions.KINDS.items():
            if names := labels[prop]:
                view.text += f"\n{label} · " + ", ".join(names)
    payload = note_payload(db, session, config, doc)
    uncertain = knowledge.uncertain(db, session, doc.id)
    if uncertain:
        view.text += "\nПосле сбоя файл изменился. Для возобновления разметки проверьте список через «Изменить» и сохраните его."
    view.button(db, session, "Изменить", "change", **payload)
    if not receipt and not uncertain:
        view.button(db, session, "Классифицировать", "classify", **payload)
    row = db.execute(
        """SELECT o.operation FROM knowledge_operations o JOIN knowledge_notes n USING(bot_id,owner_id,note_id)
      WHERE o.bot_id=%s AND o.owner_id=%s AND o.note_id=%s AND o.status IN ('applied','uncertain') AND (NOT o.manual OR o.batch IS NOT NULL)
        AND EXISTS(SELECT FROM jsonb_each(n.origins) f,jsonb_each_text(f.value) v WHERE v.value=o.operation::text)
      ORDER BY o.created DESC LIMIT 1""",
        (*session[2:], doc.id),
    ).fetchone()
    if row:
        view.button(
            db, session, "Отменить разметку", "undo", operation=str(row[0]), **payload
        )


def note_action(
    db: Connection,
    session: TaskSession,
    config: Settings,
    command: str,
    payload: dict[str, Any],
    data: str | Message,
) -> View:
    doc = scan(db, session).documents.get(UUID(payload["id"]))
    if (
        not config.enabled
        or not doc
        or not knowledge.eligible(doc)
        or knowledge.waiting_sources(db, session).intersection((doc.id, *doc.sources))
        or doc.version != payload["version"]
        or doc.private != payload["private"]
        or privacy_mode(db, *session[2:])[0] != payload["mode"]
    ):
        return View(STALE)
    state = knowledge.observe(db, session, doc)
    prefix = "🔒 " if doc.private else ""
    if command == "card":
        view = View(prefix + "Разметка · " + doc.title[:120])
        controls(db, session, config, doc, view)
        return view
    if command == "change":
        view = View(
            prefix
            + PROMPT
            + " Для очистки пришлите знак минус.\n\n"
            + display(state.observed)
        )
        view.button(db, session, "", "reply", **payload)
        return view
    if isinstance(data, Message):
        if private_reply(db, session, data) and not doc.private:
            return View("🔒 Нельзя внести закрытую правку в открытую запись.")
        try:
            target = (
                knowledge.parse(data.text or "")
                if data.text != "-"
                else {"categories": [], "tags": []}
            )
        except ValueError:
            return View("Проверьте список и глубину категорий до трёх уровней.")
        view = View(
            prefix
            + "Сейчас\n"
            + (display(state.observed) or "—")
            + "\n\nПосле правки\n"
            + (display(target) or "—")
        )
        view.button(db, session, "Сохранить разметку", "save", labels=target, **payload)
        return view
    uncertain = knowledge.uncertain(db, session, doc.id)
    if command == "undo" and uncertain:
        removed = {
            k: [
                v
                for v in values
                if state.origins.get(k, {}).get(v) == payload["operation"]
            ]
            for k, values in state.observed.items()
        }
        view = View(
            prefix
            + "После сбоя файл изменился. Снять эти значения?\n"
            + "\n".join(v for values in removed.values() for v in values)
        )
        view.button(db, session, "Подтвердить отмену", "confirm_undo", **payload)
        return view
    if command in ("undo", "confirm_undo"):
        knowledge.undo(db, session, doc, state, UUID(payload["operation"]))
        title = "Разметка отменена."
    elif command == "save":
        knowledge.apply(
            db, session, doc, state, payload["labels"], "Правка владельца", manual=True
        )
        title = "Разметка сохранена."
    elif command == "classify" and not uncertain:
        historical = knowledge.imported(db, session).get(doc.id) == knowledge.content(
            doc
        )
        knowledge.classify(
            db, session, doc, state, config.vocabulary, propose_only=historical
        )
        title = (
            "Архив не изменён. Проверьте предложения в /review."
            if historical
            else "Классификация завершена."
        )
    else:
        return View(STALE)
    if uncertain:
        db.execute(
            """UPDATE knowledge_operations SET status='reconciled'
            WHERE bot_id=%s AND owner_id=%s AND note_id=%s AND status='uncertain'""",
            (*session[2:], doc.id),
        )
    current = scan(db, session).documents.get(doc.id)
    if not current or current.private != doc.private:
        return View(STALE)
    result = View(prefix + title)
    controls(db, session, config, current, result)
    return result


def available(session: TaskSession) -> bool:
    with psycopg.connect(session.database) as db:
        return knowledge.settings(db, session).enabled


def card(session: TaskSession, expected: Document) -> View:
    with psycopg.connect(session.database) as db:
        knowledge.lock(db, session)
        config = knowledge.settings(db, session)
        doc = scan(db, session).documents.get(expected.id)
        if (
            not config.enabled
            or not doc
            or doc != expected
            or not knowledge.eligible(doc)
        ):
            return View(STALE)
        try:
            knowledge.observe(db, session, doc)
        except ValueError:
            return View(
                "Проверьте свойства в Obsidian. Проверьте категории, теги и списки упоминаний."
            )
        view = View(("🔒 " if doc.private else "") + "Разметка · " + doc.title[:120])
        controls(db, session, config, doc, view)
        return view
