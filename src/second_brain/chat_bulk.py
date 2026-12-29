"""Confirm a bounded list of versioned project files and conversations."""

import asyncio
import re
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
from psycopg.types.json import Jsonb
from ruamel.yaml.error import YAMLError

from second_brain import chat_policy, dialogues
from second_brain.ai import AI
from second_brain.privacy import privacy_mode
from second_brain.reminders import reconcile
from second_brain.search_documents import Document, scan
from second_brain.summary_pages import Entry
from second_brain.task_versions import Connection
from second_brain.task_write import replace_document
from second_brain.tasks import fit, frontmatter, read_task
from second_brain.undo import remove_note
from second_brain.vault import publish_file, read_document, walk_active

REQUEST = re.compile(r"(?i)удали вс[её] по проекту(?:\s+([^?\n]+))?")
CALLBACK = re.compile(r"bulkchat:([0-9a-f]{32}):(confirm|cancel|restore|[0-9]{1,2})")


def initialize(db: Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS chat_deletions(
          token uuid PRIMARY KEY, bot_id bigint,owner_id bigint,private boolean,
          message_id bigint,expires timestamptz,items jsonb, path text, contents bytea);
    """)


def button(text: str, token: UUID, action: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text=text, callback_data=f"bulkchat:{token.hex}:{action}"
    )


def trash(db: Connection, ai: AI, doc: Document) -> UUID:
    vault = ai.session.vault
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (str(doc.id),))
    raw = read_document(vault, doc.path)
    if sha256(bytes(doc.path) + b"\0" + raw).hexdigest() != doc.version:
        raise OSError("Document changed")
    token = uuid4()
    # The recoverable copy must commit before the inode can disappear.
    with psycopg.connect(ai.session.database) as journal:
        journal.execute(
            """INSERT INTO chat_deletions(token,bot_id,owner_id,private,expires,items,path,contents)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                token,
                *ai.owner[:2],
                doc.private,
                ai.clock() + timedelta(days=90),
                Jsonb([str(doc.id)]),
                str(doc.path),
                raw,
            ),
        )
    remove_note(vault, doc.path, raw, f".{token.hex}.removing")
    if doc.kind == "task":
        db.execute(
            """DELETE FROM task_signals WHERE bot_id=%s AND owner_id=%s AND task_id=%s AND state='pending'""",
            (*ai.owner[:2], doc.id),
        )
    return token


def copies(vault: Path, identifier: UUID) -> set[Path]:
    # The search index deliberately omits conflicts and duplicate UUIDs.
    matches = set()
    for root, _, names in walk_active(vault):
        for name in names:
            if not name.lower().endswith(".md"):
                continue
            path = (root / name).relative_to(vault)
            raw = read_document(vault, path)
            if not raw.removeprefix(b"\xef\xbb\xbf").startswith((b"---\n", b"---\r\n")):
                continue
            try:
                fields, _ = frontmatter(raw)
                if fields.get("id") and UUID(str(fields["id"])) == identifier:
                    matches.add(path)
            except (ValueError, TypeError, YAMLError, AttributeError, RecursionError):
                if identifier.hex.encode() in raw.lower().replace(b"-", b""):
                    raise OSError("Unverified identity") from None
    return matches


