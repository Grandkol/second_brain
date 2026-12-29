"""Owner-authored preferences. Keep provenance on the original turn."""

import json
import re
from collections.abc import Mapping
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb

from second_brain import chat_policy, dialogues
from second_brain.ai import AI, restricted
from second_brain.ai_provider import Object
from second_brain.privacy import privacy_mode
from second_brain.task_versions import Connection

CATEGORIES = {
    "work": "Профессия и интересы",
    "tech": "Технологии",
    "projects": "Проекты",
    "style": "Стиль общения",
    "finance": "Финансы",
    "health": "Здоровье",
    "personal": "Личная жизнь",
}
BRIEF = re.compile(
    r"(?i)(?:в этом ответе )?(?:будь краток|ответь кратко|ответь коротко)[.!]?"
)
PREFERENCE = re.compile(
    r"(?i)(?:(?:теперь |обычно )?я (?:предпочитаю|переш[её]л[а]? на)|запомни[, ]+(?:что я предпочитаю )?)\s*(.+)"
)
VIEW = re.compile(r"(?i)(?:/memory|что ты помнишь обо мне[?!.]?)")


def describe(text: str) -> Object | None:
    from second_brain.chat_sources import SECRET

    if SECRET.search(text) or restricted(text):
        return None
    if BRIEF.fullmatch(text):
        return {
            "category": "style",
            "slot": "style",
            "value": "короткие ответы",
            "observed": True,
        }
    match = PREFERENCE.fullmatch(text)
    if not match:
        return None
    value = match[1].strip(" .!")
    if not value or len(value) > 150 or "?" in value:
        return None
    category = "tech"
    if re.fullmatch("(?i)linux|mac(?:os)?|windows", value):
        slot = "system"
    elif re.fullmatch("(?i)python|rust|javascript|java|go|typescript|ruby", value):
        slot = "language"
    elif re.fullmatch("(?i)(?:короткие|краткие|подробные|длинные) ответы", value):
        category = slot = "style"
    else:
        for key, label in CATEGORIES.items():
            if value.casefold().startswith(label.casefold() + " "):
                category = slot = key
                value = value[len(label) :].strip()
                break
        else:
            return None
    return {"category": category, "slot": slot, "value": value}


def record(
    db: Connection, ai: AI, identifier: UUID, private: bool, fact: Object
) -> None:
    if not fact.get("observed"):
        replace(db, ai, private, fact["slot"])
    db.execute(
        """UPDATE chat_turns SET status='done', content=content||%s WHERE id=%s""",
        (
            Jsonb({"intent": "memory", "trait": fact, "refs": [], "partial": False}),
            identifier,
        ),
    )


def replace(db: Connection, ai: AI, private: bool, slot: str) -> None:
    revoke(
        db,
        ai,
        [str(k) for k, t in entries(db, ai, private).items() if t["slot"] == slot],
    )
    db.execute(
        """UPDATE chat_turns SET content=content-'trait'
        WHERE bot_id=%s AND owner_id=%s AND private=%s AND content->'trait'->>'slot'=%s""",
        (*ai.owner[:2], private, slot),
    )


def entries(
    db: Connection, ai: AI, mode: bool, history: Mapping[str, object] | None = None
) -> dict[UUID, Object]:
    found: dict[UUID, Object] = {}
    observations: dict[str, list[str]] = {}
    for identifier, created, trait, parent in db.execute(
        """SELECT id,created,content->'trait',content->>'parent' FROM chat_turns
            WHERE bot_id=%s AND owner_id=%s AND private=%s AND status='done' AND NOT excluded AND content?'trait'
            ORDER BY message_id""",
        (*ai.owner[:2], mode),
    ):
        if parent:
            if history is None:
                from second_brain import chat_archive
                from second_brain.search_documents import scan

                docs = chat_policy.documents(
                    db, ai, scan(db, ai.session, chat=True).documents
                )
                history = chat_archive.visible(db, ai, mode, docs)
            if parent not in history:
                continue
        trait["date"] = created.astimezone(ZoneInfo(ai.zone)).strftime("%d.%m.%Y")
        if trait.get("observed"):
            prior = observations.setdefault(trait["slot"], [])
            prior.append(str(identifier))
            if len(prior) != 2 or any(
                t["slot"] == trait["slot"] for t in found.values()
            ):
                continue
            trait["basis"] = prior.copy()
        found[identifier] = trait
    return found


