"""Manage approved rules without modifying past classifications."""

from typing import Any
from uuid import uuid4

from aiogram.types import Message
from psycopg.types.json import Jsonb

from second_brain import knowledge, personal_rules
from second_brain.knowledge_chat import RULE_PROMPT, STALE, View
from second_brain.notes import private_reply
from second_brain.personal_rules import Rule, Saved
from second_brain.privacy import privacy_mode
from second_brain.search_documents import scan
from second_brain.task_versions import Connection, TaskSession


def action(
    db: Connection,
    session: TaskSession,
    command: str,
    payload: dict[str, Any],
    data: str | Message,
) -> View:
    mode = privacy_mode(db, *session[2:])[0]
    if payload["mode"] != mode:
        return View(STALE)
    rules = [
        s
        for s in personal_rules.saved(db, session)
        if s.status in {"active", "disabled"}
    ]
    if command == "list" and not rules:
        return View("Утверждённых правил пока нет.")
    item = next((s for s in rules if str(s.identifier) == payload["manage"]), None)
    if command == "list":
        item = rules[0]
    elif not item or payload["version"] != str(item.revision):
        return View(STALE)
    if command == "more":
        item = rules[(rules.index(item) + 1) % len(rules)]
    return card(db, session, rules, item, mode, command, data, payload)


def card(
    db: Connection,
    session: TaskSession,
    rules: list[Saved],
    item: Saved,
    mode: bool,
    command: str,
    data: str | Message,
    payload: dict[str, Any],
) -> View:
    config = knowledge.settings(db, session)
    rule = item.rule
    docs = scan(db, session).documents
    allowed = personal_rules.accessible(docs, rule.private, item.examples)
    buttons = {
        "manage": str(item.identifier),
        "version": str(item.revision),
        "mode": mode,
        "rev": str(config.revision),
    }
    if not allowed and command not in {"list", "more", "disable", "delete", "remove"}:
        return View(STALE)
    description = (
        rule.describe()
        if allowed
        else "Правило приостановлено. Изменился доступ к примерам."
    )
    if command == "edit":
        value = ("#" if rule.field == "tags" else "") + rule.value
        view = View(
            ("🔒 " if rule.private else "") + RULE_PROMPT + f"\n{rule.term} → {value}"
        )
        view.button(db, session, "", "reply", **buttons)
        return view
    if isinstance(data, Message):
        if private_reply(db, session, data) and not rule.private:
            return View("🔒 Закрытую правку нельзя внести в обычное правило.")
        term, _, label = (data.text or "").partition("→")
        term = " ".join(term.split())
        label = " ".join(label.split())
        field = "tags" if label.startswith("#") else "categories"
        value = label.removeprefix("#")
        if not 0 < len(term) <= 80 or value not in config.vocabulary[field]:
            return View(
                "Укажите условие до 80 знаков и значение из утверждённого словаря."
            )
        draft = Rule(rule.private, term, field, value)
        view = View(draft.describe() + "\nИзменение коснётся только будущих решений.")
        view.button(
            db, session, "Сохранить правило", "save", draft=list(draft), **buttons
        )
        return view
    if command == "delete":
        view = View(description + "\nУдалить правило? Файлы останутся без изменений.")
        view.button(db, session, "Подтвердить удаление", "remove", **buttons)
        return view
    if command in {"save", "disable", "enable", "remove"}:
        status = {"disable": "disabled", "enable": "active", "remove": "deleted"}.get(
            command, item.status
        )
        if command == "save":
            rule = Rule(*payload["draft"])
        revision = uuid4()
        db.execute(
            """UPDATE knowledge_rules SET revision=%s,status=%s,definition=%s
                     WHERE bot_id=%s AND owner_id=%s AND identifier=%s AND revision=%s""",
            (
                revision,
                status,
                Jsonb(rule),
                *session[2:],
                item.identifier,
                item.revision,
            ),
        )
        if status == "deleted":
            return View("Правило удалено. Файлы не изменены.")
        item = item._replace(revision=revision, rule=rule, status=status)
        buttons["version"] = str(revision)
        if allowed:
            description = rule.describe()
    view = View(description)
    active = item.status == "active"
    if allowed:
        view.text += "\nВключено" if active else "\nОтключено"
        if rule.value not in config.vocabulary[rule.field]:
            view.text += "\nЗначение отсутствует в словаре. Правило не действует."
        view.button(db, session, "Изменить", "edit", **buttons)
    if allowed or active:
        view.button(
            db,
            session,
            "Отключить" if active else "Включить",
            "disable" if active else "enable",
            **buttons,
        )
    view.button(db, session, "Удалить", "delete", **buttons)
    if len(rules) > 1:
        view.button(db, session, "Следующее правило", "more", **buttons)
    return view
