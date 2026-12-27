"""Review a mixed Telegram message before queuing any network or file operation."""

import asyncio
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import psycopg
from aiogram import Bot
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)
from psycopg.types.json import Jsonb

from second_brain import material_policy
from second_brain.article_access import allowed, grant
from second_brain.article_documents import Receipt, standalone
from second_brain.articles import ACCEPTED, accept
from second_brain.bulk import assign, grouped
from second_brain.delivery import Capture, MessageKey, register_capture
from second_brain.intent import ACTION, local_intent
from second_brain.link_collections import (
    LinkRow,
    Links,
    choices,
    edit,
    enqueue,
    extract_links,
    new_rows,
    review,
)
from second_brain.notifications import heading
from second_brain.preferences import read_preferences, reminder_preferences
from second_brain.privacy import privacy_mode
from second_brain.series import series_hint
from second_brain.source_matches import match_receipt
from second_brain.sources import FORMATS, METADATA_ONLY, identify
from second_brain.task_batches import Planning, instructions, unambiguous
from second_brain.task_planning import TaskTiming
from second_brain.task_versions import Connection, TaskSession
from second_brain.tasks import schedule

RESTRICTED = "🔒 Условия доступа изменились. Проверьте материал в хранилище."

SCOPES = {
    "bookmark": "Только ссылка",
    "text": "Только текст",
    "images": "Текст и изображения",
}