def panel(ai: AI) -> dialogues.Panel:
    with psycopg.connect(ai.session.database) as db:
        ai.lock(db)
        mode, _ = privacy_mode(db, *ai.owner[:2])
        if not chat_policy.ready(db, ai):
            return dialogues.Panel(chat_policy.PAUSED)
        dialog = dialogues.current(db, ai, mode) or dialogues.activate(db, ai, mode)
        row = db.execute(
            "SELECT revision,personalize FROM chat_dialogues WHERE id=%s", (dialog,)
        ).fetchone()
        assert row
        revision, enabled = row
        view = dialogues.Panel(
            ("🔒 " if mode else "") + "Личная память · основания из ваших реплик"
        )
        for i, (identifier, t) in enumerate(entries(db, ai, mode).items(), 1):
            observed = t.get("observed")
            label = (
                "Наблюдение, нужно подтверждение"
                if observed
                else CATEGORIES[t["category"]]
            )
            view.text += f"\n{i}. {label} · {t['value']} · {t['date']}"
            action = ("Подтвердить", "confirm") if observed else ("Исправить", "edit")
            view.add(
                db,
                ai,
                dialog,
                revision,
                (f"Реплика {i}", f"memory:source:{identifier}"),
                (f"{action[0]} {i}", f"memory:{action[1]}:{identifier}"),
                (f"Забыть {i}", f"memory:forget:{identifier}"),
            )
        view.add(
            db,
            ai,
            dialog,
            revision,
            (
                ("Отключить" if enabled else "Включить") + " на этот диалог",
                "memory:toggle:",
            ),
        )
        if not mode:
            view.text += "\nОбычный вопрос может уйти модели. Для предпочтений разрешайте категории отдельно."
            opened = grants(db, ai)
            for k, label in CATEGORIES.items():
                close = k in opened
                view.add(
                    db,
                    ai,
                    dialog,
                    revision,
                    (
                        ("Закрыть" if close else "Разрешить") + " · " + label,
                        f"memory:{'deny' if close else 'grant'}:{k}",
                    ),
                )
        return view


def choose(
    db: Connection, ai: AI, mode: bool, dialog: UUID, action: str
) -> dialogues.Panel:
    _, command, token = action.split(":", 2)
    if dialogues.current(db, ai, mode) != dialog:
        return dialogues.Panel(dialogues.STALE)
    if command == "batch":
        ids: dict[str, str] = json.loads(token)
        current = scope(db, ai, mode)
        selected = [
            UUID(k) for k, v in ids.items() if k in current and current[k][0] == v
        ]
        if selected:
            chat_policy.update(
                db,
                ai,
                selected,
                restore=all(k in chat_policy.roots(db, ai) for k in selected),
            )
        return dialogues.Panel(
            f"Изменено · {len(selected)}, пропущено · {len(ids) - len(selected)}. Файлы сохранены."
        )
    if command == "toggle":
        db.execute(
            "UPDATE chat_dialogues SET personalize=NOT personalize,revision=revision+1,memory_revision=memory_revision+1 WHERE id=%s",
            (dialog,),
        )
        return dialogues.Panel("Настройка диалога изменена. Открыть /memory.")
    if command in ("deny", "grant") and not mode and token in CATEGORIES:
        if command == "deny":
            db.execute(
                "DELETE FROM chat_grants WHERE bot_id=%s AND owner_id=%s AND category=%s",
                (*ai.owner[:2], token),
            )
            chat_policy.save(db, ai)
            revoke(
                db,
                ai,
                [
                    str(k)
                    for k, t in entries(db, ai, mode).items()
                    if t["category"] == token
                ],
            )
        else:
            db.execute(
                "INSERT INTO chat_grants VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
                (*ai.owner[:2], token),
            )
        db.execute(
            "UPDATE chat_dialogues SET revision=revision+1 WHERE bot_id=%s AND owner_id=%s",
            ai.owner[:2],
        )
        return dialogues.Panel(
            CATEGORIES[token]
            + (" · доступ закрыт." if command == "deny" else " · передача разрешена.")
        )
    key = UUID(token)
    trait = entries(db, ai, mode).get(key)
    if not trait:
        return dialogues.Panel(dialogues.STALE)
    if command == "forget":
        chat_policy.update(db, ai, [key])
        return dialogues.Panel("Предпочтение больше не используется.")
    if command == "source":
        return dialogues.Panel("Источник · ваши слова", turn=key)
    if command == "edit":
        return dialogues.Panel(
            "Пришлите новое предпочтение отдельным сообщением, например «Я предпочитаю Linux»."
        )
    if command == "confirm" and trait.get("observed"):
        replace(db, ai, mode, trait["slot"])
        trait.pop("observed")
        db.execute(
            "UPDATE chat_turns SET content=content||%s WHERE id=%s",
            (Jsonb({"trait": trait}), key),
        )
        return dialogues.Panel("Предпочтение подтверждено.")
    return dialogues.Panel(dialogues.STALE)


