"""Durable comparisons and explicit publication of new source versions."""

import asyncio
import re
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4, uuid5

import psycopg
from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from second_brain import material_policy
from second_brain.article_access import grant
from second_brain.article_documents import Receipt, check_name
from second_brain.article_paths import IMAGES
from second_brain.notes import Note, read_note, source_address
from second_brain.privacy import privacy_mode, shareable
from second_brain.source_matches import CLOSED, INVALID, finish_match, match_receipt
from second_brain.source_versions import (
    HISTORY,
    archive,
    article_changes,
    blocks,
    check_files,
    combine,
    compare,
    folder_visible,
    history,
    number,
    original_body,
    references,
    relocate,
    restored,
    web_version,
)
from second_brain.sources import METADATA_ONLY
from second_brain.task_versions import Connection, TaskSession
from second_brain.task_write import replace_document
from second_brain.tasks import frontmatter
from second_brain.vault import publish_file, read_document


def buttons(token: UUID, **options: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=text, callback_data=f"ver:{token.hex}:{action}")]
            for action, text in options.items()
        ]
    )


def request_check(
    db: Connection,
    session: TaskSession,
    note: Note,
    query_id: str,
    matched: UUID | None = None,
) -> Receipt:
    request_id = uuid5(matched or note.identifier, query_id)
    db.execute(
        "SELECT 1 FROM article_jobs WHERE note_id=%s FOR UPDATE", (note.identifier,)
    )
    previous = db.execute(
        "SELECT token,state,receipt FROM source_revisions WHERE request_id=%s",
        (request_id,),
    ).fetchone()
    if previous:
        if previous[1] == "review":
            return Receipt(
                note.lock + "Сравнение готово.", buttons(previous[0], page0="Сравнить")
            )
        return Receipt(previous[2] or "Проверка уже принята.")
    permission = grant(db, session.vault, note.identifier, bookmark=True)
    fields, _ = frontmatter(note.raw)
    if (
        not permission
        or note.forwarded
        or fields.get("url") != frontmatter(original(db, note).encode())[0].get("url")
    ):
        return CLOSED
    if matched and (
        waiting := db.execute(
            "SELECT token FROM source_revisions WHERE matched=%s AND state='review'",
            (matched,),
        ).fetchone()
    ):
        return Receipt("Сравнение готово.", buttons(waiting[0], page0="Сравнить"))
    token = uuid4()
    private = note.private or privacy_mode(db, session.bot_id, session.owner_id)[0]
    if db.execute(
        "SELECT 1 FROM source_revisions WHERE note_id=%s AND state IN ('queued','fetching','publishing','resume')",
        (note.identifier,),
    ).fetchone():
        return Receipt(note.lock + "Проверка уже принята.")
    if not private and not folder_visible(session.vault, HISTORY / note.identifier.hex):
        return CLOSED
    db.execute(
        """UPDATE source_revisions SET state='superseded'
        WHERE note_id=%s AND state IN ('review','scope') AND scope IN ('auto','text','images')
        AND matched IS NOT DISTINCT FROM %s""",
        (note.identifier, matched),
    )
    db.execute(
        """INSERT INTO source_revisions(token,note_id,matched,permission,state,scope,expected,request_id)
        VALUES(%s,%s,%s,%s,%s,'auto',%s,%s)""",
        (
            token,
            note.identifier,
            matched,
            permission,
            "scope" if private else "queued",
            note.raw.decode(),
            request_id,
        ),
    )
    if private:
        options = {"text": "Только текст"}
        if (
            material_policy.WEB_IMAGES
            and fields.get("source_kind") not in METADATA_ONLY
        ):
            options["images"] = "Текст и изображения"
        options["cancel"] = "Отмена"
        return Receipt(
            f"🔒 Разрешить одну проверку обновления?\n{str(fields['url'])[:1750]}",
            buttons(token, **options),
        )
    return Receipt("Проверю обновление и покажу разницу.")


def summary_button(identifier: UUID) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text="Конспект", callback_data=f"sm:open:{identifier.hex}"
    )