@dataclass
class Plan:
    token: str
    url: str
    private: bool
    comment: str
    task: str
    timing: dict[str, object]
    task_id: str

    uncertain: bool = False
    scope: str = "auto"
    separate: str = ""
    editing: str = ""
    warning: str = ""
    known: str | None = None
    screen: str = "review"
    source_kind: str = "article"
    rows: list[LinkRow] = field(default_factory=list)
    comment_row: int = 0
    task_row: int = 0
    page: int = 0
    access: str = ""

    @property
    def material(self) -> str:
        if self.scope == "bookmark":
            return "закладку"
        return FORMATS[self.source_kind][1]

    @property
    def task_only(self) -> bool:
        return self.screen == "standalone"

    @property
    def article_only(self) -> bool:
        return self.screen == "article"

    @property
    def material_comment(self) -> str:
        # Keep an uncertain instruction as part of the material when omitting the task.
        if self.uncertain:
            return (self.comment + "\n" + self.task).strip()
        return self.comment

    def buttons(self) -> dict[str, str]:
        if self.rows:
            return choices(self)
        buttons: dict[str, str] = {}
        scopes = {
            mode: label
            for mode, label in SCOPES.items()
            if mode != self.scope and not (self.scope == "auto" and mode == "images")
        }
        if not material_policy.WEB_IMAGES or self.source_kind in METADATA_ONLY:
            scopes.pop("images", None)
            if self.scope == "auto":
                scopes.pop("text", None)
        if not self.url:
            buttons["note"] = "Сохранить заметку"
        elif self.editing == "format":
            kind = identify(self.url)
            buttons.update(
                special=FORMATS[kind][0],
                ordinary="Обычная статья",
                bookmark="Оставить ссылку",
                back="Назад",
            )
        elif self.editing:
            if self.editing == "edit":
                if not self.task_only:
                    buttons["comment"] = "Комментарий"
                if not self.article_only:
                    buttons["wording"] = "Поручение"
                    if self.task:
                        buttons["due"] = "Срок"
                if self.screen in ("linked", "article"):
                    buttons.update(scopes)
            buttons["back"] = "Назад"
        elif self.screen == "choose":
            buttons.update(
                inline="Статья с комментарием",
                split="Статья и отдельная заметка",
                standalone="Только задача со ссылкой",
            )
        else:
            if self.article_only:
                buttons["material"] = f"Сохранить {self.material} с комментарием"
            elif self.warning:
                buttons.update(due="Уточнить срок", undated="Без срока")
            elif self.task_only:
                buttons["task"] = "Сохранить задачу со ссылкой"
            else:
                records = [self.material]
                if self.separate:
                    records.append("заметку")
                if self.task:
                    records.append("задачу")
                buttons["all"] = (
                    "Сохранить "
                    + (", ".join(records[:-1]) + " и " if len(records) > 1 else "")
                    + records[-1]
                )
            if self.task and not self.warning and not self.article_only:
                buttons["due"] = "Изменить срок"
            if self.screen == "linked":
                buttons["drop"] = "Только статья с комментарием"
            if self.screen == "review":
                if self.task:
                    buttons["material"] = f"Сохранить только {self.material}"
                    if not self.warning:
                        buttons["task"] = "Сохранить задачу со ссылкой"
                if self.comment:
                    buttons["separate"] = (
                        "В комментарий" if self.separate else "Отдельная заметка"
                    )
                buttons.update(scopes)
            if not self.task_only and identify(self.url) != "article":
                buttons["format"] = "Изменить способ"
            buttons["edit"] = "Изменить план"
            if self.screen != "review":
                buttons["back"] = "Назад"
        buttons["cancel"] = "Отмена"
        return buttons

    def preview(self) -> str:
        if self.rows:
            return review(self)
        if not self.url:
            return (
                ("🔒 " if self.private else "")
                + "Не могу выделить один адрес и одно поручение. Сохраните весь текст как заметку или пришлите материал отдельно."
            )
        if self.editing == "format":
            return "Как сохранить материал?"
        if self.editing == "edit":
            return "Что изменить в плане?"
        if self.editing:
            field = {
                "comment": "новый комментарий",
                "due": "новый срок",
                "wording": "одно поручение со сроком",
            }[self.editing]
            return f"Пришлите {field} в ответ на это сообщение."
        mode = "🔒 Приватный" if self.private else "Обычный"
        if self.screen == "choose":
            return (
                f"Что сохранить? · {mode}\n{self.url}\n\n"
                "Комментарий можно оставить в статье или сохранить в отдельной заметке со ссылкой на статью. В обоих случаях добавлю задачу.\n\n"
                "Если нужна только задача со ссылкой, комментарий не сохранится и я не обращусь к сайту."
            )
        scope = (
            "Только ссылка без загрузки"
            if self.scope == "bookmark"
            else SCOPES["text"]
            if material_policy.text_only(self.scope)
            else SCOPES["images"]
        )
        lines = [f"Проверьте план · {mode}", self.url]
        if self.task_only:
            lines.append(
                "Только задача со ссылкой. Без загрузки, статьи и комментария."
            )
        else:
            if identify(self.url) != "article":
                lines.append(FORMATS[self.source_kind][0])
            lines.append(
                scope
                if self.scope == "bookmark"
                else METADATA_ONLY.get(self.source_kind, scope)
            )
            if self.private and self.scope != "bookmark":
                lines.append("Разрешение обратиться к сайту действует один раз.")
        if self.article_only:
            return "\n".join(
                [
                    *lines,
                    f"Комментарий останется в статье · {self.material_comment}",
                    "Отдельной заметки и задачи не будет.",
                ]
            )
        if self.comment and not self.task_only:
            kind = "Отдельная заметка" if self.separate else "Комментарий в статье"
            lines.append(f"\n{kind} · {self.comment}")
        if self.uncertain:
            lines.append(
                "Это поручение? При сохранении одного материала фраза останется в комментарии."
            )
        if self.task:
            lines.extend(
                [
                    f"\nЗадача · {self.task}",
                    "",
                    self.warning
                    or schedule(self.timing).describe() + series_hint(self.timing),
                ]
            )
        return "\n".join(lines)


@dataclass(frozen=True)
class SingleLink:
    url: str


@dataclass(frozen=True)
class ReviewInput:
    url: str = ""
    text: str = ""


