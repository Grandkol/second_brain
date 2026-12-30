"""Owner-only, read-only summaries for Telegram and the independent watchdog."""

import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import psycopg

from second_brain import archive_ledger, versions
from second_brain.archive_paths import read_file
from second_brain.archive_registry import identity
from second_brain.task_versions import TaskSession
from second_brain.tasks import utc_now
from second_brain.vault import walk_active

COMMANDS = {
    "/status": "Состояние и приватность",
    "/health": "Проверка служб и задержек",
    "/stats": "Статистика базы",
    "/queue": "Очереди и напоминания",
}
ISSUES = {
    "history": "Проверьте каталог истории версий",
    "vault": "Хранилище недоступно или подменено",
    "conflict": "Обнаружены конфликты синхронизации",
    "privacy": "Проверьте журнал ограничений чата",
    "queue": "Задержка индексации или обработки AI",
    "reminders": "Есть просроченные напоминания",
    "ai": "Ошибки AI или требуется сверка расходов",
}


@dataclass(frozen=True)
class Report:
    private: bool
    once: bool
    captures: int
    indexed: int
    tasks: int
    signals: int
    late: int
    indexing: int
    articles: int
    processing: int
    issues: list[str]

    def render(self, command: str) -> str:
        if command == "/stats":
            return f"Принято сообщений — {self.captures}\nВ индексе — {self.indexed}\nЗарегистрировано задач — {self.tasks}"
        if command == "/queue":
            return f"Индексация — {self.indexing}\nСтатьи — {self.articles}\nAI — {self.processing}\nНапоминания — {self.signals}, задержано — {self.late}"
        health = "Требуется внимание" if self.issues else "Проверки пройдены"
        privacy = "🔒 включён" if self.private else "выключен"
        lines = [health, f"Приватный режим {privacy}"]
        if self.once:
            lines.append("🔒 Следующий материал будет приватным.")
        if command == "/health":
            lines.append("PostgreSQL доступна")
            lines.extend(ISSUES[code] for code in self.issues)
        elif self.issues:
            lines.append("Подробнее — /health")
        return "\n".join(lines)


