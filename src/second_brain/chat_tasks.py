"""Plan user-reviewed suggestions with the normal calendar and batch publisher."""

import re
from dataclasses import asdict
from uuid import UUID, uuid4

from second_brain import task_batches
from second_brain.ai import AI
from second_brain.chat_history import Turn
from second_brain.intent import local_intent
from second_brain.personal_time import unquoted
from second_brain.preferences import read_preferences, reminder_preferences
from second_brain.summary_pages import Entry
from second_brain.task_planning import TaskTiming
from second_brain.task_versions import Connection
from second_brain.tasks import schedule


def candidates(turn: Turn) -> list[str]:
    answer = turn.content.get("answer", "")
    if turn.content.get("pages") or re.search("(?i)пример|цитат", answer):
        return []
    lines = [line.strip().lstrip("•*- ").strip() for line in answer.splitlines()]
    return [
        line
        for line in lines
        if line and unquoted(line) == line and local_intent(line) == "task"
    ]


def plan(db: Connection, ai: AI, lines: list[str]) -> list[task_batches.Entry]:
    now = ai.clock()
    prefs = read_preferences(db, *ai.owner[:2], ai.zone)
    planning = task_batches.Planning(
        TaskTiming(
            now, prefs.zone, now, prefs.next_week, prefs.clock, prefs.missed_policy
        ),
        reminder_preferences(db, *ai.owner[:2], now, 2**63 - 1),
    )
    rows = [planning.parse(line, None) for line in lines]
    planning.check_deadlines(rows)
    return rows


def describe(ai: AI, rows: list[task_batches.Entry]) -> str:
    return "\n\n".join(
        f"{i}. {row.text}\n{row.warning or schedule(row.plan).describe(ai.clock())}"
        for i, row in enumerate(rows, 1)
    )


def publish(
    db: Connection,
    ai: AI,
    turn: Turn,
    private: bool,
    rows: list[task_batches.Entry],
    version: str,
    operation: UUID | None = None,
    *,
    recovered: bool = False,
) -> tuple[Entry, Turn | None]:
    from second_brain import chat, chat_save

    identifier = operation or uuid4()
    if not operation:
        progress = task_batches.Progress([str(uuid4()) for _ in rows])
        chat_save.register(
            ai,
            identifier,
            private,
            turn.mode,
            {
                "turns": [str(turn.id)],
                "rows": [asdict(row) for row in rows],
                "version": version,
            },
            progress,
        )
    saved = db.execute(
        """SELECT created,plan FROM telegram_captures WHERE note_id=%s AND bot_id=%s
        AND chat_id=%s AND NOT plan ? 'undo' FOR UPDATE""",
        (identifier, *ai.owner[:2]),
    ).fetchone()
    if not saved:
        return Entry(chat.STALE), None
    created, state = saved
    progress = task_batches.Progress(**state)
    for row in rows:
        row.plan["chat_turn_ids"] = [str(turn.id)]
    now = ai.clock()
    result = task_batches.publish(
        db,
        ai.session,
        identifier,
        "\n".join(row.text for row in rows),
        rows,
        private,
        created,
        now,
        progress,
        lambda _: None,
        turn.mode,
    )
    if not result:
        return Entry("Задачи не сохранены. Сверьте /tasks."), None
    if not result.partial:
        chat_save.finish(db, identifier, recovered)
        return chat_save.saved(identifier, result.text), None
    if recovered:
        return Entry(result.text), None
    text = (
        ("🔒 " if private else "")
        + f"Сохранено частично · первые {progress.saved} из {len(rows)}. Сверьте оставшиеся строки.\n\n"
        + describe(ai, rows)
    )
    entry = chat_save.saved(identifier, text)
    assert entry.markup
    entry.markup.inline_keyboard.append(
        [
            chat.button(
                db,
                ai,
                turn,
                0,
                "Повторить оставшиеся",
                f"save:confirm:tasks:{version}:{chat_save.digest(text)}:{identifier}",
            )
        ]
    )
    return entry, turn
