"""Durable per-edition summaries. Network waits never hold a transaction."""

import asyncio
import re
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4, uuid5

import psycopg
from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from psycopg.types.json import Jsonb

from second_brain import material_policy
from second_brain.ai import AI, STATES, dollars
from second_brain.article_access import allowed
from second_brain.article_documents import Receipt, check_identity
from second_brain.bulk import grouped
from second_brain.material_card import material_card
from second_brain.notes import button
from second_brain.source_matches import INVALID
from second_brain.summary_evidence import INSTRUCTIONS, checked, problems, render
from second_brain.summary_quality import alternative, current, passage, quality_button
from second_brain.summary_review import (
    ReviewState,
    compare,
    control,
    linked,
    regenerate,
    review,
)
from second_brain.summary_source import Source, chunks, source
from second_brain.task_versions import Connection, TaskSession
from second_brain.tasks import frontmatter
from second_brain.undo import record_creation
from second_brain.vault import publish_file


def initialize_summaries(db: Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS summary_settings (
            bot_id bigint,owner_id bigint,test boolean NOT NULL, available boolean NOT NULL,preview boolean NOT NULL DEFAULT false,
            PRIMARY KEY(bot_id,owner_id)
        );
        CREATE TABLE IF NOT EXISTS source_summaries (
            id uuid PRIMARY KEY, bot_id bigint,owner_id bigint,test boolean,
            source_id uuid NOT NULL,origin uuid NOT NULL, version int NOT NULL,digest text NOT NULL,
            state text NOT NULL DEFAULT 'waiting', base text,jobs uuid[] NOT NULL,
            access_epoch bigint NOT NULL, parts jsonb NOT NULL DEFAULT '[]', model text,direct boolean NOT NULL DEFAULT false,
            position bigint GENERATED ALWAYS AS IDENTITY
        );
        CREATE TABLE IF NOT EXISTS summary_feedback (
            summary uuid PRIMARY KEY REFERENCES source_summaries,
            revision int NOT NULL DEFAULT 0, useful boolean, prompt uuid UNIQUE,
            detail text, message_id bigint NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS summary_opinions (
            summary uuid REFERENCES source_summaries, ordinal int,
            job uuid UNIQUE NOT NULL, model text NOT NULL, price numeric NOT NULL,
            accepted boolean NOT NULL DEFAULT false, PRIMARY KEY(summary,ordinal)
        );
        ALTER TABLE source_summaries
            DROP CONSTRAINT IF EXISTS source_summaries_bot_id_owner_id_test_source_id_version_key,
            ADD COLUMN IF NOT EXISTS parent uuid,
            ADD COLUMN IF NOT EXISTS file_id uuid,
            ADD COLUMN IF NOT EXISTS quote_revision bigint,
            ADD COLUMN IF NOT EXISTS review text,
            ADD COLUMN IF NOT EXISTS snapshot text,
            ADD COLUMN IF NOT EXISTS previous text,
            ADD COLUMN IF NOT EXISTS writing text;
        CREATE UNIQUE INDEX IF NOT EXISTS active_first_summary
            ON source_summaries(bot_id,owner_id,test,source_id,version)
            WHERE parent IS NULL AND state NOT IN ('cancelled','stale');
        DROP INDEX IF EXISTS first_summary
    """)


def configure_summaries(ai: AI) -> None:
    with psycopg.connect(ai.session.database) as db:
        state = ai.lock(db)
        db.execute(
            """INSERT INTO summary_settings VALUES (%s,%s,%s,%s)
          ON CONFLICT(bot_id,owner_id) DO UPDATE SET test=excluded.test,available=excluded.available""",
            (
                *ai.owner,
                material_policy.SOURCE_SUMMARIES
                and ai.connected(state._replace(enabled=True, failure="")),
            ),
        )

        if not material_policy.SOURCE_SUMMARIES:
            # Leave delivered files, unsettled attempts and their budget records intact.
            db.execute(
                """UPDATE source_summaries SET state='cancelled'
                WHERE bot_id=%s AND owner_id=%s AND test=%s
                AND state IN ('waiting','running','paused','temporary','key','approval','approved','budget','preview')""",
                ai.owner,
            )
            db.execute(
                """UPDATE ai_jobs SET state='cancelled',blocked=NULL
                WHERE bot_id=%s AND owner_id=%s AND test=%s AND kind IN ('summary','verify')
                AND state IN ('waiting','approval','approved','temporary','key')""",
                ai.owner,
            )


def enqueue_after_save(
    db: Connection, vault: Path, identifier: UUID, receipt: str
) -> str:
    if reason := enqueue(db, vault, identifier):
        receipt += reason
        db.execute(
            "UPDATE article_jobs SET receipt=%s WHERE note_id=%s",
            (receipt, identifier),
        )
    return receipt


def enqueue(
    db: Connection,
    vault: Path,
    identifier: UUID,
    origin: UUID | None = None,
    *,
    quote: tuple[int, str] | None = None,
    expected: str | None = None,
) -> str:
    row = db.execute(
        """SELECT s.bot_id,s.owner_id,s.test,a.access_epoch,j.bookmark FROM telegram_captures t JOIN article_jobs j USING(note_id)
        JOIN summary_settings s ON s.bot_id=t.bot_id AND s.owner_id=t.chat_id
        JOIN ai_accounts a ON (a.bot_id,a.owner_id,a.test)=(s.bot_id,s.owner_id,s.test)
        WHERE t.note_id=%s AND s.available AND a.enabled AND a.failure='' AND NOT t.private""",
        (identifier,),
    ).fetchone()
    if not row or (origin and not allowed(db, vault, origin)):
        return CLOSED.text if quote else ""
    if row[4]:
        return "\nНет текста для конспекта."
    try:
        material = source(db, TaskSession("", vault, *row[:2]), identifier)
    except INVALID:
        return CLOSED.text if quote else ""
    if expected and material.digest != expected:
        return CLOSED.text
    if (
        not quote
        and db.execute(
            """SELECT 1 FROM source_summaries WHERE bot_id=%s AND owner_id=%s AND test=%s
        AND source_id=%s AND version=%s""",
            (*row[:3], identifier, material.version),
        ).fetchone()
    ):
        return ""
    if not material.blocks:
        return "\nНет текста для конспекта."
    key = uuid4()
    db.execute(
        """INSERT INTO source_summaries(id,bot_id,owner_id,test,access_epoch,source_id,origin,version,digest,jobs,direct,quote_revision,model)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
        (
            key,
            *row[:4],
            identifier,
            origin or identifier,
            material.version,
            material.digest,
            [uuid5(key, str(i)) for i, _ in enumerate(chunks(material.blocks))],
            quote is not None,
            *(quote or (None, None)),
        ),
    )
    return ""


def write(db: Connection, ai: AI, key: UUID, material: Source, base: str) -> str:
    vault = ai.session.vault
    try:
        check_identity(vault, material.path, key)
        base = linked(vault, material, base)
        publish_file(vault, material.path, base.encode())
        state = "ready"
    except OSError:
        state = "disk"
    with db.transaction():
        db.execute(
            "UPDATE source_summaries SET state=%s,base=%s WHERE id=%s",
            (state, base, key),
        )
        if (
            state == "ready"
            and db.execute(
                """SELECT 1 FROM source_summaries s JOIN capture_creations c ON s.origin=c.item
            WHERE s.id=%s AND s.version=1 AND s.parent IS NULL AND s.source_id=s.origin
            AND c.kind='material' AND c.state='created' AND NOT s.direct""",
                (key,),
            ).fetchone()
        ):
            record_creation(
                db,
                material.note.identifier,
                key,
                "summary",
                material.path,
                base.encode(),
            )
    return state


def run(ai: AI) -> Receipt | None:
    if not material_policy.SOURCE_SUMMARIES:
        return None
    with psycopg.connect(ai.session.database, autocommit=True) as db:
        row = db.execute(
            """SELECT id FROM source_summaries s JOIN article_jobs a ON a.note_id=s.origin
            WHERE bot_id=%s AND owner_id=%s AND test=%s AND state IN ('waiting','running','publishing','paused')
            AND (a.notified OR a.notify_failures>0) ORDER BY direct DESC, a.period IS NOT NULL, position LIMIT 1""",
            ai.owner,
        ).fetchone()
        if not row:
            return None
        key = row[0]
        # Session lock survives commits, is released on disconnect and does not
        # block cancellation, accounting or Telegram updates while waiting for AI.
        locked = db.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,0))", (key.hex,)
        ).fetchone()
        if not locked or not locked[0]:
            return None
        row = db.execute(
            """SELECT source_id,digest,jobs,base,parts,model,direct,state,origin,
            parent,file_id,quote_revision FROM source_summaries WHERE id=%s AND state IN ('waiting','running','publishing','paused')""",
            (key,),
        ).fetchone()
        if not row:
            return None
        (
            identifier,
            digest,
            jobs,
            base,
            parts,
            model,
            direct,
            state,
            origin,
            parent,
            file_id,
            quote_revision,
        ) = row

        def response() -> Receipt:
            if not direct and grouped(db, origin):
                return Receipt("")
            result = summary_menu(ai, f"sm:card:{key.hex}")
            if direct or parent or origin != identifier or result == CLOSED:
                return result
            return material_card(db, origin, result, summary=True)

        def current_summary() -> bool:
            # Serialize only the local publication phase with Stop and Undo.
            db.execute(
                "SELECT pg_advisory_lock(hashtextextended(%s,0))", (str(origin),)
            )
            return bool(
                db.execute(
                    "SELECT 1 FROM source_summaries WHERE id=%s AND state<>'cancelled'",
                    (key,),
                ).fetchone()
            )

        if not direct and not base and ai.paused():
            db.execute(
                "UPDATE source_summaries SET state='paused' WHERE id=%s AND state<>'cancelled'",
                (key,),
            )
            return None

        def permitted(conn: Connection) -> bool:
            return (
                source(conn, ai.session, identifier).digest == str(digest)
                and (origin == identifier or allowed(conn, ai.session.vault, origin))
                and conn.execute(
                    """SELECT 1 FROM source_summaries s JOIN ai_accounts a USING(bot_id,owner_id,test)
                    WHERE id=%s AND state <> 'cancelled' AND s.access_epoch=a.access_epoch
                    AND (quote_revision IS NULL OR quote_revision=a.revision)""",
                    (key,),
                ).fetchone()
                is not None
            )

        try:
            material = source(db, ai.session, identifier)
            if material.digest != digest:
                raise ValueError("Changed source")
            if not base:
                with db.transaction():
                    account = ai.lock(db)
                    choice = ai.model(account, "summary")
                if (
                    (quote_revision is not None and quote_revision != account.revision)
                    or model
                    and (not choice or model != choice.name)
                ):
                    db.execute(
                        "UPDATE source_summaries SET state='stale' WHERE id=%s", (key,)
                    )
                    return Receipt(STATUS["stale"])
                if not db.execute(
                    "UPDATE source_summaries SET state='running' WHERE id=%s AND state=%s",
                    (key, state),
                ).rowcount:
                    return None
                index = len(parts)
                sections = chunks(material.blocks)
                part = sections[index]
                result = ai.ask(
                    jobs[index],
                    "summary",
                    {"kind": material.kind, "blocks": part},
                    INSTRUCTIONS,
                    permitted,
                    background=not direct,
                )
                if not current_summary():
                    return Receipt("")
                if result.value is None:
                    db.execute(
                        "UPDATE source_summaries SET state=%s WHERE id=%s",
                        (result.status, key),
                    )
                    if result.status in ("running", "paused"):
                        return None
                    return response()
                attempt = db.execute(
                    "SELECT model FROM ai_attempts WHERE job=%s LIMIT 1", (jobs[index],)
                ).fetchone()
                assert attempt
                if model and model != attempt[0] or not permitted(db):
                    raise ValueError("Changed policy")
                model = attempt[0]
                parts.append(
                    checked(result.value, part, material.blocks, material.kind)
                )
                if len(parts) < len(jobs):
                    db.execute(
                        "UPDATE source_summaries SET state='waiting',parts=%s,model=%s WHERE id=%s",
                        (Jsonb(parts), model, key),
                    )
                    return Receipt("")
                if not any(p["claims"] for p in parts):
                    db.execute(
                        "UPDATE source_summaries SET state='invalid',parts=%s,model=%s WHERE id=%s",
                        (Jsonb(parts), model, key),
                    )
                    return response()
                # Assembly is local and free. Persist exact proposed bytes before disk I/O.
                base = render(ai, file_id or key, material, parts, model)
                db.execute(
                    "UPDATE source_summaries SET state='publishing',base=%s,parts=%s,model=%s WHERE id=%s",
                    (base, Jsonb([{"issues": problems(parts)}]), model, key),
                )
            elif not current_summary():
                return Receipt("")
            if not permitted(db) or not ai.current(jobs[-1]):
                raise ValueError("Changed source")
            material = source(db, ai.session, identifier)
            if material.digest != digest:
                raise ValueError("Changed source")
            setting = db.execute(
                "SELECT preview FROM summary_settings WHERE bot_id=%s AND owner_id=%s",
                ai.owner[:2],
            ).fetchone()
            if (
                (setting and setting[0])
                or parent
                or compare(db, ai, material, base, parent)
            ):
                db.execute(
                    "UPDATE source_summaries SET state='preview' WHERE id=%s", (key,)
                )
            else:
                if (
                    write(db, ai, key, material, base) == "ready"
                    and not direct
                    and grouped(db, origin)
                ):
                    return Receipt("")
        except INVALID:
            if not db.execute(
                "UPDATE source_summaries SET state='denied' WHERE id=%s AND state<>'cancelled'",
                (key,),
            ).rowcount:
                return Receipt("")
            return CLOSED
        return response()