def controls(identifier: UUID) -> InlineKeyboardMarkup:
    options = buttons(
        identifier, check="Проверить обновление", history="История версий"
    )
    if material_policy.SOURCE_SUMMARIES:
        options.inline_keyboard.append([summary_button(identifier)])
    return options


def original(db: Connection, note: Note) -> str:
    row = db.execute(
        "SELECT content FROM article_jobs WHERE note_id=%s AND NOT partial AND previous IS NULL",
        (note.identifier,),
    ).fetchone()
    if not row or not row[0]:
        raise ValueError("Missing original")
    return str(row[0])


def finish(
    db: Connection,
    token: UUID,
    matched: UUID | None,
    receipt: str,
    *,
    saved: Note | None = None,
    vault: Path | None = None,
    declined: bool = False,
) -> Receipt:
    db.execute(
        "UPDATE source_revisions SET state='done',receipt=%s WHERE token=%s",
        (receipt, token),
    )
    db.execute("DELETE FROM revision_files WHERE token=%s", (token,))
    if matched:
        if not db.execute(
            "SELECT 1 FROM source_matches WHERE note_id=%s AND state='pending' FOR UPDATE",
            (matched,),
        ).fetchone():
            return CLOSED
        plan = db.execute(
            """SELECT 1 FROM telegram_captures WHERE note_id=%s AND
            (article_plan->>'comment'<>'' OR article_plan->>'task'<>'')""",
            (matched,),
        ).fetchone()
        if plan:
            if saved and vault:
                db.execute(
                    "UPDATE source_matches SET version=%s,token=%s WHERE note_id=%s",
                    (saved.version, uuid4(), matched),
                )
                choice = match_receipt(db, vault, matched)
                if choice:
                    return Receipt(receipt + "\n" + choice.text, choice.markup)
            return Receipt(receipt + " Вернитесь к плану для привязки.")
        finish_match(db, matched, receipt)
        if saved:
            db.execute(
                "UPDATE source_matches SET state='updated' WHERE note_id=%s", (matched,)
            )
    record = db.execute(
        "SELECT note_id,scope FROM source_revisions WHERE token=%s", (token,)
    ).fetchone()
    if record and (record[1] == "retry" or record[1].startswith("late")):
        return Receipt(
            receipt, finish_forward(db, record[0], record[1], bool(saved), declined)
        )
    return Receipt(receipt, controls(record[0]) if record else None)


def review(
    db: Connection,
    session: TaskSession,
    token: UUID,
    note: Note,
    candidate: str,
    matched: UUID | None,
) -> Receipt:
    base = original(db, note)
    text, manual = compare(db, session, note, base, candidate)
    if not text:
        return finish(
            db, token, matched, note.lock + "Нет изменений. Текущая версия сохранена."
        )
    row = db.execute(
        "UPDATE source_revisions SET state='review',candidate=%s,evidence=%s,snapshot=%s,source_path=%s WHERE token=%s RETURNING scope",
        (candidate, text, snapshot(db, session, note, token), str(note.path), token),
    ).fetchone()
    if row and (changes := article_changes(base, candidate, row[0])):
        if manual:
            changes += "\nЕсть ваши правки. Проверьте их в разделе «Подробнее»."
        return Receipt(
            f"{note.lock}Обновить статью?\n\n{changes}",
            buttons(
                token, save="Подтвердить обновление", page0="Подробнее", cancel="Отмена"
            ),
        )
    return review_page(db, token, text, 0)


def review_page(db: Connection, token: UUID, text: str, page: int) -> Receipt:
    scope = db.execute(
        "SELECT scope FROM source_revisions WHERE token=%s", (token,)
    ).fetchone()
    label = (
        "Подтвердить восстановление"
        if scope and scope[0].startswith("restore")
        else "Подтвердить обновление"
    )
    if scope and scope[0] == "retry":
        label = "Добавить вложения"
    elif scope and scope[0].startswith("late"):
        label = "Добавить к альбому"
    start = page * 2000
    if start >= len(text):
        return CLOSED
    options = {}
    if start:
        options[f"page{page - 1}"] = "Назад"
    if start + 2000 < len(text):
        options[f"page{page + 1}"] = "Далее"
    else:
        options["save"] = label
    options["cancel"] = "Отмена"
    return Receipt(text[start : start + 2000], buttons(token, **options))


