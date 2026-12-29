"""Resolve a repeated source locally, keeping the input distinct from its target."""

from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from ruamel.yaml.error import YAMLError

from second_brain.article_access import allowed
from second_brain.article_content import text_digest
from second_brain.article_documents import (
    Progress,
    Receipt,
    publish_results,
    with_comment,
)
from second_brain.material_actions import thought_options
from second_brain.note_chat import page
from second_brain.note_reminders import reminder
from second_brain.notes import Note, material_label, read_note
from second_brain.privacy import privacy_mode
from second_brain.task_versions import Connection, TaskSession
from second_brain.task_write import replace_document
from second_brain.tasks import InvalidTask, frontmatter, schedule
from second_brain.vault import read_document, walk_active

TRACKING = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content"}
INVALID = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    YAMLError,
    OverflowError,
    RecursionError,
)
CLOSED = Receipt("Выбор недоступен. Проверьте доступ и версию материала.")


def address(url: str) -> str:
    """Filter raw fields without decoding, sorting or discarding fragments."""
    base, marker, fragment = url.partition("#")
    path, separator, query = base.partition("?")
    if not separator:
        return url
    kept = [item for item in query.split("&") if item.partition("=")[0] not in TRACKING]
    return path + ("?" + "&".join(kept) if kept else "") + marker + fragment


def candidate(
    db: Connection,
    session: TaskSession,
    identifier: UUID,
    *,
    match_private: bool | None = None,
) -> Note | None:
    try:
        return read_note(
            db, session, identifier, article=True, match_private=match_private
        )
    except INVALID:
        return None


def post_key(post: dict[str, object]) -> str:
    if post.get("channel_id") and post.get("post_id"):
        return f"{post['channel_id']}:{post['post_id']}"
    return ""


def forward_fingerprints(db: Connection, identifier: UUID) -> dict[str, object]:
    rows = db.execute(
        """SELECT post,attachment,digest FROM forward_parts WHERE note_id=%s ORDER BY message_id""",
        (identifier,),
    ).fetchall()
    return {
        "source_digest": text_digest(
            "\n\n".join(post["text"] for post, _, _ in rows if post["text"])
        ),
        "attachment_digests": [
            digest or "" for _, attachment, digest in rows if attachment
        ],
        "publication_ids": [key for post, _, _ in rows if (key := post_key(post))],
        "source_files": dict(
            db.execute(
                "SELECT path,digest FROM forward_parts WHERE note_id=%s AND path IS NOT NULL",
                (identifier,),
            ).fetchall()
        ),
    }


def matches_edition(
    fields: dict[str, object], url: str, digest: object, post_ids: set[str]
) -> bool:
    return bool(
        (url and address(str(fields.get("url", ""))) == address(url))
        or (digest and fields.get("source_digest") == digest)
        or post_key(fields) in post_ids
        or isinstance(ids := fields.get("publication_ids"), list)
        and post_ids.intersection(ids)
    )