async def process_summary(bot: Bot, ai: AI) -> bool:
    receipt = await asyncio.to_thread(run, ai)
    if not receipt:
        return False
    await receipt.send(bot, ai.session.owner_id, ai.session.database)
    return True


STATUS = {
    **STATES,
    "disk": "Ошибка записи · проверьте свободное место и имя файла",
    "preview": "Предпросмотр",
    "replaced": "Заменён",
    "publishing": "Запись",
    "invalid": "Нужна проверка",
    "ready": "Конспект готов",
}
CLOSED = Receipt("Проверьте доступ и версию материала.")


def queue(db: Connection, ai: AI, start: int) -> Receipt:
    lines = ["Конспекты"]
    rows = []
    for i, (key, identifier, digest, state) in enumerate(
        db.execute(
            """SELECT id,source_id,digest,state FROM source_summaries
           WHERE bot_id=%s AND owner_id=%s AND test=%s ORDER BY position DESC LIMIT 11 OFFSET %s""",
            (*ai.owner, start),
        ),
        start + 1,
    ):
        if i > start + 10:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="Далее", callback_data=f"sm:queue:{start + 10}"
                    )
                ]
            )
            break
        try:
            material = source(db, ai.session, identifier)
        except INVALID:
            continue
        if material.digest != digest:
            continue
        lines.append(f"{i}. {material.title[:80]} · {STATUS[state]}")
        rows.append([control(f"Открыть конспект {i}", "card", key)])
    if start:
        rows.append(
            [
                InlineKeyboardButton(
                    text="Назад", callback_data=f"sm:queue:{max(0, start - 10)}"
                )
            ]
        )
    return Receipt(
        "\n".join(lines) if rows else "Нет доступных конспектов.",
        InlineKeyboardMarkup(inline_keyboard=rows) if rows else None,
    )