async def process_revision(
    db: Connection, bot: Bot, owner: int, vault: Path, database: str, now: datetime
) -> bool:
    from second_brain.articles import retrieve

    row = await asyncio.to_thread(
        lambda: db.execute(
            """SELECT token,note_id,permission,scope,matched,state FROM source_revisions
        JOIN telegram_captures USING(note_id) WHERE bot_id=%s AND chat_id=%s AND state IN ('queued','interrupted','resume') LIMIT 1""",
            (bot.id, owner),
        ).fetchone()
    )
    if not row:
        return False
    token, identifier, permission, scope, matched, state = row
    session = TaskSession(database, vault, bot.id, owner)
    if matched and not await asyncio.to_thread(
        pending_match, db, session, matched, identifier
    ):
        await asyncio.to_thread(
            db.execute,
            "UPDATE source_revisions SET state='superseded' WHERE token=%s",
            (token,),
        )
        return False
    if state == "resume":
        result = await asyncio.to_thread(install, session, token)
        await result.send(bot, owner, database)
        return True
    if state == "interrupted":

        def interrupted() -> Receipt:
            with db.transaction():
                return finish(
                    db, token, matched, "Загрузка прервана. Повторите попытку вручную."
                )

        result = await asyncio.to_thread(interrupted)
        await result.send(bot, owner, database)
        return True
    claimed = await asyncio.to_thread(
        db.execute,
        "UPDATE source_revisions SET state='fetching' WHERE token=%s AND state='queued'",
        (token,),
    )
    if not claimed.rowcount:
        return False

    def permitted() -> bool:
        return bool(
            grant(db, vault, identifier, bookmark=True) == permission
            and (not matched or pending_match(db, session, matched, identifier))
            and (scope != "auto" or folder_visible(vault, HISTORY / identifier.hex))
        )

    try:
        note = await asyncio.to_thread(read_note, db, session, identifier, article=True)
        if scope == "retry" or scope.startswith("late"):
            from second_brain.forward_files import receive

            if await asyncio.to_thread(permitted):
                await receive(bot, db, vault, identifier)
            if await asyncio.to_thread(permitted):
                result = await asyncio.to_thread(
                    prepare_forward, db, session, token, note, now, scope
                )
            else:
                result = await asyncio.to_thread(finish, db, token, None, CLOSED.text)
        else:
            fields, _ = frontmatter(note.raw)
            article, reason = await retrieve(
                str(fields["url"]),
                str(fields.get("source_kind", "article")),
                scope,
                identifier,
                permitted,
            )

            def prepare() -> Receipt:
                with db.transaction():
                    if not article or not permitted():
                        return finish(
                            db,
                            token,
                            matched,
                            note.lock
                            + "Не удалось получить обновление. "
                            + (reason or CLOSED.text),
                        )
                    candidate = web_version(note, article, scope, now)
                    for name, data in article.images.values():
                        path = IMAGES / identifier.hex / Path(name).name
                        db.execute(
                            "INSERT INTO revision_files(token,path,data) VALUES(%s,%s,%b) ON CONFLICT DO NOTHING",
                            (token, str(path), data),
                        )
                    return review(db, session, token, note, candidate, matched)

            result = await asyncio.to_thread(prepare)
    except INVALID:
        result = await asyncio.to_thread(finish, db, token, matched, CLOSED.text)
    await result.send(bot, owner, database)
    return True