def find_match(db: Connection, vault: Path, identifier: UUID) -> str | None:
    row = db.execute(
        """SELECT bot_id,chat_id,url,private,content,scope FROM article_jobs JOIN telegram_captures USING(note_id)
           WHERE note_id=%s AND previous IS NULL AND NOT EXISTS
           (SELECT FROM source_matches WHERE note_id=%s)""",
        (identifier, identifier),
    ).fetchone()
    if not row:
        return None
    bot, owner, url, private, content, scope = row
    digest = frontmatter(content.encode())[0].get("source_digest") if content else None
    post_ids = set()
    if scope == "forward":
        post_ids = {
            key
            for (post,) in db.execute(
                "SELECT post FROM forward_parts WHERE note_id=%s", (identifier,)
            )
            if (key := post_key(post))
        }
    if not (url or digest or post_ids):
        return None
    if not private and not allowed(db, vault, identifier, report=True):
        return None
    session = TaskSession("", vault, bot, owner)
    found: list[Note] = []
    for folder, dirs, names in walk_active(vault):
        if folder == vault and ".trash" in dirs:
            dirs.remove(".trash")
        for name in names:
            if not name.lower().endswith(".md"):
                continue
            try:
                fields, _ = frontmatter(
                    read_document(vault, (folder / name).relative_to(vault))
                )
                prior = fields.get("sb_merged", [])
                if not matches_edition(fields, url, digest, post_ids) and not (
                    isinstance(prior, list)
                    and any(
                        isinstance(edition, dict)
                        and matches_edition(edition, url, digest, post_ids)
                        for edition in prior
                    )
                ):
                    continue
                target = UUID(str(fields["id"]))
            except INVALID:
                continue
            if target == identifier or not (
                note := candidate(db, session, target, match_private=private)
            ):
                continue
            found.append(note)
    if not found:
        return None
    selected = found[0] if len(found) == 1 else None
    receipt = "Совпадение. Выберите действие."
    with db.transaction():
        db.execute(
            """INSERT INTO source_matches(note_id,token,candidates,target,version)
               VALUES(%s,%s,%s,%s,%s)""",
            (
                identifier,
                uuid4(),
                [item.identifier for item in found],
                selected and selected.identifier,
                selected and selected.version,
            ),
        )
        db.execute(
            "UPDATE article_jobs SET receipt=%s WHERE note_id=%s", (receipt, identifier)
        )
    return receipt


def choices(token: UUID, actions: dict[str, str]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=label, callback_data=f"match:{token.hex}:{action}"
                )
            ]
            for action, label in actions.items()
        ]
    )


def compare(saved: dict[str, object], content: str | None) -> str:
    if "source_digest" not in saved and saved.get("type") != "bookmark":
        return "Совпадение источника. Редакция неизвестна. Сравните вручную."
    if not content:
        return (
            "Совпадение по идентификатору публикации."
            if saved.get("type") == "forward"
            else "Совпадение по адресу."
        )
    incoming, _ = frontmatter(content.encode())
    if not incoming.get("source_digest") or incoming["source_digest"] != saved.get(
        "source_digest"
    ):
        return "Совпадение по адресу. Сравните текст вручную."
    before, after = saved.get("attachment_digests"), incoming.get("attachment_digests")
    if (
        not isinstance(before, list)
        or not isinstance(after, list)
        or not all(isinstance(item, str) and item for item in before + after)
    ):
        files = "Есть пропуски. Сравните вложения вручную."
    elif before == after:
        files = "Вложения и порядок совпадают." if before else "Вложений нет."
    elif sorted(before) == sorted(after):
        files = "Изменился порядок вложений."
    else:
        files = (
            f"Состав вложений отличается. Было {len(before)}, получено {len(after)}."
        )
    return "Совпадение. Текст совпадает. " + files