def article_input(message: Message) -> SingleLink | ReviewInput | Links | None:
    text = message.text or ""
    links = extract_links(text, message.entities)
    if len(links.urls) > 1:
        return links
    if any(e.type == "text_link" for e in message.entities or ()) or re.search(
        r"\]\(https?://", text, re.IGNORECASE
    ):
        return None
    match = re.search(r"https?://[^\s<>]+", text, re.IGNORECASE)
    if not match:
        return None
    head, tail = text[: match.start()], text[match.end() :]
    entities = [e for e in message.entities or () if e.type == "url"]
    if entities:
        entity = entities[0]
        if len(entities) != 1 or entity.offset * 2 != len(head.encode("utf-16-le")):
            return ReviewInput()
        try:
            url = entity.extract_from(text)
        except UnicodeError:
            return ReviewInput()
        if len(url.encode("utf-16-le")) != entity.length * 2 or not match[0].startswith(
            url
        ):
            return ReviewInput()
        tail = text[match.start() + len(url) :]
        if re.search(r"https?://", head + tail, re.IGNORECASE):
            return ReviewInput()
    else:
        if len(re.findall(r"https?://", text, re.IGNORECASE)) != 1:
            return ReviewInput()
        url = match[0].rstrip(".,;:!?…")
    for left, right in ("()", "[]", "<>", "«»", '""'):
        if not head.rstrip().endswith(left):
            continue
        if tail.lstrip().startswith(right):
            head, tail = head.rstrip()[:-1], tail.lstrip()[1:]
        elif (
            not entities
            and url.endswith(right)
            and (left == right or url.count(right) > url.count(left))
        ):
            head, url = head.rstrip()[:-1], url[:-1]
    if not re.match(r"https?://[^/\s?#<>]", url, re.IGNORECASE) or (
        not entities and url.count("(") != url.count(")")
    ):
        return ReviewInput()
    if not tail.strip().strip(".,;:!?…"):
        tail = ""
    extra = (head + tail).strip()
    return (
        ReviewInput(url, extra)
        if extra or identify(url) != "article"
        else SingleLink(url)
    )


def planner(
    db: Connection, key: MessageKey, payload: Capture, now: datetime
) -> Planning:
    prefs = read_preferences(
        db, key.bot_id, key.chat_id, payload.zone, payload.created, key.message_id
    )
    return Planning(
        TaskTiming(payload.created, prefs.zone, now, prefs.next_week, prefs.clock),
        reminder_preferences(
            db, key.bot_id, key.chat_id, payload.created, key.message_id
        ),
    )


def store_plan(db: Connection, vault: Path, identifier: UUID, plan: Plan) -> Plan:
    plan.token = uuid4().hex
    db.execute(
        """UPDATE telegram_captures SET article_plan=%s,private=%s,article_preview_pending=true,
        previous_prompt_ids=previous_prompt_ids || prompt_ids,prompt_ids='{}' WHERE note_id=%s""",
        (Jsonb(asdict(plan)), plan.private, identifier),
    )
    if not plan.private and not allowed(db, vault, identifier):
        plan.private = True
        plan.scope = "bookmark"
        for row in plan.rows:
            row["scope"] = "bookmark"
    if plan.rows:
        plan.access = str(grant(db, vault, identifier) or "")
    if plan.private or plan.rows:
        db.execute(
            "UPDATE telegram_captures SET article_plan=%s,private=%s WHERE note_id=%s",
            (Jsonb(asdict(plan)), plan.private, identifier),
        )
    return plan


def restricted(db: Connection, vault: Path, identifier: UUID, plan: Plan) -> bool:
    return bool(plan.rows) and (
        (not plan.private and not allowed(db, vault, identifier))
        or plan.access != str(grant(db, vault, identifier) or "")
    )


def multiple_tasks(text: str) -> bool:
    return bool(
        instructions(text)
        or sum(local_intent(part) == "task" for part in re.split(r"[.!?…]+\s+", text))
        > 1
        or re.search(rf"{ACTION}.*?\sи\s+{ACTION}", text, re.IGNORECASE)
        or sum(bool(line.strip()) for line in text.splitlines()) > 1
    )