def choose_revision(
    session: TaskSession, data: str, now: datetime, query_id: str
) -> Receipt:
    _, key, action = data.split(":")
    token = UUID(key)
    try:
        with psycopg.connect(session.database) as db:
            if action in ("late", "decline"):
                return late_decision(db, session, token, action, query_id)
            if action.startswith(("history", "read", "cite", "ref", "restore")):
                return browse(
                    db,
                    session,
                    read_note(db, session, token, article=True),
                    action,
                    now,
                )
            if action == "check":
                return request_check(
                    db, session, read_note(db, session, token, article=True), query_id
                )
            row = db.execute(
                """SELECT note_id,matched,permission,state,expected,candidate,receipt,evidence,snapshot,source_path FROM source_revisions
                JOIN telegram_captures USING(note_id) WHERE token=%s AND bot_id=%s AND chat_id=%s FOR UPDATE OF source_revisions""",
                (token, session.bot_id, session.owner_id),
            ).fetchone()
            if not row:
                return CLOSED
            (
                identifier,
                matched,
                permission,
                state,
                expected,
                candidate,
                receipt,
                evidence,
                previous,
                path,
            ) = row
            note = read_note(db, session, identifier, article=True)
            if state == "done":
                return Receipt(receipt)
            if matched and not pending_match(db, session, matched, identifier):
                return CLOSED
            current = grant(db, session.vault, identifier, bookmark=True)
            if state == "scope":
                if action == "cancel":
                    return finish(db, token, matched, "🔒 Проверка отменена.")
                if (
                    action not in ("text", "images")
                    or current != permission
                    or (
                        action == "images"
                        and (
                            not material_policy.WEB_IMAGES
                            or frontmatter(note.raw)[0].get("source_kind")
                            in METADATA_ONLY
                        )
                    )
                ):
                    return CLOSED
                db.execute(
                    "UPDATE source_revisions SET scope=%s,state='queued' WHERE token=%s",
                    (action, token),
                )
                return Receipt("🔒 Проверю обновление в выбранном объёме.")
            if state == "stale" and action == "again" and current:
                fresh = uuid4()
                db.execute(
                    "UPDATE source_revisions SET token=%s,permission=%s,expected=%s WHERE token=%s",
                    (fresh, current, note.raw.decode(), token),
                )
                candidate = relocate(candidate, Path(path), note.path)
                return review(db, session, fresh, note, candidate, matched)
            if state != "review" or not candidate:
                return CLOSED
            if action == "cancel":
                return finish(
                    db,
                    token,
                    matched,
                    note.lock + "Обновление отменено.",
                    declined=True,
                )
            if action != "save" and not action.startswith("page"):
                return CLOSED
            base = original(db, note)
            if (
                note.raw != expected.encode()
                or current != permission
                or str(note.path) != path
                or previous != snapshot(db, session, note, token)
                or compare(db, session, note, base, candidate).details != evidence
            ):
                db.execute(
                    "UPDATE source_revisions SET state='stale' WHERE token=%s", (token,)
                )
                return Receipt(
                    "Сравнение устарело. Оба варианта сохранены.",
                    buttons(token, again="Сравнить заново"),
                )
            if action.startswith("page"):
                return review_page(db, token, evidence, int(action[4:]))
            if (
                number(frontmatter(candidate.encode())[0])
                != number(frontmatter(note.raw)[0]) + 1
            ):
                return CLOSED
            relocate(candidate, note.path, note.path)
            raw = combine(note, base, candidate)
            db.execute(
                "UPDATE source_revisions SET updated=%s,state='publishing' WHERE token=%s",
                (raw.decode(), token),
            )
        # The authorization and both byte sequences are durable before the first write.
        return install(session, token)
    except INVALID:
        if action == "save":
            with psycopg.connect(session.database) as db:
                db.execute(
                    """UPDATE source_revisions r SET state='stale' FROM telegram_captures c
                    WHERE r.note_id=c.note_id AND c.bot_id=%s AND c.chat_id=%s AND token=%s AND state='review'""",
                    (session.bot_id, session.owner_id, token),
                )
        return CLOSED