def match_receipt(
    db: Connection, vault: Path, identifier: UUID, *, refresh: bool = False
) -> Receipt | None:
    row = db.execute(
        """SELECT bot_id,chat_id,token,target,version,url,state,candidates,content,article_plan,receipt,private FROM source_matches
           JOIN telegram_captures USING(note_id) JOIN article_jobs USING(note_id)
           WHERE note_id=%s AND state <> 'copy'""",
        (identifier,),
    ).fetchone()
    if not row:
        return None
    (
        bot,
        owner,
        token,
        target,
        version,
        url,
        state,
        candidates,
        content,
        plan,
        receipt,
        private,
    ) = row
    session = TaskSession("", vault, bot, owner)
    if private and not privacy_mode(db, bot, owner)[0]:
        return Receipt(
            "🔒 Для просмотра включите /private_on.",
            choices(token, {"review": "Выбрать действие"}),
        )
    if not private and not allowed(db, vault, identifier):
        return CLOSED
    if not target:
        options = {
            f"select{i}": item.path.stem[:60]
            for i, key in enumerate(candidates)
            if (item := candidate(db, session, key))
        }
        if not options:
            return CLOSED
        return Receipt("Выберите сохранённый материал.", choices(token, options))
    note = candidate(db, session, target)
    if not note:
        return CLOSED
    if state in ("matched", "linking", "updated"):
        return Receipt(receipt or "Привязка принята.")
    if private != note.private:
        return CLOSED
    changed = version != note.version
    if changed:
        if not refresh:
            return Receipt(
                "Материал изменился.", choices(token, {"review": "Сравнить заново"})
            )
        token = uuid4()
        db.execute(
            "UPDATE source_matches SET version=%s,token=%s WHERE note_id=%s AND state='pending'",
            (note.version, token, identifier),
        )
    fields, _ = frontmatter(note.raw)
    actions = {
        "open": material_label(note.forwarded),
        "thought": "Добавить мысль",
        "task": "Создать задачу",
        "copy": "Сохранить отдельную копию",
    }
    if fields.get("url") and not note.forwarded:
        actions["check"] = "Проверить обновление"
    details = ""
    if plan and (plan.get("comment") or plan.get("task")):
        details = f"\n\nПривязать к «{note.path.name}»?"
        if plan["comment"]:
            kind = (
                "Отдельная заметка" if plan["separate"] else "Комментарий в материале"
            )
            details += f"\n{kind} · {plan['comment']}"
        if plan["task"]:
            details += (
                f"\nЗадача · {plan['task']}\n{schedule(plan['timing']).describe()}"
            )
        actions["link"] = "Подтвердить привязку"
    return Receipt(
        ("Материал изменился. Проверьте выбор заново.\n" if changed else "")
        + f"{note.lock}{compare(fields, content)} · {note.path.name}\nСохранено · {fields.get('url') or 'адрес неизвестен'}\nПолучено · {url or 'адрес неизвестен'}{details}",
        choices(token, actions),
    )


def choose_match(
    session: TaskSession, data: str, now: datetime, zone: str, query_id: str
) -> Receipt:
    _, token, action = data.split(":")
    with psycopg.connect(session.database) as db:
        row = db.execute(
            """SELECT note_id,target,version,state,candidates,article_plan FROM source_matches JOIN telegram_captures USING(note_id)
               WHERE bot_id=%s AND chat_id=%s AND token=%s FOR UPDATE OF source_matches""",
            (session.bot_id, session.owner_id, UUID(token)),
        ).fetchone()
        if not row:
            return CLOSED
        identifier, target, version, state, candidates, plan = row
        current = match_receipt(db, session.vault, identifier, refresh=True)
        if state == "copy":
            status = db.execute(
                "SELECT receipt FROM article_jobs WHERE note_id=%s", (identifier,)
            ).fetchone()
            if (
                not allowed(
                    db, session.vault, identifier, bookmark=bool(status and status[0])
                )
                and not privacy_mode(db, session.bot_id, session.owner_id)[0]
            ):
                return CLOSED
            return Receipt(
                status[0] if status and status[0] else "Отдельная копия принята."
            )
        if (
            not current
            or state != "pending"
            or not current.markup
            or action == "review"
        ):
            return current or CLOSED
        if not any(
            button.callback_data == data
            for group in current.markup.inline_keyboard
            for button in group
        ):
            # Refreshing a changed target issues new buttons. Never replay
            # an action authorized against the previous version.
            return current
        if not target:
            selected = candidate(db, session, candidates[int(action[6:])])
            if not selected:
                return CLOSED
            db.execute(
                "UPDATE source_matches SET target=%s,version=%s,token=%s WHERE note_id=%s",
                (selected.identifier, selected.version, uuid4(), identifier),
            )
            return match_receipt(db, session.vault, identifier) or CLOSED
        note = candidate(db, session, target)
        if not note or note.version != version:
            return CLOSED
        if action == "check":
            from second_brain.source_revisions import request_check

            return request_check(db, session, note, query_id, identifier)
        if action in ("copy", "link"):
            state = "copy" if action == "copy" else "linking"
            db.execute(
                "UPDATE source_matches SET state=%s WHERE note_id=%s",
                (state, identifier),
            )
            db.execute(
                "UPDATE article_jobs SET receipt=NULL,notified=false WHERE note_id=%s",
                (identifier,),
            )
            return Receipt(
                "Отдельная копия принята." if action == "copy" else "Привязка принята."
            )
        if action in ("open", "thought", "task"):
            if plan and (plan.get("comment") or plan.get("task")):
                if action != "open":
                    return Receipt(
                        "Проверьте поручение и мысль из плана.\n" + current.text,
                        choices(UUID(token), {"link": "Подтвердить привязку"}),
                    )
            else:
                finish_match(db, identifier, "Оставлен найденный материал.")
            if action == "task":
                view = reminder(db, session, target, "remind", now, zone)
            elif action == "thought":
                view = thought_options(note)
            else:
                view = page(db, note, 0, article=not note.forwarded)
            return Receipt(
                view.text,
                view.markup if isinstance(view.markup, InlineKeyboardMarkup) else None,
            )
        return CLOSED