def reading_instruction(text: str, planning: Planning) -> str:
    """Resolve the owner's weekend rule only for a task sent with a source."""
    today = planning.timing.created.astimezone(ZoneInfo(planning.timing.zone)).date()
    weekend = today + timedelta(days=max(0, 5 - today.weekday()))
    text = re.sub(
        r"\b(?:на выходных|в выходные)\b",
        weekend.isoformat(),
        text,
        flags=re.IGNORECASE,
    )
    return re.sub(
        r"\bэто\s+(?=(?:почитать|прочитать|разобрать|изучить|посмотреть)\b)",
        "",
        text,
        flags=re.IGNORECASE,
    )


def start_plan(
    database: str,
    vault: Path,
    key: MessageKey,
    payload: Capture,
    parts: ReviewInput | Links,
    now: datetime,
) -> Plan | UUID | str | Receipt:
    with psycopg.connect(database) as db:
        resume = register_capture(db, key, payload, now)
        identifier, stored, private = (
            db.execute(
                "SELECT note_id,article_plan,private FROM telegram_captures WHERE bot_id=%s AND chat_id=%s AND message_id=%s",
                key,
            ).fetchone()
            or ()
        )
        if resume:
            if not stored:
                return "Ввод уже принят."
            if stored.get("token"):
                current_plan = Plan(**stored)
                if restricted(db, vault, identifier, current_plan):
                    return RESTRICTED
                if not current_plan.private and not allowed(db, vault, identifier):
                    return store_plan(db, vault, identifier, current_plan)
                return current_plan
            if grouped(db, identifier) or stored.get("grouped"):
                return Receipt("")
            if stored.get("receipt"):
                return str(stored["receipt"])
            job = db.execute(
                "SELECT receipt,path FROM article_jobs WHERE note_id=%s", (identifier,)
            ).fetchone()
            if job:
                assert isinstance(identifier, UUID)
                if match := match_receipt(db, vault, identifier):
                    return match
                if not job[1] and not stored.get("decision"):
                    return Receipt("")
                if (
                    job[0]
                    and not private
                    and not allowed(db, vault, identifier, bookmark=True)
                ):
                    return RESTRICTED
                if not stored.get("decision"):
                    return Receipt("")
                return str(job[0]) if job[0] else identifier
            return "Проверьте результат записи задачи."
        planning = planner(db, key, payload, now)
        rows = new_rows(parts.urls, private) if isinstance(parts, Links) else []
        url, text = ("" if isinstance(parts, Links) else parts.url), parts.text
        comments = []
        task = ""
        uncertain = False
        for line in text.splitlines():
            intent = local_intent(reading_instruction(line, planning))
            if intent != "note":
                uncertain = intent is None
                if task or multiple_tasks(line):
                    url = ""
                    rows = []
                    break
                task = line
            else:
                comments.append(line)
        entry = planning.parse(reading_instruction(task, planning), None)
        if not rows and re.fullmatch(
            r"прочитать(?: (?:завтра|сегодня)(?: вечером| в \d{1,2}(?::\d{2})?)?)?",
            task,
            re.IGNORECASE,
        ):
            task = f"Прочитать статью\n{task}"
        plan = Plan(
            "",
            url,
            private,
            "\n".join(comments),
            task,
            entry.plan,
            str(uuid4()),
            scope="bookmark" if private else "auto",
            uncertain=uncertain,
            source_kind=identify(url),
            warning=entry.warning,
            known=entry.known,
            rows=rows,
            screen="choose" if task and comments and not rows else "review",
        )
        store_plan(db, vault, identifier, plan)
        if (
            url
            and not rows
            and not plan.private
            and not comments
            and not uncertain
            and (not task or not entry.warning and unambiguous(text, [entry]))
        ):
            return queue_plan(db, vault, identifier, plan, now) or Receipt("")
        return plan


def queue_plan(
    db: Connection,
    vault: Path,
    identifier: UUID,
    plan: Plan,
    now: datetime,
    decision: str = "",
) -> UUID | None:
    plan.token = ""
    db.execute(
        "UPDATE telegram_captures SET article_plan=%s,article_preview_pending=false WHERE note_id=%s",
        (Jsonb({**asdict(plan), "decision": decision}), identifier),
    )
    db.execute(
        "INSERT INTO article_jobs(note_id,url,scope) VALUES (%s,%s,%s)",
        (identifier, plan.url, plan.scope),
    )
    if plan.scope in ("text", "images"):
        db.execute(
            "UPDATE article_jobs SET grant_token=%s WHERE note_id=%s",
            (grant(db, vault, identifier), identifier),
        )
    return None if assign(db, identifier, now) else identifier