def browse(
    db: Connection, session: TaskSession, note: Note, action: str, now: datetime
) -> Receipt:
    identifier = note.identifier
    private = privacy_mode(db, session.bot_id, session.owner_id)[0]
    versions = history(session.vault, note, private)
    active = number(frontmatter(note.raw)[0])
    if action.startswith("history"):
        start = int(action[7:] or 0)
        options = {}
        lines = [note.lock + "История версий"]
        for version in sorted(versions, reverse=True)[start : start + 10]:
            fields, body = frontmatter(versions[version])
            try:
                status = f"Файлов доступно — {check_files(session.vault, fields, body, identifier, private)}"
            except INVALID:
                status = "Есть недоступные файлы"
            lines.append(
                f"{version} · {str(fields.get('saved_at', ''))[:19]} · {status}"
            )
            options[f"read{version}"] = "Версия " + str(version)
        if start + 10 < len(versions):
            options[f"history{start + 10}"] = "Далее"
        if not versions:
            return Receipt("Здесь пока только закладка.")
        return Receipt("\n".join(lines), buttons(identifier, **options))
    match = re.fullmatch(r"(read|cite|ref|restore)(\d+)(?:-([0-9a-f]+))?", action)
    if not match:
        return CLOSED
    version = int(match[2])
    if version not in versions:
        return Receipt("Редакция недоступна. Проверьте историю и доступ.")
    raw = versions[version]
    fields, body = frontmatter(raw)
    if match[1] == "restore" and version < active:
        token = uuid4()
        permission = grant(db, session.vault, identifier, bookmark=True)
        if not permission:
            return CLOSED
        candidate = restored(session.vault, note, raw, now)
        db.execute(
            """INSERT INTO source_revisions(token,note_id,permission,state,scope,expected)
            VALUES(%s,%s,%s,'review',%s,%s)""",
            (token, identifier, permission, f"restore{version}", note.raw.decode()),
        )
        return review(db, session, token, note, candidate, None)
    if note.article and not material_policy.SOURCE_SUMMARIES:
        options = {"history": "История версий"}
        if version < active:
            options[f"restore{version}"] = "Восстановить"
        url = source_address(fields.get("url"))
        return Receipt(
            f"{note.lock}Версия {version}\n\n" + (url or "Ссылка недоступна"),
            buttons(identifier, **options),
        )
    passages = blocks(original_body(fields, body))
    if match[1] == "cite":
        text = passages.get(match[3])
        options = {f"read{version}": "Открыть версию"}
        return Receipt(
            note.lock
            + (text[:2000] if text else "Точный блок утрачен или неоднозначен."),
            buttons(identifier, **options),
        )
    from second_brain.article_access import allowed

    claims: dict[str, tuple[str, str]] = {}
    if (
        not private
        and not note.private
        and allowed(db, session.vault, identifier, bookmark=True)
    ):
        try:
            claims = references(session.vault, identifier, raw)
        except INVALID:
            pass
    if match[1] == "ref":
        from second_brain.summary_source import clean

        address = match[3]
        claim = claims.get(address)
        if claim is None:
            # Previously sent buttons only identified the paragraph.
            claim = next((c for c in claims.values() if c[0] == address), None)
        if not claim:
            return CLOSED
        block, quote = claim
        paragraph = clean(passages.get(block, ""))
        offset = max(0, paragraph.find(quote) - 500)
        return Receipt(
            f"Версия {version} · {block}\n\n"
            + (
                paragraph[offset : offset + 1800]
                if quote in paragraph
                else "Точный блок утрачен или неоднозначен."
            ),
            buttons(identifier, **{f"read{version}": "Открыть версию"}),
        )
    start = int(match[3] or 0)
    options = {
        f"cite{version}-{key}": f"Цитата {i}"
        for i, key in enumerate(
            list(passages)[start * 10 : start * 10 + 10], start * 10 + 1
        )
    }
    for i, block in enumerate(
        list(claims)[start * 10 : start * 10 + 10], start * 10 + 1
    ):
        options[f"ref{version}-{block}"] = f"Из конспекта {i}"
    if (
        len(body) > (start + 1) * 1800
        or max(len(passages), len(claims)) > (start + 1) * 10
    ):
        options[f"read{version}-{start + 1}"] = "Далее"
    if version < active:
        options[f"restore{version}"] = "Восстановить"
    options["history"] = "История версий"
    return Receipt(
        f"{note.lock}Версия {version}\n{body[start * 1800 : start * 1800 + 1800]}",
        buttons(identifier, **options),
    )