def apply(
    db: Connection, ai: AI, dialog: UUID, private: bool, query: str, content: Object
) -> None:
    row = db.execute(
        "SELECT memory_revision FROM chat_dialogues WHERE id=%s AND personalize",
        (dialog,),
    ).fetchone()
    if not row:
        return
    selected = {
        str(k): t
        for k, t in entries(db, ai, private).items()
        if not t.get("observed") and related(t, query)
    }
    if selected:
        opened = set() if private else grants(db, ai)
        shared = [k for k, t in selected.items() if t["category"] in opened]
        content.update(
            memory_mode=private,
            shared=shared,
            preferences=list(selected),
            memory_revision=row[0],
            memory_dialog=str(dialog),
        )


def grants(db: Connection, ai: AI) -> set[str]:
    return {
        k
        for (k,) in db.execute(
            "SELECT category FROM chat_grants WHERE bot_id=%s AND owner_id=%s",
            ai.owner[:2],
        )
    }


def related(trait: Object, query: str) -> bool:
    marker = {
        "language": "программир|язык|код|скрипт",
        "system": r"систем|компьютер|ноутбук|установ|\bос\b",
        "style": ".",
        "work": "работ|професс|интерес",
        "projects": "проект",
        "tech": "технолог",
        "health": "здоров",
        "personal": "личн",
        "finance": "финанс|бюджет",
    }
    return bool(re.search(marker[trait["slot"]], query, re.IGNORECASE))


def outbound(db: Connection, ai: AI, content: Object) -> list[str]:
    facts = entries(db, ai, False)
    opened = grants(db, ai)
    return [
        t["value"]
        for k in content["shared"]
        if (t := facts.get(UUID(k)))
        and not t.get("observed")
        and t["category"] in opened
    ]


def valid(
    db: Connection, ai: AI, content: Object, history: Mapping[str, object] | None = None
) -> bool:
    if not content.get("preferences"):
        return True
    if not db.execute(
        "SELECT 1 FROM chat_dialogues WHERE id=%s AND personalize AND memory_revision=%s",
        (UUID(content["memory_dialog"]), content["memory_revision"]),
    ).fetchone():
        return False
    facts = entries(db, ai, content["memory_mode"], history)
    opened = grants(db, ai)
    return all(UUID(key) in facts for key in content["preferences"]) and all(
        facts[UUID(key)]["category"] in opened for key in content["shared"]
    )


def revoke(db: Connection, ai: AI, ids: list[str]) -> None:
    if not ids:
        return
    db.execute(
        """WITH invalid AS (
        UPDATE chat_turns SET status='stale', content=content-'answer'-'quote'-'unknown'-'summary'
        WHERE bot_id=%s AND owner_id=%s AND content->'preferences' ?| %s RETURNING id
    ), removed AS (DELETE FROM chat_vectors WHERE turn_id IN (SELECT id FROM invalid))
    DELETE FROM chat_buttons WHERE turn_id IN (SELECT id FROM invalid)""",
        (*ai.owner[:2], ids),
    )


FORGET = re.compile(
    r"(?i)(?:удали (?:этот )?разговор|верни предпочтение .+|забудь(?: этот разговор|,? что я предпочитаю .+)|(?:забудь|верни) вс[её] про .+)[.!]?"
)