def forward_plan(session: TaskSession, source: UUID) -> Plan | str:
    """Open one independent review without reinterpreting a quote as an instruction."""
    with psycopg.connect(session.database) as db:
        owner = session.bot_id, session.owner_id
        post = db.execute(
            """SELECT message_id,created,private FROM telegram_captures JOIN article_jobs USING(note_id)
               WHERE bot_id=%s AND chat_id=%s AND note_id=%s AND scope='forward'
               AND path IS NOT NULL AND answered AND NOT partial FOR UPDATE""",
            (*owner, source),
        ).fetchone()
        if not post:
            return RESTRICTED
        message_id, created, private = post
        enabled, _ = privacy_mode(db, *owner)
        if not enabled and not allowed(db, session.vault, source, bookmark=True):
            return RESTRICTED
        draft = db.execute(
            """SELECT note_id,article_plan FROM telegram_captures WHERE bot_id=%s AND chat_id=%s
               AND reply_to=%s AND message_id < -1 AND collection_id IS NULL ORDER BY message_id DESC LIMIT 1""",
            (*owner, message_id),
        ).fetchone()
        if draft and draft[1]:
            if draft[1].get("token"):
                plan = Plan(**draft[1])
                return (
                    RESTRICTED
                    if restricted(db, session.vault, draft[0], plan)
                    else plan
                )
            if draft[1].get("decision", "").endswith(":save"):
                return str(draft[1]["receipt"])
        parts = db.execute(
            "SELECT post->>'links', post->>'markdown' FROM forward_parts WHERE note_id=%s ORDER BY message_id",
            (source,),
        ).fetchall()
        urls = [url for links, _ in parts if links for url in links.splitlines()]
        if not urls:
            return "В публикации нет ссылок."
        identifier = uuid4()
        private = enabled or private
        db.execute(
            """INSERT INTO telegram_captures
            (bot_id,chat_id,message_id,note_id,created,private,reply_to,pending_text)
            VALUES(%s,%s,nextval('collection_messages'),%s,%s,%s,%s,%s)""",
            (
                *owner,
                identifier,
                created,
                private,
                message_id,
                "\n\n".join(text for _, text in parts),
            ),
        )
        plan = Plan(
            "", "", private, "", "", {}, str(uuid4()), rows=new_rows(urls, private)
        )
        return store_plan(db, session.vault, identifier, plan)


def answer_plan(
    database: str, vault: Path, key: MessageKey, payload: Capture, now: datetime
) -> Plan | str | None:
    with psycopg.connect(database) as db:
        row = db.execute(
            """SELECT note_id,article_plan,%s=ANY(prompt_ids) FROM telegram_captures
            WHERE bot_id=%s AND chat_id=%s AND article_plan IS NOT NULL AND %s=ANY(prompt_ids||previous_prompt_ids)
            FOR UPDATE""",
            (payload.reply_to, key.bot_id, key.chat_id, payload.reply_to),
        ).fetchone()
        if not row:
            return None
        identifier, stored, current = row
        if not current or not stored.get("token"):
            return "Ответьте на актуальный вопрос."
        plan = Plan(**stored)
        if restricted(db, vault, identifier, plan):
            return RESTRICTED
        enabled, once = privacy_mode(db, key.bot_id, key.chat_id)
        if enabled or once:
            plan.private = True
            plan.scope = "bookmark"
            for link in plan.rows:
                link["scope"] = "bookmark"
        if once:
            db.execute(
                "UPDATE capture_privacy SET once=false WHERE bot_id=%s AND owner_id=%s AND last_command<%s",
                key,
            )
        if plan.editing == "comment":
            plan.comment = payload.text
        else:
            planning = planner(db, key, payload, now)
            if plan.editing == "wording":
                if multiple_tasks(payload.text) or re.search(
                    r"https?://", payload.text, re.IGNORECASE
                ):
                    plan.warning = "Пришлите одно поручение без ссылки."
                    return store_plan(db, vault, identifier, plan)
                plan.task = payload.text
                plan.uncertain = False
                entry = planning.parse(reading_instruction(plan.task, planning), None)
            else:
                due = re.sub(
                    r"https?://[^\s<>]+", " ", payload.text, flags=re.IGNORECASE
                ).strip()
                if not due:
                    plan.editing = "due"
                    return store_plan(db, vault, identifier, plan)
                entry = planning.parse(
                    plan.task, plan.known, reading_instruction(due, planning)
                )
            if plan.editing != "wording" and not entry.warning and not entry.plan:
                entry.warning = "Уточните дату или время задачи"
            plan.timing, plan.known, plan.warning = (
                entry.plan,
                entry.known,
                entry.warning,
            )
        plan.editing = ""
        return store_plan(db, vault, identifier, plan)