def late_decision(
    db: Connection, session: TaskSession, token: UUID, action: str, query_id: str
) -> Receipt:
    row = db.execute(
        """SELECT a.note_id,a.message_id,a.post,a.private,a.expected,a.reply_to FROM forward_additions a
        JOIN telegram_captures USING(note_id) WHERE bot_id=%s AND chat_id=%s AND a.token=%s FOR UPDATE OF a""",
        (session.bot_id, session.owner_id, token),
    ).fetchone()
    if not row:
        return CLOSED
    identifier, message_id, post, private, expected, reply = row
    note = read_note(db, session, identifier, article=True)
    if action == "decline":
        if db.execute(
            "SELECT 1 FROM source_revisions WHERE note_id=%s AND scope=%s AND state <> 'done'",
            (identifier, f"late{message_id}"),
        ).fetchone():
            return Receipt("Завершите сравнение дополнения.")
        db.execute("UPDATE forward_additions SET token=NULL WHERE token=%s", (token,))
        return Receipt("Дополнение отменено.")
    fields, _ = frontmatter(note.raw)
    if (
        private != note.private
        or (expected and note.version != expected)
        or (
            reply
            and not shareable(
                db, session.vault, session.bot_id, session.owner_id, reply
            )
        )
        or not note.forwarded
    ):
        return CLOSED
    if not all(post.get(k) == fields.get(k) for k in ("channel_id", "channel")) or (
        not post.get("channel_id")
        and (not post["author"] or post["author"] != fields.get("author"))
    ):
        return Receipt(
            "Источники различаются или неизвестны. Дополнение оставлено отдельно."
        )
    request_id = uuid5(token, query_id)
    if db.execute(
        "SELECT 1 FROM source_revisions WHERE request_id=%s AND state='done'",
        (request_id,),
    ).fetchone():
        return Receipt(
            "Для новой попытки снова нажмите «Сравнить дополнение».",
            buttons(token, late="Сравнить дополнение", decline="Отмена"),
        )
    return queue_forward(db, session, note, message_id, request_id)


def pending_forward(db: Connection, identifier: UUID) -> Receipt | None:
    row = db.execute(
        """SELECT token,state FROM source_revisions WHERE note_id=%s AND state<>'done'
        AND (scope='retry' OR scope LIKE 'late%%')""",
        (identifier,),
    ).fetchone()
    if not row:
        return None
    token, state = row
    if state == "review":
        return Receipt("Сравнение готово.", buttons(token, page0="Открыть сравнение"))
    if state == "stale":
        return Receipt("Сравнение устарело.", buttons(token, again="Сравнить заново"))
    return Receipt("Дополнение уже принято. Дождитесь сравнения.")


def queue_forward(
    db: Connection,
    session: TaskSession,
    note: Note,
    message_id: int | None = None,
    request_id: UUID | None = None,
) -> Receipt:
    identifier = note.identifier
    permission = grant(db, session.vault, identifier, bookmark=True)
    if not permission or not note.forwarded:
        return CLOSED
    db.execute("SELECT 1 FROM article_jobs WHERE note_id=%s FOR UPDATE", (identifier,))
    if pending := pending_forward(db, identifier):
        return pending
    if message_id is not None:
        db.execute(
            """INSERT INTO forward_parts(note_id,message_id,post,attachment,reply_to)
            SELECT note_id,message_id,post,attachment,reply_to FROM forward_additions WHERE note_id=%s AND message_id=%s""",
            (identifier, message_id),
        )
    else:
        db.execute(
            "UPDATE forward_parts SET reason=NULL WHERE note_id=%s AND path IS NULL",
            (identifier,),
        )
    db.execute(
        """INSERT INTO source_revisions(token,note_id,permission,state,scope,expected,request_id)
        VALUES(%s,%s,%s,'queued',%s,%s,%s)""",
        (
            uuid4(),
            identifier,
            permission,
            f"late{message_id}" if message_id else "retry",
            note.raw.decode(),
            request_id,
        ),
    )
    return Receipt(note.lock + "Проверю дополнение к публикации.")