def process(
    ai: AI, topic: str, message: int, token: UUID | None, action: str
) -> tuple[Entry, list[UUID]]:
    with psycopg.connect(ai.session.database) as db:
        ai.lock(db)
        mode, _ = privacy_mode(db, *ai.owner[:2])
        if not chat_policy.ready(db, ai):
            return Entry(chat_policy.PAUSED), []
        if action == "list":
            rows = db.execute(
                """SELECT token,path FROM chat_deletions WHERE bot_id=%s AND owner_id=%s
                AND private=%s AND contents IS NOT NULL AND expires>%s ORDER BY expires DESC,token LIMIT 11 OFFSET %s""",
                (*ai.owner[:2], mode, ai.clock(), (message - 1) * 10),
            ).fetchall()
            if not rows:
                return Entry("В корзине нет файлов на этой странице."), []
            paths = ["Корзина · 90 дней с момента удаления"]
            buttons = []
            for n, (restore_id, path_name) in enumerate(rows[:10], 1):
                paths.append(f"{n}. " + fit(path_name, 320))
                buttons.append([button(f"Восстановить {n}", restore_id, "restore")])
            if len(rows) > 10:
                paths.append(f"Следующая страница · /trash {message + 1}")
            return Entry(
                "\n".join(paths), InlineKeyboardMarkup(inline_keyboard=buttons)
            ), [r[0] for r in rows[:10]]
        docs = scan(db, ai.session).documents
        targets: list[list[str]] = []
        if token:
            row = db.execute(
                """SELECT items,path,contents FROM chat_deletions WHERE token=%s AND bot_id=%s AND owner_id=%s
                AND private=%s AND message_id=%s AND expires>%s FOR UPDATE""",
                (token, *ai.owner[:2], mode, message, ai.clock()),
            ).fetchone()
            if not row:
                return Entry(dialogues.STALE), []
            if row[2]:
                path = Path(row[1])
                identifier = UUID(row[0][0])
                db.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                    (str(identifier),),
                )
                if action != "restore" or copies(ai.session.vault, identifier):
                    return Entry("Файл уже существует. Проверьте версии."), []
                if path.parent.parts:
                    publish_file(ai.session.vault, path, row[2])
                else:
                    replace_document(ai.session.vault, path, None, row[2])
                doc = scan(db, ai.session).documents.get(identifier)
                if (
                    not doc
                    or doc.path != path
                    or copies(ai.session.vault, identifier) != {path}
                    or read_document(ai.session.vault, path) != row[2]
                ):
                    return Entry(
                        "Не удалось подтвердить восстановление. Проверьте версии. Копия в корзине сохранена."
                    ), []
                if doc.kind == "task":
                    reconcile(
                        db, *ai.owner[:2], read_task(ai.session.vault, path), ai.clock()
                    )
                db.execute("DELETE FROM chat_deletions WHERE token=%s", (token,))
                return Entry(f"Восстановлено · {path}"), []
            db.execute("DELETE FROM chat_deletions WHERE token=%s", (token,))
            if action == "cancel":
                return Entry("Удаление отменено."), []
            targets = row[0]
            if action.isdigit() and 1 <= int(action) <= len(targets):
                targets.pop(int(action) - 1)
            elif action not in ("confirm", "0"):
                return Entry(dialogues.STALE), []
        elif not topic:
            return Entry(
                "Укажите проект. Например, «Удали всё по проекту Базилик»."
            ), []
        available: dict[str, tuple[str, str]] = {}
        projects = {
            str(d.id)
            for d in docs.values()
            if d.private == mode and d.kind == "project" and topic in d.title.casefold()
        }
        for doc in sorted(docs.values(), key=lambda d: str(d.path)):
            if doc.private != mode:
                continue
            key = str(doc.id)
            available[key] = (doc.version, str(doc.path))
            names = (
                f"{doc.path} {doc.title} {doc.body} {doc.fields.get('sb_projects', '')}"
            )
            links = doc.fields.get("project_ids")
            if not token and (
                topic in names.casefold()
                or isinstance(links, list)
                and projects.intersection(map(str, links))
            ):
                targets.append([key, doc.version])
        for key, title, revision, match in db.execute(
            """SELECT d.id,d.title,d.revision,EXISTS(SELECT FROM chat_turns t WHERE t.conversation=d.id
                AND strpos(lower(t.question),%s)>0)
                FROM chat_dialogues d WHERE d.bot_id=%s AND d.owner_id=%s AND d.private=%s ORDER BY d.position""",
            (topic, *ai.owner[:2], mode),
        ):
            version = f"dialogue-{revision}"
            label = f"Диалог · {title} · {key.hex[:8]}"
            available[str(key)] = (version, label)
            if not token and (match or topic in label.casefold()):
                targets.append([str(key), version])
        if not targets:
            return Entry("В этом режиме нет выбранных объектов."), []
        if len(targets) > 30:
            return Entry("Больше 30 объектов. Уточните название проекта."), []
        confirm = action == "confirm"
        options = []
        lines = []
        bindings = []
        new = uuid4()
        retry = []
        selected = []
        for index, (item, expected) in enumerate(targets, 1):
            current, name = available.get(item, ("", "Объект недоступен"))
            label = f"{index}. {name}"
            if current != expected:
                lines.append(label + " · версия изменилась или недоступна, пропуск")
                continue
            if not confirm:
                lines.append(label)
                selected.append([item, expected])
                options.append([button(f"Исключить {index}", new, str(len(selected)))])
                continue
            identifier = UUID(item)
            if expected.startswith("dialogue-"):
                dialogues.remove(db, identifier, ai)
                lines.append(label + " · удалён")
            else:
                try:
                    receipt = trash(db, ai, docs[identifier])
                except OSError:
                    lines.append(label + " · запись не подтверждена")
                    retry.append([item, expected])
                else:
                    bindings.append(receipt)
                    options.append(
                        [button(f"Восстановить {index}", receipt, "restore")]
                    )
                    lines.append(label + " · в корзине")
        if not confirm and not selected:
            return Entry("\n".join(lines)), []
        if confirm:
            header = "Результат удаления. Файлы в корзине доступны 90 дней."
        else:
            header = "Проверьте состав. Удалятся указанные диалоги целиком и файлы Markdown. Вложения, спорные версии и другой режим исключены. Файлы попадут в корзину /trash на 90 дней. Сообщения Telegram, данные у провайдеров, резервные копии до ротации и расходы сохранятся."
            options.append(
                [
                    button("Подтвердить удаление", new, "confirm"),
                    button("Отмена", new, "cancel"),
                ]
            )
        if not confirm or retry:
            if retry:
                options.append([button("Сверить оставшиеся", new, "0")])
            bindings.append(new)
            db.execute(
                """INSERT INTO chat_deletions(token,bot_id,owner_id,private,expires,items)
                VALUES (%s,%s,%s,%s,%s,%s)""",
                (
                    new,
                    *ai.owner[:2],
                    mode,
                    ai.clock() + timedelta(minutes=15),
                    Jsonb(retry or selected),
                ),
            )
        text = header + "\n" + "\n".join(lines)
        if not confirm and len(text.encode("utf-16-le")) > 7400:
            return Entry("Список слишком длинный. Уточните проект."), []
        return Entry(
            text, InlineKeyboardMarkup(inline_keyboard=options) if options else None
        ), bindings


async def handle(
    bot: Bot,
    ai: AI,
    topic: str = "",
    message: int = 0,
    token: UUID | None = None,
    action: str = "",
) -> None:
    try:
        entry, tokens = await asyncio.to_thread(
            process, ai, topic.strip(' «»".').casefold(), message, token, action
        )
    except OSError:
        await bot.send_message(
            ai.session.owner_id,
            "Не удалось проверить файлы. Сверьте версии в Obsidian.",
        )
        return
    try:
        sent = await bot.send_message(
            ai.session.owner_id,
            entry.text,
            reply_markup=entry.markup,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except TelegramAPIError:
        # A fresh /trash listing can bind restore buttons again.
        return

    def bind() -> None:
        with psycopg.connect(ai.session.database) as db:
            db.execute(
                "UPDATE chat_deletions SET message_id=%s WHERE token=ANY(%s::uuid[])",
                (sent.message_id, tokens),
            )

    if tokens:
        await asyncio.to_thread(bind)