@dataclass(frozen=True)
class PlanStatus:
    text: str


def choose_plan(
    database: str, vault: Path, bot_id: int, owner_id: int, data: str, now: datetime
) -> Plan | UUID | str | MessageKey | Receipt | PlanStatus | None:
    _, token, action = data.split(":")
    with psycopg.connect(database) as db:
        row = db.execute(
            """SELECT note_id,article_plan,message_id FROM telegram_captures
            WHERE bot_id=%s AND chat_id=%s AND article_plan->>'token'=%s FOR UPDATE""",
            (bot_id, owner_id, token),
        ).fetchone()
        if not row:
            previous = db.execute(
                """SELECT COALESCE(receipt, article_plan->>'receipt'),note_id,private,article_jobs.receipt IS NOT NULL
                   FROM telegram_captures LEFT JOIN article_jobs USING(note_id)
                   WHERE bot_id=%s AND chat_id=%s AND article_plan->>'decision'=%s""",
                (bot_id, owner_id, data),
            ).fetchone()
            if not previous:
                return None
            if previous[0]:
                if match := match_receipt(db, vault, previous[1]):
                    return PlanStatus(match.text[:200])
                if (
                    previous[3]
                    and not previous[2]
                    and not allowed(db, vault, previous[1], bookmark=True)
                ):
                    return PlanStatus(RESTRICTED)
                return PlanStatus(str(previous[0])[:200])
            return PlanStatus(
                "Задача принята. Проверьте результат записи."
                if action == "task"
                else ACCEPTED
            )
        identifier, stored, message_id = row
        plan = Plan(**stored)
        if action not in plan.buttons():
            return None
        if action != "cancel" and restricted(db, vault, identifier, plan):
            return RESTRICTED
        if plan.rows and action not in ("note", "cancel"):
            if action == "save":
                return enqueue(db, vault, identifier, plan, data, now)
            edit(plan, action)
            return store_plan(db, vault, identifier, plan)
        if action in ("inline", "split", "standalone"):
            plan.screen = "standalone" if action == "standalone" else "linked"
            plan.separate = str(uuid4()) if action == "split" else ""
            return store_plan(db, vault, identifier, plan)
        if action == "back":
            if plan.editing:
                plan.editing = ""
            else:
                plan.screen = "linked" if plan.article_only else "choose"
            return store_plan(db, vault, identifier, plan)
        if action == "drop":
            plan.screen = "article"
            return store_plan(db, vault, identifier, plan)
        if action in ("special", "ordinary"):
            plan.source_kind = identify(plan.url) if action == "special" else "article"
            plan.editing = ""
            if not plan.private and plan.scope == "bookmark":
                plan.scope = "auto"
            return store_plan(db, vault, identifier, plan)
        if action in SCOPES:
            plan.editing = ""
            plan.scope = action
            return store_plan(db, vault, identifier, plan)
        if action == "undated":
            plan.timing = {}
            plan.warning = ""
            plan.known = None
            return store_plan(db, vault, identifier, plan)
        if action == "separate":
            plan.separate = "" if plan.separate else str(uuid4())
            return store_plan(db, vault, identifier, plan)
        if action == "note":
            db.execute(
                "UPDATE telegram_captures SET article_plan=NULL WHERE note_id=%s",
                (identifier,),
            )
            return MessageKey(bot_id, owner_id, message_id)
        if action == "cancel":
            receipt = "План отменён."
            db.execute(
                """UPDATE telegram_captures SET article_plan=%s,answered=true,pending_text=NULL WHERE note_id=%s""",
                (Jsonb({"receipt": receipt, "decision": data}), identifier),
            )
            return receipt
        if not plan.private and not allowed(db, vault, identifier):
            return store_plan(db, vault, identifier, plan)
        if action == "material":
            plan.comment = plan.material_comment
            plan.task = plan.separate = ""
            plan.timing = {}
        elif action not in ("all", "task"):
            plan.editing = action
            return store_plan(db, vault, identifier, plan)
        assert isinstance(identifier, UUID)
        if action != "task":
            return queue_plan(db, vault, identifier, plan, now, data)
        plan.task_id = str(identifier)
        plan.comment = plan.separate = ""
        plan.token = ""
        db.execute(
            "UPDATE telegram_captures SET article_plan=%s WHERE note_id=%s",
            (Jsonb({**asdict(plan), "decision": data}), identifier),
        )
    return standalone(database, vault, identifier, now)