def prepare_forward(
    db: Connection,
    session: TaskSession,
    token: UUID,
    note: Note,
    now: datetime,
    scope: str,
) -> Receipt:
    from second_brain.forwards import forward_body
    from second_brain.source_matches import forward_fingerprints
    from second_brain.source_versions import render

    identifier = note.identifier
    with db.transaction():
        fields, _ = frontmatter(original(db, note).encode())
        fields.update(forward_fingerprints(db, identifier))
        candidate = render(
            identifier, fields, forward_body(db, identifier), number(fields) + 1, now
        )
        db.execute(
            "INSERT INTO revision_files(token,path,data) SELECT %s,path,data FROM article_images WHERE note_id=%s",
            (token, identifier),
        )
        if (
            scope == "retry"
            and not db.execute(
                "SELECT 1 FROM revision_files WHERE token=%s", (token,)
            ).fetchone()
        ):
            return finish(db, token, None, note.lock + "Файлы по-прежнему недоступны.")
        return review(db, session, token, note, candidate, None)


def finish_forward(
    db: Connection, identifier: UUID, scope: str, saved: bool, declined: bool
) -> InlineKeyboardMarkup | None:
    from second_brain.forward_files import UNAVAILABLE
    from second_brain.forwards import forward_controls

    if not saved:
        if scope.startswith("late"):
            db.execute(
                "DELETE FROM forward_parts WHERE note_id=%s AND message_id=%s",
                (identifier, int(scope[4:])),
            )
        db.execute(
            """UPDATE forward_parts SET path=NULL,embed=NULL,size=NULL,digest=NULL,reason=%s
            WHERE note_id=%s AND path IN(SELECT path FROM article_images WHERE note_id=%s)""",
            (UNAVAILABLE, identifier, identifier),
        )
    db.execute("DELETE FROM article_images WHERE note_id=%s", (identifier,))
    db.execute("UPDATE article_jobs SET choice=NULL WHERE note_id=%s", (identifier,))
    if db.execute(
        "SELECT 1 FROM forward_parts WHERE note_id=%s AND reason IS NOT NULL",
        (identifier,),
    ).fetchone():
        db.execute(
            "UPDATE article_jobs SET choice=%s WHERE note_id=%s", (uuid4(), identifier)
        )
    if scope.startswith("late"):
        key = (identifier, int(scope[4:]))
        if saved or declined:
            db.execute(
                "UPDATE forward_additions SET token=NULL WHERE note_id=%s AND message_id=%s",
                key,
            )
        else:
            # The staged part is disposable, the owner's outstanding addition is not.
            pending = db.execute(
                "SELECT token FROM forward_additions WHERE note_id=%s AND message_id=%s",
                key,
            ).fetchone()
            if pending and pending[0]:
                return buttons(pending[0], late="Сравнить дополнение", decline="Отмена")
    return forward_controls(db, identifier)


def snapshot(db: Connection, session: TaskSession, note: Note, token: UUID) -> str:
    vault = session.vault
    if not note.private and not folder_visible(vault, HISTORY / note.identifier.hex):
        raise ValueError("Restricted history")
    check_files(vault, *frontmatter(note.raw), note.identifier, note.private)
    digest = sha256()
    for path, raw in archive(vault, note, original(db, note)).items():
        digest.update(str(path).encode())
        digest.update(raw)
    row = db.execute(
        "SELECT scope FROM source_revisions WHERE token=%s", (token,)
    ).fetchone()
    if row and row[0].startswith("restore"):
        old = history(vault, note, note.private)[int(row[0][7:])]
        check_files(vault, *frontmatter(old), note.identifier, note.private)
        digest.update(old)
    return digest.hexdigest()