def forget(ai: AI, text: str, message_id: int) -> dialogues.Panel:
    with psycopg.connect(ai.session.database) as db:
        ai.lock(db)
        mode, _ = privacy_mode(db, *ai.owner[:2])
        if not chat_policy.ready(db, ai):
            return dialogues.Panel(chat_policy.PAUSED)
        if not db.execute(
            "INSERT INTO chat_receipts VALUES(%s,%s,%s,NULL) ON CONFLICT DO NOTHING",
            (*ai.owner[:2], message_id),
        ).rowcount:
            return dialogues.Panel(dialogues.STALE)
        dialog = dialogues.current(db, ai, mode)
        if re.match("(?i)(забудь|верни) вс[её] про ", text):
            return preview(db, ai, mode, text)
        if text.casefold().startswith("верни предпочтение "):
            value = text.casefold().removeprefix("верни предпочтение ").rstrip(".!")
            blocked = chat_policy.roots(db, ai)
            selected = [
                k
                for k, item in db.execute(
                    """SELECT id,content->'trait'->>'value' FROM chat_turns
                    WHERE bot_id=%s AND owner_id=%s AND private=%s AND excluded AND content?'trait'""",
                    (*ai.owner[:2], mode),
                )
                if k in blocked and item.casefold() == value
            ]
            if len(selected) == 1:
                chat_policy.update(db, ai, selected, restore=True)
                return dialogues.Panel("Запрет снят. Проверьте /memory.")
            return dialogues.Panel("Не удалось однозначно определить предпочтение.")
        if text.casefold().startswith("удали "):
            row = db.execute(
                "SELECT title,revision FROM chat_dialogues WHERE id=%s", (dialog,)
            ).fetchone()
            if not dialog or not row:
                return dialogues.Panel("Нет текущего диалога.")
            return dialogues.deletion(db, ai, dialog, *row)
        if "этот разговор" in text.casefold() and dialog:
            chat_policy.update(db, ai, [dialog])
            return dialogues.Panel("Не используется. Переписка доступна в /chats.")
        matching = [
            k
            for k, t in entries(db, ai, mode).items()
            if text.casefold().rstrip(".!").endswith(" " + t["value"].casefold())
        ]
        if len(matching) == 1:
            chat_policy.update(db, ai, matching)
            return dialogues.Panel("Предпочтение больше не используется.")
        return dialogues.Panel("Уточните предпочтение в /memory.")


def scope(db: Connection, ai: AI, mode: bool) -> dict[str, tuple[str, str, str]]:
    from second_brain.chat_sources import SECRET
    from second_brain.search_documents import scan

    docs = scan(db, ai.session).documents
    result = {
        str(k): (d.version, d.title, d.title + " " + d.body)
        for k, d in docs.items()
        if d.private == mode
        and d.fields.get("source") != "chat"
        and not SECRET.search(d.title)
    }
    for key, text, subject in db.execute(
        """SELECT id,question,content->>'subject' FROM chat_turns
            WHERE bot_id=%s AND owner_id=%s AND private=%s AND status='done' ORDER BY message_id DESC""",
        (*ai.owner[:2], mode),
    ):
        if not SECRET.search(text):
            result[str(key)] = (
                "turn",
                "Реплика · " + text,
                text + " " + (subject or ""),
            )
    return result


def preview(db: Connection, ai: AI, mode: bool, text: str) -> dialogues.Panel:
    from second_brain.chat_decisions import mentions, subject
    from second_brain.tasks import fit

    key = subject(text)
    restore = text.casefold().startswith("верни")
    blocked = chat_policy.roots(db, ai)
    dialog = dialogues.current(db, ai, mode) or dialogues.activate(db, ai, mode)
    row = db.execute(
        "SELECT revision FROM chat_dialogues WHERE id=%s", (dialog,)
    ).fetchone()
    assert row
    label = "Вернуть" if restore else "Исключить"
    view = dialogues.Panel(
        f"{label} из подбора выбранные источники и связанные ответы? Файлы и оригиналы сохранятся."
    )
    ids = {}
    for identifier, (version, title, body) in scope(db, ai, mode).items():
        if (UUID(identifier) in blocked) == restore and mentions(body, key):
            ids[identifier] = version
            view.text += f"\n{len(ids)}. " + fit(title, 140)
            view.add(
                db,
                ai,
                dialog,
                row[0],
                (
                    f"{label} только {len(ids)}",
                    "memory:batch:" + json.dumps({identifier: version}),
                ),
            )
            if len(ids) == 20:
                view.text += "\nПоказаны первые 20. Повторите запрос для остальных."
                break
    if not ids:
        return dialogues.Panel("Нет совпадений. Уточните тему.")
    view.add(
        db,
        ai,
        dialog,
        row[0],
        (label + " выбранные", "memory:batch:" + json.dumps(ids)),
        ("Отмена", "cancel"),
    )
    return view