def pending_previews(
    database: str, bot_id: int, owner_id: int, vault: Path
) -> list[Plan]:
    with psycopg.connect(database) as db:
        return [
            plan
            for identifier, stored in db.execute(
                """SELECT note_id,article_plan FROM telegram_captures WHERE bot_id=%s AND chat_id=%s
                AND article_preview_pending AND article_plan->>'token'<>'' ORDER BY message_id""",
                (bot_id, owner_id),
            )
            if not restricted(db, vault, identifier, plan := Plan(**stored))
        ]


def mark_preview(database: str, token: str, prompt: int | None) -> None:
    with psycopg.connect(database) as db:
        db.execute(
            """UPDATE telegram_captures SET article_preview_pending=false,
            prompt_ids=CASE WHEN %s::bigint IS NULL THEN prompt_ids ELSE array_append(prompt_ids,%s::bigint) END
            WHERE article_plan->>'token'=%s""",
            (prompt, prompt, token),
        )


async def send_plan(
    bot: Bot, owner_id: int, database: str, result: Plan | UUID | str | Receipt
) -> None:
    if isinstance(result, UUID):
        await accept(bot, owner_id, database, result, None)
        return
    disabled = LinkPreviewOptions(is_disabled=True)
    if isinstance(result, Receipt):
        await result.send(bot, owner_id, database)
        return
    if isinstance(result, str):
        await bot.send_message(owner_id, result, link_preview_options=disabled)
        return
    controls = {
        action: InlineKeyboardButton(
            text=label, callback_data=f"plan:{result.token}:{action}"
        )
        for action, label in result.buttons().items()
    }
    rows = []
    for action, control in controls.items():
        if action == "edit" and "due" in controls:
            continue
        if action == "due" and "edit" in controls:
            rows.append([control, controls["edit"]])
        elif action == "cancel" and "back" in controls:
            rows[-1].append(control)
        else:
            rows.append([control])
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    text = result.preview()
    entities = heading(text)
    while len(text) > 2000:
        await bot.send_message(
            owner_id, text[:2000], entities=entities, link_preview_options=disabled
        )
        text = text[2000:]
        entities = []
    sent = await bot.send_message(
        owner_id,
        text,
        entities=entities,
        reply_markup=markup,
        link_preview_options=disabled,
    )
    expects_reply = result.editing in ("comment", "due", "wording") or (
        result.warning
        and not result.editing
        and result.screen != "choose"
        and not result.article_only
    )
    await asyncio.to_thread(
        mark_preview, database, result.token, sent.message_id if expects_reply else None
    )