def inspect(session: TaskSession, now: datetime) -> Report:
    with psycopg.connect(
        session.database,
        connect_timeout=5,
        options="-c default_transaction_read_only=on -c statement_timeout=5000",
    ) as db:
        row = db.execute(
            """WITH scope AS (SELECT %(bot)s::bigint AS bot_id, %(owner)s::bigint AS owner_id)
        SELECT
          (SELECT count(*) FROM telegram_captures WHERE bot_id=s.bot_id AND chat_id=s.owner_id),
          (SELECT count(distinct document_id) FROM search_passages WHERE bot_id=s.bot_id AND owner_id=s.owner_id),
          (SELECT count(*) FROM task_heads WHERE bot_id=s.bot_id AND owner_id=s.owner_id AND conflict IS DISTINCT FROM 'deleted'),
          (SELECT count(*) FROM task_signals WHERE bot_id=s.bot_id AND owner_id=s.owner_id AND state IN ('pending','requested','rejected')),
          (SELECT count(*) FROM task_signals WHERE bot_id=s.bot_id AND owner_id=s.owner_id AND
              (CASE WHEN state='pending' THEN at WHEN state IN ('requested','rejected') THEN retry_at END)
                  <%(now)s::timestamptz-interval '2 minutes'),
          (SELECT count(*) FROM search_pending WHERE bot_id=s.bot_id AND owner_id=s.owner_id),
          (SELECT count(*) FROM article_jobs JOIN telegram_captures USING(note_id)
             WHERE bot_id=s.bot_id AND chat_id=s.owner_id AND accepted AND NOT notified),
          (SELECT count(*) FROM ai_jobs WHERE bot_id=s.bot_id AND owner_id=s.owner_id AND state IN ('waiting','running')),
          coalesce(p.enabled,false),coalesce(p.once,false),
          EXISTS(SELECT FROM task_heads WHERE bot_id=s.bot_id AND owner_id=s.owner_id AND conflict IS NOT NULL AND conflict!='deleted'),
          EXISTS(SELECT FROM chat_journal WHERE bot_id=s.bot_id AND owner_id=s.owner_id AND trusted),
          EXISTS(SELECT FROM search_pending WHERE bot_id=s.bot_id AND owner_id=s.owner_id
              AND queued_at<%(now)s::timestamptz-interval '15 minutes')
            OR EXISTS(SELECT FROM ai_jobs WHERE bot_id=s.bot_id AND owner_id=s.owner_id
              AND state='running' AND started<%(now)s::timestamptz-interval '2 minutes')
            OR EXISTS(SELECT FROM ai_jobs JOIN ai_accounts USING(bot_id,owner_id,test)
              WHERE bot_id=s.bot_id AND owner_id=s.owner_id AND NOT paused AND enabled
              AND state='waiting' AND blocked IS NULL AND enqueued_at<%(now)s::timestamptz-interval '15 minutes')
            OR EXISTS(SELECT FROM article_jobs JOIN telegram_captures USING(note_id)
              WHERE bot_id=s.bot_id AND chat_id=s.owner_id AND accepted AND NOT notified
              AND greatest(created,collect_until,notify_after)<%(now)s::timestamptz-interval '15 minutes'),
          EXISTS(SELECT FROM ai_accounts WHERE bot_id=s.bot_id AND owner_id=s.owner_id AND failure!='')
            OR EXISTS(SELECT FROM ai_jobs WHERE bot_id=s.bot_id AND owner_id=s.owner_id AND state='review')
            OR (SELECT count(*) FROM ai_jobs WHERE bot_id=s.bot_id AND owner_id=s.owner_id
              AND state IN ('invalid','late','error','temporary') AND started>%(now)s::timestamptz-interval '15 minutes')>=3
        FROM scope s LEFT JOIN capture_privacy p USING(bot_id,owner_id)""",
            {"bot": session.bot_id, "owner": session.owner_id, "now": now},
        ).fetchone()
        assert row
        binding = None
        if db.execute("SELECT to_regclass('polling')").fetchone() != (None,):
            binding = db.execute(
                "SELECT folder FROM polling WHERE bot_id=%s AND owner_id=%s",
                session[2:],
            ).fetchone()
        journal, _ = archive_ledger.stores(session)
        try:
            verified = json.loads(
                read_file(journal.parent, Path(journal.name))
            ) == archive_ledger.journal_record(db, session)
        except (ValueError, TypeError, OSError):
            verified = False
    (
        captures,
        indexed,
        tasks,
        signals,
        late,
        indexing,
        articles,
        processing,
        private,
        once,
        conflict,
        trusted,
        stuck,
        ai,
    ) = row
    issues = []
    try:
        if binding and identity(session.vault) != binding[0]:
            raise OSError("Unregistered Vault")
        for _, _, names in walk_active(session.vault):
            if any(".sync-conflict-" in name.casefold() for name in names):
                conflict = True
    except (OSError, ValueError):
        issues.append("vault")
    if not versions.healthy(session.vault):
        issues.append("history")
    if conflict:
        issues.append("conflict")
    if not trusted or not verified:
        issues.append("privacy")
    if late:
        issues.append("reminders")
    if stuck:
        issues.append("queue")
    if ai:
        issues.append("ai")
    return Report(
        private,
        once,
        captures,
        indexed,
        tasks,
        signals,
        late,
        indexing,
        articles,
        processing,
        issues,
    )


def main() -> int:
    try:
        session = TaskSession(
            os.environ["TEST_DATABASE_URL"],
            Path(os.environ["TEST_VAULT_PATH"]),
            int(os.environ["TELEGRAM_BOT_TOKEN"].split(":")[0]),
            int(os.environ["TELEGRAM_OWNER_ID"]),
        )
        print(json.dumps(inspect(session, utc_now()).issues))
        return 0
    except (psycopg.Error, ValueError, KeyError, OSError):
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