def summary_menu(ai: AI, data: str) -> Receipt:
    if not material_policy.SOURCE_SUMMARIES:
        return CLOSED
    with psycopg.connect(ai.session.database) as db:
        if data in ("sm:preview:0", "sm:preview:1"):
            db.execute(
                "UPDATE summary_settings SET preview=%s WHERE bot_id=%s AND owner_id=%s",
                (data.endswith("1"), *ai.owner[:2]),
            )
            return Receipt(
                "Предпросмотр включён."
                if data.endswith("1")
                else "Предпросмотр выключен."
            )
        if browse := re.fullmatch(r"sm:queue(?::(\d{1,8}))?", data):
            return queue(db, ai, int(browse[1] or "0"))
        match = re.fullmatch(
            r"sm:(card|read|cite|issue|compare|merge|accept|both|dismiss|finish|page|again|pay|save|resume|cancel|open|start)([a-f0-9]{0,20}):([a-f0-9]{32})",
            data,
        )
        if not match or (
            match[1] in ("read", "cite", "issue")
            and match[2]
            and not match[2].isdigit()
        ):
            return CLOSED
        action, key = match[1], UUID(match[3])
        account = ai.lock(db)
        if action in ("open", "start"):
            try:
                subject = source(db, ai.session, key)
            except INVALID:
                return CLOSED
            previous = db.execute(
                """SELECT id,state,origin FROM source_summaries WHERE bot_id=%s AND owner_id=%s AND test=%s
               AND source_id=%s AND version=%s ORDER BY (state='ready') DESC, position DESC LIMIT 1""",
                (*ai.owner, key, subject.version),
            ).fetchone()
            if previous and previous[1] not in ("cancelled", "stale"):
                key = previous[0]
                action = "card"
            else:
                origin = previous[2] if previous else key
                if origin != key and not allowed(db, ai.session.vault, origin):
                    return CLOSED
                if not subject.blocks:
                    return Receipt("Нет текста для конспекта.")
                if not ai.connected(account):
                    return Receipt("AI отключён.")
                parts = chunks(subject.blocks)
                model = ai.model(account, "summary")
                if not model or (price := model.price(model.max_input, 1024)) is None:
                    return Receipt("Нет модели или тарифа.")
                quote = account.revision, model.name
                stamp = uuid5(key, repr((quote, subject.digest, price, previous))).hex[
                    :16
                ]
                if action == "open":
                    return Receipt(
                        f"Версия {subject.version} · {subject.scope} · {model.name} · до {dollars(price * len(parts), exact=True)}",
                        InlineKeyboardMarkup(
                            inline_keyboard=[
                                [control("Создать конспект", "start" + stamp, key)]
                            ]
                        ),
                    )
                if match[2] != stamp:
                    return CLOSED
                reason = enqueue(
                    db,
                    ai.session.vault,
                    key,
                    origin,
                    quote=quote,
                    expected=subject.digest,
                )
                return Receipt(reason or "Конспект в очереди.")
        row = db.execute(
            """SELECT source_id,digest,jobs,base,state,parts,origin,parent,review,snapshot,previous,writing FROM source_summaries
           WHERE bot_id=%s AND owner_id=%s AND test=%s AND id=%s FOR UPDATE""",
            (*ai.owner, key),
        ).fetchone()
        if not row:
            return CLOSED
        (
            identifier,
            digest,
            jobs,
            base,
            state,
            parts,
            origin,
        ) = row[:7]
        saved = ReviewState(*row[7:])
        count = len(parts)
        try:
            material = source(db, ai.session, identifier)
            if material.digest != digest or (
                origin != identifier and not allowed(db, ai.session.vault, origin)
            ):
                return CLOSED
            if state == "invalid":
                issues = problems(parts)
                if action == "issue":
                    return issue_page(db, ai, key, int(match[2] or 0))
                spent, _ = costs(db, jobs)
                rows = [[button("Оригинал", "open", identifier)]]
                if any(i["block"] for i in issues):
                    rows.append([control("Показать фрагмент", "issue", key)])
                return Receipt(
                    f"Нужна проверка · нет подтверждённых утверждений. Версия {material.version} · {material.scope} · {dollars(spent, exact=True)}"
                    + reasons(issues),
                    InlineKeyboardMarkup(inline_keyboard=rows),
                )
            if state not in ("ready", "preview", "disk"):
                options = []
                if state in (
                    "budget",
                    "paused",
                    "temporary",
                    "key",
                    "disabled",
                    "unavailable",
                    "approval",
                ):
                    if action == "resume":
                        db.execute(
                            "UPDATE source_summaries SET state='waiting',direct=true WHERE id=%s",
                            (key,),
                        )
                        return Receipt("Конспект в очереди.")
                    options.append([control("Продолжить конспект", "resume", key)])
                if state in (
                    "waiting",
                    "paused",
                    "budget",
                    "approval",
                    "temporary",
                    "key",
                ):
                    if action == "cancel":
                        db.execute(
                            "UPDATE source_summaries SET state='cancelled' WHERE id=%s",
                            (key,),
                        )
                        return Receipt("Конспект отменён.")
                    options.append([control("Отменить конспект", "cancel", key)])
                text = f"{material.title} · {STATUS[state]}\nОбработано частей — {count} из {len(jobs)}. Пропущены части {count + 1}–{len(jobs)}."
                if state in ("temporary", "key", "approval"):
                    text += "\nСначала откройте /ai → Очередь и проверьте попытку."
                return Receipt(
                    text,
                    InlineKeyboardMarkup(inline_keyboard=options) if options else None,
                )
            if state in ("preview", "disk") and not ai.current_locked(
                db, account, jobs[-1]
            ):
                return CLOSED
            if state == "ready" and action in ("again", "pay"):
                return regenerate(db, ai, key, material, origin, action, match[2])
            comparison = (
                compare(
                    db,
                    ai,
                    material,
                    base,
                    saved.parent,
                    saved.previous if saved.writing else None,
                )
                if state == "preview"
                else None
            )
            if comparison and action in (
                "compare",
                "page",
                "merge",
                "accept",
                "both",
                "dismiss",
                "save",
                "finish",
            ):
                response = review(
                    db,
                    ai.session.vault,
                    key,
                    material,
                    comparison,
                    action,
                    match[2],
                    saved,
                )
                if response:
                    return response
                db.commit()
                return summary_menu(ai, f"sm:finish{saved.token}:{key.hex}")
            if action == "save" and state in ("preview", "disk"):
                if match[2] != material.note.version[:16]:
                    return Receipt("Источник изменился. Откройте предпросмотр заново.")
                state = write(db, ai, key, material, base)
            return card(
                ai,
                db,
                key,
                material,
                base,
                state,
                jobs,
                action,
                int(match[2] or 0) if action in ("read", "cite", "issue") else 0,
                bool(comparison),
                saved.token if saved.writing else None,
            )
        except INVALID:
            return CLOSED