def install(session: TaskSession, token: UUID) -> Receipt:
    vault = session.vault
    try:
        with psycopg.connect(session.database) as db:
            row = db.execute(
                """SELECT note_id,matched,permission,expected,candidate,updated,source_path,snapshot,evidence,scope FROM source_revisions
                JOIN telegram_captures USING(note_id) WHERE token=%s AND bot_id=%s AND chat_id=%s AND state IN ('publishing','resume')
                FOR UPDATE OF source_revisions""",
                (token, session.bot_id, session.owner_id),
            ).fetchone()
            if not row:
                return CLOSED
            (
                identifier,
                matched,
                permission,
                expected,
                candidate,
                updated,
                path,
                previous,
                evidence,
                scope,
            ) = row
            note = read_note(db, session, identifier, article=True)
            if matched and not pending_match(db, session, matched, identifier):
                raise ValueError("Choice changed")
            base = original(db, note)
            raw = updated.encode()
            before = note._replace(raw=expected.encode())
            if (
                note.raw not in (before.raw, raw)
                or str(note.path) != path
                or snapshot(db, session, before, token) != previous
            ):
                raise ValueError("Stale comparison")
            pending = note.raw != raw
            if pending and (
                grant(db, vault, identifier, bookmark=True) != permission
                or compare(db, session, note, base, candidate).details != evidence
            ):
                raise ValueError("Stale authorization")
            files: dict[Path, bytes] = {}
            if note.private:
                files[HISTORY / identifier.hex / ".private"] = b""
            files.update(archive(vault, before, base))
            for name, data in db.execute(
                "SELECT path,data FROM revision_files WHERE token=%s",
                (token,),
                binary=True,
            ):
                if note.private:
                    files[Path(name).parent / ".private"] = b""
                files[Path(name)] = data
            for target, document in files.items():
                check_name(vault, target)
                publish_file(vault, target, document, create=pending)
            check_files(vault, *frontmatter(raw), identifier, note.private)
            if pending:
                if (
                    grant(db, vault, identifier, bookmark=True) != permission
                    and not (
                        note.private
                        and grant(db, vault, identifier, bookmark=True, own_marker=True)
                        == permission
                    )
                ) or snapshot(db, session, before, token) != previous:
                    raise ValueError("Access changed")
                for target, document in files.items():
                    publish_file(vault, target, document, create=False)
                replace_document(vault, note.path, before.raw, raw)
            if read_document(vault, note.path) != raw:
                raise OSError("Unverified revision")
            changes = article_changes(base, candidate, scope)
            receipt = (
                f"{note.lock}Статья обновлена\n\n{changes}"
                if changes
                else f"{note.lock}Сохранена версия {number(frontmatter(raw)[0])}."
            )
            db.execute(
                "UPDATE article_jobs SET content=%s,path=%s,choice=NULL,receipt=%s,warning=%s,bookmark=false WHERE note_id=%s",
                (
                    candidate,
                    str(note.path),
                    receipt,
                    "reason" in frontmatter(raw)[0],
                    identifier,
                ),
            )
            if matched:
                db.execute(
                    "UPDATE article_jobs SET warning=%s,bookmark=false WHERE note_id=%s",
                    ("reason" in frontmatter(raw)[0], matched),
                )
            if material_policy.SOURCE_SUMMARIES and not scope.startswith("restore"):
                from second_brain.summaries import enqueue

                receipt += enqueue(db, vault, identifier, matched)
            return finish(
                db, token, matched, receipt, saved=note._replace(raw=raw), vault=vault
            )
    except INVALID as exc:
        with psycopg.connect(session.database) as db:
            state = "publishing" if isinstance(exc, OSError) else "stale"
            db.execute(
                "UPDATE source_revisions SET state=%s WHERE token=%s", (state, token)
            )
        return Receipt(
            "Обновление не подтверждено. Проверьте доступ и версии файлов. После сверки перезапустите бота."
        )


def pending_match(
    db: Connection, session: TaskSession, matched: UUID, identifier: UUID
) -> bool:
    from second_brain.article_access import allowed

    row = db.execute(
        "SELECT 1 FROM source_matches WHERE note_id=%s AND target=%s AND state='pending' FOR UPDATE",
        (matched, identifier),
    ).fetchone()
    return bool(
        row
        and (
            privacy_mode(db, session.bot_id, session.owner_id)[0]
            or allowed(db, session.vault, matched)
        )
    )