def finish_match(db: Connection, identifier: UUID, receipt: str) -> None:
    db.execute(
        """UPDATE source_matches SET state=CASE WHEN EXISTS(
            SELECT 1 FROM source_revisions r WHERE r.matched=source_matches.note_id
            AND r.state='done' AND r.updated IS NOT NULL) THEN 'updated' ELSE 'matched' END
            WHERE note_id=%s""",
        (identifier,),
    )
    db.execute("DELETE FROM article_images WHERE note_id=%s", (identifier,))
    db.execute(
        "UPDATE article_jobs SET receipt=%s,path=NULL,content=NULL,verified='{}' WHERE note_id=%s",
        (receipt, identifier),
    )
    db.execute(
        "UPDATE telegram_captures SET pending_text=NULL,answered=true WHERE note_id=%s",
        (identifier,),
    )


def link_plan(db: Connection, vault: Path, identifier: UUID, now: datetime) -> str:
    row = db.execute(
        """SELECT bot_id,chat_id,target,version,verified,private FROM source_matches
           JOIN telegram_captures USING(note_id) JOIN article_jobs USING(note_id)
           WHERE note_id=%s AND state='linking'""",
        (identifier,),
    ).fetchone()
    assert row
    bot, owner, target, version, verified, private = row
    session = TaskSession("", vault, bot, owner)
    progress = Progress(db, vault, identifier, verified)
    try:
        note = candidate(db, session, target)
        if not note or not private and not allowed(db, vault, identifier):
            raise OSError("Access changed")
        if note.private and not private:
            raise OSError("Private target")
        addition = with_comment(db, identifier, "").encode()
        if addition and private and not note.private:
            raise OSError("Private comment")
        expected = note.raw
        if note.version == version:
            if addition:
                expected += addition
                replace_document(vault, note.path, note.raw, expected)
        elif (
            not addition
            or not expected.endswith(addition)
            or note._replace(raw=expected.removesuffix(addition)).version != version
        ):
            raise OSError("Source changed")
        if read_document(vault, note.path) != expected:
            raise OSError("Unverified comment")
        publish_results(progress, note.path, expected, source_id=target)
        if read_document(vault, note.path) != expected or not candidate(
            db, session, target
        ):
            raise OSError("Source changed")
        with db.transaction():
            progress.schedule(now)
            receipt = "\n".join(
                [note.lock + "Оставлен найденный материал.", *progress.saved]
            )
            finish_match(db, identifier, receipt)
        return receipt
    except (OSError, InvalidTask):
        receipt = "Привязка не подтверждена. Проверьте доступ и версии файлов, затем перезапустите бота."
        db.execute(
            "UPDATE article_jobs SET receipt=%s,partial=true WHERE note_id=%s",
            (receipt, identifier),
        )
        return receipt