def costs(db: Connection, jobs: list[UUID]) -> tuple[Decimal, Decimal]:
    totals = db.execute(
        """SELECT coalesce(sum(actual),0),coalesce(sum(upper_bound) FILTER(WHERE actual IS NULL),0)
        FROM ai_attempts WHERE job=ANY(%s)""",
        (jobs,),
    ).fetchone()
    assert totals
    return Decimal(totals[0]), Decimal(totals[1])


def reasons(issues: list[dict[str, str]]) -> str:
    return "".join(
        "\n" + reason for reason in dict.fromkeys(i["reason"] for i in issues)
    )


def issue_page(db: Connection, ai: AI, key: UUID, index: int) -> Receipt:
    summary = current(db, ai, key)
    block, reason, context = passage(summary, -index - 1)
    rows = [[control("К карточке", "card", key)]]
    if alternative(ai, ai.lock(db), summary.model):
        rows.append([quality_button("Проверить ещё раз", f"dispute{index}", key)])
    if index + 1 < len(summary.issues):
        rows.append([control("Далее", f"issue{index + 1}", key)])
    text = f"{summary.title}\n{reason}\nФрагмент {block}\n{context}"
    return Receipt(text, InlineKeyboardMarkup(inline_keyboard=rows))


def card(
    ai: AI,
    db: Connection,
    key: UUID,
    material: Source,
    base: str,
    state: str,
    jobs: list[UUID],
    action: str,
    index: int,
    comparison: bool,
    retry: str | None,
) -> Receipt:
    fields, body = frontmatter(base.encode())
    evidence = fields["evidence"]
    assert isinstance(evidence, list)
    issues = fields.get("issues", [])
    assert isinstance(issues, list)
    if action == "issue":
        return issue_page(db, ai, key, index)
    can_verify = (
        state in ("ready", "preview")
        and alternative(ai, ai.lock(db), str(fields["model"])) is not None
    )

    def citation(label: str, i: int) -> InlineKeyboardButton:
        if state != "ready":
            return control(label, f"cite{i}", key)
        address = evidence[i].get("citation", evidence[i]["block"])
        return InlineKeyboardButton(
            text=label,
            callback_data=f"ver:{material.note.identifier.hex}:ref{material.version}-{address}",
        )

    claim = evidence[0]
    rows = [[control("К карточке", "card", key)]]
    if action == "cite":
        if index >= len(evidence):
            return CLOSED
        item = evidence[index]
        paragraph = material.blocks[item["block"]]
        start = max(0, paragraph.find(item["text"]) - 500)
        text = (
            f"Версия {material.version} · {item['block']}\n\n"
            + paragraph[start : start + 1800]
        )
    elif action == "read":
        pages = [body[i : i + 700] for i in range(0, len(body), 700)]
        if index >= len(pages):
            return CLOSED
        text = f"{index + 1} из {len(pages)}\n\n" + pages[index]
        if index:
            rows.append([control("Назад", f"read{index - 1}", key)])
        if index + 1 < len(pages):
            rows.append([control("Далее", f"read{index + 1}", key)])
        for i, item in enumerate(evidence):
            if item["block"] in pages[index]:
                rows.append([citation(f"Фрагмент {i + 1}", i)])
                if can_verify:
                    rows[-1].append(
                        quality_button(f"Проверить {i + 1}", f"check{i}", key)
                    )
    else:
        cost = costs(db, jobs)[0]
        lead = (
            f"Перевод AI · {claim['translation']}"
            if "translation" in claim
            else claim["text"]
        )
        text = f"{material.title} · {STATUS[state]}\n\n{lead}\n\nОграничение — {fields['limitation']}\nВерсия {material.version} · {material.scope} · {dollars(cost, exact=True)}\n{fields['verification']}"
        rows = [
            [control("Читать конспект", "read", key)],
            [citation("Показать фрагмент", 0)],
            [button("Оригинал", "open", material.note.identifier)],
        ]
        if state in ("ready", "preview"):
            if can_verify:
                rows.append([quality_button("Проверить ещё раз", "check", key)])
            rows.append([quality_button("Оценить", "rate", key)])
        text += reasons(issues)
        if any(i["block"] for i in issues):
            rows.append([control("Спорные фрагменты", "issue", key)])
        if state == "ready":
            rows.append([control("Создать заново", "again", key)])
        if retry:
            rows.append([control("Завершить запись", "finish" + retry, key)])
        elif comparison:
            rows.append([control("Сравнить", "compare", key)])
        elif state in ("preview", "disk"):
            rows.append(
                [
                    control(
                        "Сохранить конспект"
                        if state == "preview"
                        else "Завершить запись",
                        f"save{material.note.version[:16]}",
                        key,
                    )
                ]
            )
    return Receipt(text, InlineKeyboardMarkup(inline_keyboard=rows))
