"""Owner-scoped AI operations and a durable ledger in exact US dollars."""

import json
import re
from calendar import monthrange
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from time import monotonic
from typing import NamedTuple
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb

from second_brain import material_policy
from second_brain.ai_provider import Model, Object, Provider, Reply, request_body
from second_brain.preferences import read_preferences
from second_brain.task_versions import Connection, TaskSession
from second_brain.tasks import DEFAULT_ZONE

__all__ = [
    "AI",
    "KINDS",
    "STATES",
    "BudgetWarning",
    "Model",
    "Provider",
    "Result",
    "dollars",
    "initialize_ai",
    "revoke_ai",
]

INTERACTIVE = ThreadPoolExecutor(max_workers=8)

CHAT_KINDS = {
    "web": ("Веб-поиск", "Web"),
    "chat": ("Чат", "Fast"),
    "comparison": ("Чат · сравнение", "Standard"),
    "analysis": ("Чат · анализ", "Advanced"),
}
KINDS = {
    **CHAT_KINDS,
    "knowledge": ("Организация знаний", "Fast"),
    "time": ("Срок", "Fast"),
    "plan": ("План", "Fast"),
    "speech": ("Речь", "Fast"),
    "title": ("Заголовок", "Fast"),
    "summary": ("Конспект", "Standard"),
    "structure": ("Структура", "Standard"),
    "develop": ("Развитие мысли", "Advanced"),
    "verify": ("Проверка", "Advanced"),
}


PRIVATE_REFERENCE = re.compile(
    r"(?<![\w:/])(?:[\w.-]+\.[a-z]{2,}\S*\?|[\w.-]+[\\/]\S+\.[\w-]+\b)|"
    r"https?://\S*\?|file:/|(?<![\w:/])//\S|(?<![\w/])(?:[a-z]:[\\/]|\\\\|(?:~|\.{1,2})[\\/]|/(?!/))\S",
    re.IGNORECASE,
)


def restricted(value: object) -> bool:
    """Check original strings, before JSON escaping can hide a path boundary."""
    if isinstance(value, str):
        return bool(PRIVATE_REFERENCE.search(value))
    if isinstance(value, dict):
        return any(restricted(k) or restricted(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(restricted(item) for item in value)
    return False


def initialize_ai(db: Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS ai_accounts (
            bot_id bigint, owner_id bigint, test boolean, monthly numeric NOT NULL DEFAULT 15,
            paused boolean NOT NULL DEFAULT false, enabled boolean NOT NULL DEFAULT true,
            selected jsonb NOT NULL DEFAULT '{}', revision bigint NOT NULL DEFAULT 0,
            last_command bigint NOT NULL DEFAULT 0, threshold numeric NOT NULL DEFAULT 0.05,
            failure text NOT NULL DEFAULT '',
            PRIMARY KEY(bot_id,owner_id,test)
        );
        ALTER TABLE ai_accounts ADD COLUMN IF NOT EXISTS catalog text NOT NULL DEFAULT '';
        CREATE TABLE IF NOT EXISTS ai_months (
            bot_id bigint, owner_id bigint, test boolean, period date, zone text NOT NULL,
            monthly numeric NOT NULL, peak int NOT NULL DEFAULT 0, warned int NOT NULL DEFAULT 0, PRIMARY KEY(bot_id,owner_id,test,period)
        );
        ALTER TABLE ai_accounts ADD COLUMN IF NOT EXISTS classify boolean NOT NULL DEFAULT false,
                                ADD COLUMN IF NOT EXISTS knowledge_baseline uuid[] NOT NULL DEFAULT '{}',
                                ADD COLUMN IF NOT EXISTS knowledge_limit numeric NOT NULL DEFAULT 3;
        ALTER TABLE ai_months ADD COLUMN IF NOT EXISTS knowledge_limit numeric NOT NULL DEFAULT 3;
        CREATE TABLE IF NOT EXISTS ai_jobs (
            bot_id bigint, owner_id bigint,test boolean, job uuid, kind text NOT NULL,
            resumes int NOT NULL DEFAULT 0, priority int NOT NULL DEFAULT 0, position bigint GENERATED ALWAYS AS IDENTITY, started timestamptz,
            fingerprint text NOT NULL DEFAULT '', state text NOT NULL, result jsonb, quote numeric, revision bigint,
            PRIMARY KEY(bot_id,owner_id,test,job)
        );
        ALTER TABLE ai_accounts ADD COLUMN IF NOT EXISTS web boolean NOT NULL DEFAULT false,
                            ADD COLUMN IF NOT EXISTS chat boolean NOT NULL DEFAULT false,
                            ADD COLUMN IF NOT EXISTS chat_epoch bigint NOT NULL DEFAULT 0;
        ALTER TABLE ai_accounts ADD COLUMN IF NOT EXISTS access_epoch bigint NOT NULL DEFAULT 0;
        ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS access_epoch bigint NOT NULL DEFAULT 0;
        ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS archive_stage text;
        ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS enqueued_at timestamptz NOT NULL DEFAULT now();
        ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS output_limit int NOT NULL DEFAULT 1024;
        ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS blocked text;
        ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS answer_hold numeric NOT NULL DEFAULT 0,
                            ADD COLUMN IF NOT EXISTS subject uuid,
                            ADD COLUMN IF NOT EXISTS source_version text,
                            ADD COLUMN IF NOT EXISTS dictionary uuid;
        CREATE TABLE IF NOT EXISTS ai_attempts (
            bot_id bigint, owner_id bigint,test boolean, job uuid, attempt uuid PRIMARY KEY,
            day date NOT NULL, model text NOT NULL, upper_bound numeric NOT NULL, actual numeric,
            FOREIGN KEY(bot_id,owner_id,test,job) REFERENCES ai_jobs
        )
    """)


def revoke_ai(
    db: Connection, bot_id: int, owner_id: int, test: bool | None = None
) -> None:
    """Cancel pending work without losing open reservations or late settlements."""
    # Include dictations without an AI job yet and their open drafts.
    db.execute(
        """WITH closed AS (
            UPDATE telegram_captures SET private=true
            WHERE bot_id=%s AND chat_id=%s AND pending_text IS NOT NULL
              AND (analyzing OR voice_file IS NOT NULL AND prompt IS NULL AND plan IS NULL)
            RETURNING reply_to
        )
        UPDATE telegram_captures SET private=true
        WHERE bot_id=%s AND chat_id=%s AND prompt IS NOT NULL AND plan IS NULL
          AND EXISTS (SELECT FROM closed WHERE reply_to=ANY(prompt_ids))""",
        (bot_id, owner_id, bot_id, owner_id),
    )
    db.execute(
        """UPDATE ai_accounts SET access_epoch=access_epoch+1, revision=revision+1
        WHERE bot_id=%s AND owner_id=%s AND test=coalesce(%s,test)""",
        (bot_id, owner_id, test),
    )
    db.execute(
        """UPDATE ai_jobs SET state='denied', blocked=NULL
        WHERE bot_id=%s AND owner_id=%s AND test=coalesce(%s,test)
        AND state IN ('waiting','local','approval','approved','temporary','key')""",
        (bot_id, owner_id, test),
    )


class Account(NamedTuple):
    monthly: Decimal
    paused: bool
    enabled: bool
    selected: dict[str, str]
    revision: int
    threshold: Decimal
    failure: str
    access_epoch: int
    classify: bool
    knowledge_limit: Decimal
    chat: bool
    chat_epoch: int
    web: bool


class ArchiveRequest(NamedTuple):
    stage: str
    document: UUID
    version: str
    dictionary: UUID | None


@dataclass(frozen=True)
class Request:
    identifier: UUID
    kind: str
    data: str
    instructions: str
    allowed: Callable[[Connection], bool]
    background: bool
    deadline: float
    validate: Callable[[Object], bool] | None
    max_output: int
    answer: tuple[UUID, Decimal] | None
    archive: ArchiveRequest | None


class Result(NamedTuple):
    status: str
    value: Object | None = None


STATES = {
    "waiting": "Ожидает",
    "approved": "Доплата разрешена",
    "ready": "Готово",
    "settled": "Сверено",
    "overrun": "Подтвердите перерасход",
    "disabled": "AI отключён",
    "denied": "Доступ закрыт",
    "budget": "Недостаточно средств AI",
    "paused": "Фон приостановлен",
    "unavailable": "Нет модели или тарифа",
    "key": "Проверьте ключ AI",
    "review": "Нужна сверка списания",
    "invalid": "Неверный формат ответа AI",
    "late": "Время ожидания AI истекло",
    "temporary": "Временный отказ AI",
    "approval": "Нужно подтверждение доплаты",
    "running": "Выполняется",
    "cancelled": "Отменено",
    "stale": "Настройки изменились",
}


def dollars(amount: Decimal, *, exact: bool = False) -> str:
    if exact and amount != round(amount, 2):
        return f"${amount:f}".rstrip("0").replace(".", ",")
    return f"${amount:.2f}".replace(".", ",")


class BudgetWarning(NamedTuple):
    text: str
    retry: Callable[[], None]


@dataclass(frozen=True)
class AI:
    session: TaskSession
    provider: Provider | None
    clock: Callable[[], datetime]
    zone: str = DEFAULT_ZONE
    expires: datetime | None = None

    @property
    def owner(self) -> tuple[int, int, bool]:
        return (
            self.session.bot_id,
            self.session.owner_id,
            bool(self.provider and self.provider.test),
        )

    def lock(self, db: Connection) -> Account:
        web = self.provider.web if self.provider else None
        catalog = self.provider.models if self.provider else ()
        catalog_hash = sha256(
            repr((catalog, web.name, web.price) if web else catalog).encode()
        ).hexdigest()
        db.execute(
            """INSERT INTO ai_accounts(bot_id,owner_id,test,catalog) VALUES(%s,%s,%s,%s)
               ON CONFLICT(bot_id,owner_id,test) DO UPDATE SET catalog=EXCLUDED.catalog,
               revision=ai_accounts.revision+1 WHERE ai_accounts.catalog<>EXCLUDED.catalog""",
            (*self.owner, catalog_hash),
        )
        row = db.execute(
            "SELECT monthly,paused,enabled,selected,revision,threshold,failure,access_epoch,classify,knowledge_limit,chat,chat_epoch,web FROM ai_accounts WHERE bot_id=%s AND owner_id=%s AND test=%s FOR UPDATE",
            self.owner,
        ).fetchone()
        assert row
        db.execute(
            """UPDATE ai_jobs SET state='review' WHERE bot_id=%s AND owner_id=%s AND test=%s
            AND state='running' AND started<%s::timestamptz-interval '2 minutes'""",
            (*self.owner, self.clock()),
        )
        state = Account(*row)
        db.execute(
            """UPDATE ai_jobs SET state='stale',blocked=NULL WHERE bot_id=%s AND owner_id=%s AND test=%s
            AND (state IN ('approval','approved') OR (kind='knowledge' AND state IN ('waiting','local'))) AND revision<>%s""",
            (*self.owner, state.revision),
        )
        return state

    def connected(self, state: Account) -> bool:
        return bool(
            self.provider
            and self.provider.models
            and ((self.provider.key and self.provider.activated) or self.provider.test)
            and state.enabled
            and not state.failure
        )

    def enabled(self) -> bool:
        with psycopg.connect(self.session.database) as db:
            return self.connected(self.lock(db))

    def current(self, identifier: UUID) -> bool:
        """Check connection and revocation immediately before using a previously issued answer."""
        with psycopg.connect(self.session.database) as db:
            return self.current_locked(db, self.lock(db), identifier)

    def current_locked(self, db: Connection, state: Account, identifier: UUID) -> bool:
        return self.connected(state) and bool(
            db.execute(
                """SELECT 1 FROM ai_jobs
                WHERE bot_id=%s AND owner_id=%s AND test=%s AND job=%s
                AND state='ready' AND access_epoch=%s""",
                (*self.owner, identifier, state.access_epoch),
            ).fetchone()
        )

    def paused(self) -> bool:
        with psycopg.connect(self.session.database) as db:
            state = self.lock(db)
            return (
                state.paused
                or sum(self.totals(db, self.today(db))) * 10 >= state.monthly * 9
            )

    def retired(self, kind: str) -> bool:
        return kind in material_policy.RETIRED_AI and not (
            material_policy.SOURCE_SUMMARIES and self.provider and self.provider.test
        )

    def model(self, state: Account, kind: str) -> Model | None:
        if not self.provider or self.retired(kind):
            return None
        if kind in CHAT_KINDS and not state.chat:
            return None
        if kind == "web":
            web = self.provider.web
            return Model(web.name, "Web", web.price) if state.web and web else None
        name = state.selected.get(kind)
        return next(
            (
                m
                for m in self.provider.models
                if (m.name == name if name else m.level == KINDS[kind][1])
            ),
            None,
        )

    def estimate(
        self, kind: str, payload: Object, instructions: str, max_output: int = 1024
    ) -> Decimal | None:
        with psycopg.connect(self.session.database) as db:
            model = self.model(self.lock(db), kind)
            return model.price(model.max_input, max_output) if model else None

    def today(self, db: Connection) -> date:
        # Keep the open month's boundaries stable until the original zone rolls over.
        now = self.clock()
        latest = db.execute(
            """SELECT period,zone FROM ai_months WHERE bot_id=%s AND owner_id=%s AND test=%s
            ORDER BY period DESC LIMIT 1""",
            self.owner,
        ).fetchone()
        if latest:
            original = now.astimezone(ZoneInfo(latest[1])).date()
            if original.replace(day=1) == latest[0]:
                return original
        zone = read_preferences(db, *self.owner[:2], self.zone).zone
        day = now.astimezone(ZoneInfo(zone)).date()
        if latest and day.replace(day=1) == latest[0]:
            return day
        db.execute(
            """INSERT INTO ai_months(bot_id,owner_id,test,period,zone,monthly,knowledge_limit)
            SELECT bot_id,owner_id,test,%s,%s,monthly,knowledge_limit FROM ai_accounts
            WHERE bot_id=%s AND owner_id=%s AND test=%s ON CONFLICT DO NOTHING""",
            (day.replace(day=1), zone, *self.owner),
        )
        return day

    def reconcile(
        self, identifier: UUID, actual: Decimal, *, confirm: bool = False
    ) -> str:
        with psycopg.connect(self.session.database) as db:
            self.lock(db)
            key = (*self.owner, identifier)
            row = db.execute(
                """SELECT attempt,actual,upper_bound,blocked FROM ai_attempts
                JOIN ai_jobs USING(bot_id,owner_id,test,job)
                WHERE bot_id=%s AND owner_id=%s AND test=%s AND job=%s
                AND state='review' AND (actual IS NULL OR actual>upper_bound)""",
                key,
            ).fetchone()
            if not row or not actual.is_finite() or actual < 0:
                return "missing"
            attempt, known, upper, blocked = row
            if (blocked == "overrun") != confirm or (
                known is not None and known != actual
            ):
                return "mismatch"
            if known is None:
                db.execute(
                    "UPDATE ai_attempts SET actual=%s WHERE attempt=%s",
                    (actual, attempt),
                )
                if actual > upper:
                    db.execute(
                        "UPDATE ai_accounts SET failure='review',revision=revision+1 WHERE bot_id=%s AND owner_id=%s AND test=%s",
                        self.owner,
                    )
                    db.execute(
                        "UPDATE ai_jobs SET blocked='overrun' WHERE bot_id=%s AND owner_id=%s AND test=%s AND job=%s",
                        key,
                    )
                    return "overrun"
            db.execute(
                "UPDATE ai_jobs SET state='settled',blocked=NULL WHERE bot_id=%s AND owner_id=%s AND test=%s AND job=%s",
                key,
            )
            db.execute(
                """UPDATE ai_accounts SET failure='',revision=revision+1 WHERE bot_id=%s AND owner_id=%s AND test=%s
                AND failure='review' AND NOT EXISTS(SELECT FROM ai_jobs JOIN ai_attempts USING(bot_id,owner_id,test,job)
                WHERE bot_id=%s AND owner_id=%s AND test=%s AND state='review' AND actual>upper_bound)""",
                (*self.owner, *self.owner),
            )
            return "settled"

    def totals(
        self, db: Connection, day: date, *, knowledge: bool = False
    ) -> tuple[Decimal, Decimal]:
        row = db.execute(
            """SELECT coalesce(sum(paid),0),coalesce(sum(reserved),0) FROM (
                SELECT job,sum(actual) AS paid,
                    coalesce(sum(upper_bound) FILTER(WHERE actual IS NULL),0)+max(answer_hold) AS reserved
                FROM ai_attempts JOIN ai_jobs USING(bot_id,owner_id,test,job)
                WHERE bot_id=%s AND owner_id=%s AND test=%s AND date_trunc('month',day)=%s
                AND (NOT %s OR kind='knowledge') GROUP BY job
            ) AS per_job""",
            (*self.owner, day.replace(day=1), knowledge),
        ).fetchone()
        assert row
        return Decimal(row[0]), Decimal(row[1])

    def _record_level(
        self, db: Connection, day: date, used: Decimal, limit: Decimal
    ) -> None:
        level = next((x for x in (100, 90, 80) if used * 100 >= limit * x), 0)
        if level:
            db.execute(
                """UPDATE ai_months SET peak=greatest(peak,%s)
                WHERE bot_id=%s AND owner_id=%s AND test=%s AND period=%s""",
                (level, *self.owner, day.replace(day=1)),
            )

    def warning(self) -> BudgetWarning | None:
        with psycopg.connect(self.session.database) as db:
            state = self.lock(db)
            day = self.today(db)
            self._record_level(
                db, day, sum(self.totals(db, day), Decimal(0)), state.monthly
            )
            return self._warning(db, day)

    def _warning(self, db: Connection, day: date) -> BudgetWarning | None:
        key = (*self.owner, day.replace(day=1))
        row = db.execute(
            """SELECT warned,peak FROM ai_months WHERE bot_id=%s AND owner_id=%s AND test=%s
            AND period=%s AND warned<peak FOR UPDATE""",
            key,
        ).fetchone()
        if not row:
            return None
        previous, peak = row
        db.execute(
            """UPDATE ai_months SET warned=peak WHERE bot_id=%s AND owner_id=%s AND test=%s
            AND period=%s""",
            key,
        )

        def retry() -> None:
            # Release only this claim, never a newer threshold. An unknown
            # delivery outcome stays claimed to avoid duplicate warnings.
            with psycopg.connect(self.session.database) as conn:
                conn.execute(
                    """UPDATE ai_months SET warned=%s WHERE bot_id=%s AND owner_id=%s AND test=%s
                    AND period=%s AND warned=%s""",
                    (previous, *key, peak),
                )

        action = {
            80: "Автоповышение отключено",
            90: "Платный фон и автоповторы остановлены",
            100: "Новые платные операции остановлены",
        }
        return BudgetWarning(
            f"Лимит AI достиг {peak}% с учётом резервов. {action[peak]}. Подробности в /budget.",
            retry,
        )

    def budget(self, period: date | None = None) -> tuple[str, BudgetWarning | None]:
        with psycopg.connect(self.session.database) as db:
            state = self.lock(db)
            today = self.today(db)
            period = period or today.replace(day=1)
            month = db.execute(
                "SELECT monthly,zone,knowledge_limit FROM ai_months WHERE bot_id=%s AND owner_id=%s AND test=%s AND period=%s",
                (*self.owner, period),
            ).fetchone()
            if not month:
                return "Период не найден.", None
            limit, zone, knowledge_limit = month
            paid, reserved = self.totals(db, period)
            classified, held = self.totals(db, period, knowledge=True)
            available = max(
                Decimal(0),
                min(limit - paid - reserved, knowledge_limit - classified - held),
            )
            amounts = db.execute(
                """SELECT coalesce(sum(greatest(upper_bound-actual,0)),0),
                coalesce(sum(upper_bound) FILTER(WHERE actual IS NULL AND state='review'),0)
                FROM ai_attempts JOIN ai_jobs USING(bot_id,owner_id,test,job)
                WHERE bot_id=%s AND owner_id=%s AND test=%s AND date_trunc('month',day)=%s""",
                (*self.owner, period),
            ).fetchone()
            assert amounts
            self._record_level(db, period, paid + reserved, limit)
            warning = self._warning(db, period)
            alert = warning.text if warning else ""
            rows = db.execute(
                """SELECT day,model,kind,sum(actual) FROM ai_attempts
                JOIN ai_jobs USING(bot_id,owner_id,test,job)
                WHERE bot_id=%s AND owner_id=%s AND test=%s AND date_trunc('month',day)=%s
                GROUP BY day,model,kind ORDER BY day DESC""",
                (*self.owner, period),
            ).fetchall()
            archive_rows = db.execute(
                """SELECT archive_stage,coalesce(sum(actual),0),
                          coalesce(sum(upper_bound) FILTER(WHERE actual IS NULL),0)
                   FROM ai_attempts JOIN ai_jobs USING(bot_id,owner_id,test,job)
                   WHERE bot_id=%s AND owner_id=%s AND test=%s AND archive_stage IS NOT NULL
                     AND date_trunc('month',day)=%s GROUP BY archive_stage ORDER BY archive_stage""",
                (*self.owner, period),
            ).fetchall()
            conversations = db.execute(
                """SELECT conversation,coalesce(sum(paid),0),sum(reserved) FROM (
                    SELECT conversation,job,sum(actual) AS paid,
                        coalesce(sum(upper_bound) FILTER(WHERE actual IS NULL),0)+max(answer_hold) AS reserved
                    FROM ai_attempts JOIN ai_jobs USING(bot_id,owner_id,test,job)
                    JOIN chat_turns ON (ai_attempts.bot_id,ai_attempts.owner_id,
                        CASE WHEN kind='web' THEN subject ELSE job END)=
                        (chat_turns.bot_id,chat_turns.owner_id,id)
                    WHERE ai_attempts.bot_id=%s AND ai_attempts.owner_id=%s AND ai_attempts.test=%s
                        AND date_trunc('month',day)=%s
                    GROUP BY conversation,job
                ) AS per_job GROUP BY conversation ORDER BY conversation""",
                (*self.owner, period),
            ).fetchall()
        if state.failure:
            alert += " " + STATES[state.failure] + ". Платные запросы остановлены."
        details = [
            f"{day:%d.%m} · {model} · {KINDS[kind][0]} · {dollars(value or Decimal(0))}"
            for day, model, kind, value in rows
        ]
        forecast = "Недостаточно данных"
        if period == today.replace(day=1) and today.day > 1:
            complete = sum(
                (value or Decimal(0) for day, _, _, value in rows if day < today),
                Decimal(0),
            )
            forecast = dollars(
                complete * monthrange(today.year, today.month)[1] / (today.day - 1)
            )
        return "\n".join(
            [
                f"{'Тестовые суммы' if self.owner[2] else 'Расходы AI'} · {period:%m.%Y} · {zone}",
                f"Прогноз {forecast}",
                *([alert] if alert else []),
                f"Лимит {dollars(limit, exact=True)} · Потрачено {dollars(paid, exact=True)}",
                f"Резерв {dollars(reserved, exact=True)} · Остаток {dollars(max(Decimal(0), limit - paid - reserved), exact=True)}",
                f"Освобождено {dollars(amounts[0], exact=True)} · На сверке {dollars(amounts[1], exact=True)}",
                f"Организация знаний · Лимит {dollars(knowledge_limit, exact=True)} · Потрачено {dollars(classified, exact=True)}",
                f"Резерв {dollars(held, exact=True)} · Доступно {dollars(available, exact=True)}",
                *(
                    f"{'Проба архива' if stage == 'trial' else 'Анализ архива'} · Потрачено {dollars(cost, exact=True)} · Резерв {dollars(reserve, exact=True)}"
                    for stage, cost, reserve in archive_rows
                ),
                *(
                    f"Диалог {identifier.hex[:8]} · {dollars(cost, exact=True)} · Резерв {dollars(held, exact=True)}"
                    for identifier, cost, held in conversations
                ),
                "Сохранение итогов · $0,00 · локально",
                *details,
            ]
        ), warning

    def enqueue(
        self,
        identifier: UUID,
        kind: str,
        allowed: Callable[[Connection], bool],
        *,
        background: bool = False,
        bulk: bool = False,
        max_output: int = 1024,
    ) -> bool:
        """Register a source reference only. The worker must re-read and validate it."""
        if self.retired(kind):
            return False
        with psycopg.connect(self.session.database) as db:
            state = self.lock(db)
            if not self.connected(state) or not self._allowed(db, allowed):
                return False
            priority = (
                3
                if bulk
                else 2
                if background
                else 1
                if kind in ("time", "plan", "speech")
                else 0
            )
            return bool(
                db.execute(
                    """INSERT INTO ai_jobs(bot_id,owner_id,test,job,kind,priority,state,output_limit,access_epoch)
                VALUES (%s,%s,%s,%s,%s,%s,'waiting',%s,%s) ON CONFLICT DO NOTHING""",
                    (
                        *self.owner,
                        identifier,
                        kind,
                        priority,
                        max_output,
                        state.access_epoch,
                    ),
                ).rowcount
            )

    def _stop_waiting(self, db: Connection, identifier: UUID, status: str) -> Result:
        db.execute(
            """UPDATE ai_jobs SET state=%s,blocked=NULL WHERE bot_id=%s AND owner_id=%s AND test=%s
            AND job=%s AND state IN ('waiting','approval','approved')""",
            (status, *self.owner, identifier),
        )
        return Result(status)

    def knowledge_blocked(
        self, db: Connection, state: Account, day: date, price: Decimal | None
    ) -> str | None:
        """Check both ceilings while holding the same account lock as interactive work."""
        if not state.classify or state.paused:
            return "paused"
        if price is None:
            return "unavailable"
        used = sum(self.totals(db, day), Decimal(0))
        if used * 10 >= state.monthly * 9:
            return "paused"
        classified = sum(self.totals(db, day, knowledge=True), Decimal(0))
        if (
            not state.knowledge_limit
            or classified + price > state.knowledge_limit
            or used + price > state.monthly
        ):
            return "budget"
        return None

    def ready_job(
        self, db: Connection, state: Account, used: Decimal, *, before: int = 4
    ) -> UUID | None:
        """Only runnable jobs may preempt others. Re-price pending work under the account lock."""
        first = None
        for job, kind, priority, status, limit, quote, old in db.execute(
            """SELECT job,kind,priority,state,output_limit,quote,blocked FROM ai_jobs
               WHERE bot_id=%s AND owner_id=%s AND test=%s AND state IN ('waiting','approved')
               AND priority<%s ORDER BY priority,position""",
            (*self.owner, before),
        ):
            model = self.model(state, kind)
            price = (
                quote
                if status == "approved"
                else model.price(model.max_input, limit)
                if model
                else None
            )
            reason = None
            if price is None or not 1 <= limit <= 1_000_000:
                reason = "unavailable"
            elif kind == "knowledge":
                reason = self.knowledge_blocked(db, state, self.today(db), price)
            elif price and used + price > state.monthly:
                reason = "budget"
            elif priority >= 2 and (
                state.paused or (price and used * 10 >= state.monthly * 9)
            ):
                reason = "paused"
            # An approved upgrade waits for the owner to reopen the original
            # action. It is visible in the queue but cannot preempt a worker.
            if not reason and first is None and (status != "approved" or before == 4):
                first = UUID(str(job))
            if reason != old:
                db.execute(
                    "UPDATE ai_jobs SET blocked=%s WHERE bot_id=%s AND owner_id=%s AND test=%s AND job=%s",
                    (reason, *self.owner, job),
                )
        return first

    def next_job(self) -> UUID | None:
        with psycopg.connect(self.session.database) as db:
            state = self.lock(db)
            if not self.connected(state):
                return None
            return self.ready_job(
                db, state, sum(self.totals(db, self.today(db)), Decimal(0))
            )

    def _remaining(self, deadline: float) -> float:
        seconds = deadline - monotonic()
        if self.expires:
            seconds = min(seconds, (self.expires - self.clock()).total_seconds())
        return seconds

    def ask(
        self,
        identifier: UUID,
        kind: str,
        payload: Object,
        instructions: str,
        allowed: Callable[[Connection], bool],
        *,
        background: bool = False,
        interactive: bool = False,
        validate: Callable[[Object], bool] | None = None,
        max_output: int = 1024,
        answer: tuple[UUID, Decimal] | None = None,
        archive: ArchiveRequest | None = None,
    ) -> Result:
        if self.retired(kind):
            return Result("disabled")
        timeout = (
            (self.expires - self.clock()).total_seconds()
            if self.expires
            else (1 if interactive else 60)
        )
        if timeout <= 0:
            return Result("late")
        deadline = monotonic() + timeout
        if restricted(payload):
            with psycopg.connect(self.session.database) as db:
                self.lock(db)
                return self._stop_waiting(db, identifier, "denied")
        if type(max_output) is not int or not 1 <= max_output <= 1000000:
            with psycopg.connect(self.session.database) as db:
                self.lock(db)
                return self._stop_waiting(db, identifier, "unavailable")
        request = Request(
            identifier,
            kind,
            json.dumps(payload, ensure_ascii=False, allow_nan=False),
            instructions,
            allowed,
            background,
            deadline,
            validate,
            max_output,
            answer,
            archive,
        )
        if not interactive:
            return self._run(request)
        work = INTERACTIVE.submit(self._run, request)
        while (remaining := self._remaining(deadline)) > 0:
            try:
                return work.result(timeout=min(remaining, 0.1))
            except TimeoutError:
                if work.done():
                    return work.result()
        work.cancel()
        return Result("late")

    def _allowed(self, db: Connection, allowed: Callable[[Connection], bool]) -> bool:
        mode = db.execute(
            "SELECT enabled FROM capture_privacy WHERE bot_id=%s AND owner_id=%s",
            self.owner[:2],
        ).fetchone()
        try:
            return not (mode and mode[0]) and allowed(db) is True
        except Exception:  # noqa: BLE001 - never disclose provider or source data
            return False

    def release_answer(self, db: Connection, turn: UUID) -> None:
        db.execute(
            """UPDATE ai_jobs SET answer_hold=0 WHERE bot_id=%s AND owner_id=%s AND test=%s
               AND kind='web' AND subject=%s AND answer_hold>0""",
            (*self.owner, turn),
        )

    def _run(self, request: Request) -> Result:
        if not self.provider:
            return Result("disabled")
        key = (*self.owner, request.identifier)
        kind = request.kind
        retried = False
        upgraded = False
        while True:
            attempt = uuid4()
            with psycopg.connect(self.session.database) as db:
                state = self.lock(db)
                if not self.connected(state):
                    return Result(state.failure or "disabled")
                if not self._allowed(db, request.allowed):
                    return self._stop_waiting(db, request.identifier, "denied")
                db.execute(
                    """UPDATE ai_jobs SET output_limit=%s WHERE bot_id=%s AND owner_id=%s AND test=%s
                    AND job=%s AND state='waiting' AND output_limit<>%s""",
                    (request.max_output, *key, request.max_output),
                )
                model = self.model(state, kind)
                if not model:
                    return Result("unavailable")
                inputs = model.max_input
                if kind in CHAT_KINDS and kind != "web":
                    body = request_body(
                        model.name,
                        request.data,
                        request.instructions,
                        request.max_output,
                    )
                    bound = model.chat_input_bound(body)
                    if bound is None:
                        return Result("unavailable")
                    inputs = bound
                upper = model.price(inputs, request.max_output)
                if upper is None:
                    return Result("unavailable")
                next_level = {"Fast": "Standard", "Standard": "Advanced"}.get(
                    model.level
                )
                better = (
                    None
                    if kind == "knowledge" or kind in CHAT_KINDS
                    else next(
                        (m for m in self.provider.models if m.level == next_level), None
                    )
                )
                quote = (
                    better.price(better.max_input, request.max_output)
                    if better
                    else None
                )
                fingerprint = sha256(
                    json.dumps(
                        [
                            kind,
                            request.data,
                            request.instructions,
                            request.max_output,
                            model.name,
                            better.name if better else None,
                            str(quote),
                        ]
                    ).encode()
                ).hexdigest()
                if kind in CHAT_KINDS:
                    # No cache or content-derived identifier for conversations.
                    fingerprint = ""
                previous = db.execute(
                    """SELECT fingerprint,state,result,revision,kind,priority,access_epoch,subject FROM ai_jobs
                    WHERE bot_id=%s AND owner_id=%s AND test=%s AND job=%s""",
                    key,
                ).fetchone()
                priority = (
                    2
                    if request.background
                    else 1
                    if request.kind in ("time", "plan", "speech")
                    else 0
                )
                if previous:
                    if previous[6] != state.access_epoch:
                        return self._stop_waiting(db, request.identifier, "denied")
                    if previous[1] == "cancelled":
                        return Result("cancelled")
                    if previous[4] != kind or (
                        previous[0] and previous[0] != fingerprint
                    ):
                        return self._stop_waiting(db, request.identifier, "stale")
                    priority = previous[5]
                    if previous[1] == "approved":
                        if previous[3] != state.revision:
                            return Result("stale")
                        upgraded = True
                    elif previous[1] != "waiting" and not retried and not upgraded:
                        return Result(previous[1], previous[2])
                # Exchange the search hold for the real generation attempt under one lock.
                if kind in CHAT_KINDS and kind != "web":
                    self.release_answer(db, request.identifier)
                day = self.today(db)
                used = sum(self.totals(db, day), Decimal(0))
                if kind == "knowledge":
                    body = request_body(
                        model.name,
                        request.data,
                        request.instructions,
                        request.max_output,
                    )
                    if (
                        (not previous and not request.archive)
                        or not request.background
                        or len(json.dumps(body).encode())
                        > model.knowledge_capacity(test=self.owner[2])
                    ):
                        return self._stop_waiting(db, request.identifier, "unavailable")
                    if db.execute(
                        """SELECT 1 FROM ai_jobs WHERE bot_id=%s AND owner_id=%s AND test=%s
                        AND kind='knowledge' AND subject=%s AND job<>%s AND fingerprint=%s""",
                        (
                            *self.owner,
                            request.archive.document
                            if request.archive
                            else previous[7]
                            if previous
                            else None,
                            request.identifier,
                            fingerprint,
                        ),
                    ).fetchone():
                        return self._stop_waiting(db, request.identifier, "stale")
                    reason = self.knowledge_blocked(db, state, day, upper)
                    if reason:
                        return self._stop_waiting(db, request.identifier, reason)
                if upgraded:
                    if not better or quote is None:
                        return Result("unavailable")
                    if (
                        previous
                        and previous[1] != "approved"
                        and used * 5 >= state.monthly * 4
                    ):
                        return Result("invalid")
                    model, upper = better, quote
                if priority and self.ready_job(db, state, used, before=priority):
                    return Result("paused")
                if (priority >= 2 and state.paused) or (
                    upper
                    and (priority >= 2 or retried)
                    and used * 10 >= state.monthly * 9
                ):
                    return Result("paused")
                total = upper + (request.answer[1] if request.answer else Decimal(0))
                if total and used + total > state.monthly:
                    return Result("budget")
                if self._remaining(request.deadline) <= 0:
                    return Result("late")
                db.execute(
                    """INSERT INTO ai_jobs(bot_id,owner_id,test,job,kind,fingerprint,state,started,priority,access_epoch)
                    VALUES (%s,%s,%s,%s,%s,%s,'running',%s,%s,%s) ON CONFLICT(bot_id,owner_id,test,job)
                    DO UPDATE SET state='running',blocked=NULL,started=EXCLUDED.started,fingerprint=EXCLUDED.fingerprint""",
                    (
                        *key,
                        kind,
                        fingerprint,
                        self.clock(),
                        priority,
                        state.access_epoch,
                    ),
                )
                if request.archive:
                    db.execute(
                        """UPDATE ai_jobs SET archive_stage=%s,subject=%s,source_version=%s,dictionary=%s
                        WHERE bot_id=%s AND owner_id=%s AND test=%s AND job=%s""",
                        (*request.archive, *key),
                    )
                if request.answer:
                    db.execute(
                        """UPDATE ai_jobs SET subject=%s,answer_hold=%s
                        WHERE bot_id=%s AND owner_id=%s AND test=%s AND job=%s""",
                        (*request.answer, *key),
                    )
                self._record_level(db, day, used + total, state.monthly)
                db.execute(
                    "INSERT INTO ai_attempts VALUES (%s,%s,%s,%s,%s,%s,%s,%s,NULL)",
                    (*key, attempt, day, model.name, upper),
                )
            with psycopg.connect(self.session.database) as db:
                current = self.lock(db)
                permitted = state == current and self._allowed(db, request.allowed)
            timeout = self._remaining(request.deadline)
            if not permitted or timeout <= 0:
                if request.archive:
                    # Only this branch proves that no provider request was made.
                    # Release this reservation and invalidate its approval together.
                    with psycopg.connect(self.session.database) as db:
                        self.lock(db)
                        removed = db.execute(
                            "DELETE FROM ai_attempts WHERE attempt=%s AND actual IS NULL",
                            (attempt,),
                        ).rowcount
                        if removed:
                            db.execute(
                                """DELETE FROM ai_jobs WHERE bot_id=%s AND owner_id=%s
                                AND test=%s AND job=%s AND archive_stage IS NOT NULL""",
                                key,
                            )
                            db.execute(
                                "UPDATE archive_analysis SET epoch=epoch+1 WHERE bot_id=%s AND owner_id=%s",
                                self.owner[:2],
                            )
                    return Result("denied" if not permitted else "late")
                reply = Reply("denied" if not permitted else "late", Decimal(0))
            elif kind == "web":
                assert self.provider.web
                reply = self.provider.web.request(request.data, timeout)
            else:
                reply = self.provider.request(
                    model,
                    request.data,
                    request.instructions,
                    request.max_output,
                    timeout,
                )
            result = Result(reply.status, reply.value)
            try:
                insufficient = (
                    result.value is not None
                    and request.validate
                    and not request.validate(result.value)
                )
            except Exception:  # noqa: BLE001 - never disclose provider or source data
                insufficient = True
            if insufficient:
                result = Result("invalid")
            with psycopg.connect(self.session.database) as db:
                current = self.lock(db)
                charged = db.execute(
                    "UPDATE ai_attempts SET actual=%s WHERE attempt=%s AND actual IS NULL",
                    (reply.cost, attempt),
                ).rowcount
                if not charged:
                    return Result("settled")
                if reply.status == "key":
                    db.execute(
                        "UPDATE ai_accounts SET failure='key',revision=revision+1 WHERE bot_id=%s AND owner_id=%s AND test=%s",
                        self.owner,
                    )
                if reply.cost is None:
                    result = Result("review")
                elif reply.cost > upper:
                    db.execute(
                        "UPDATE ai_accounts SET failure='review',revision=revision+1 WHERE bot_id=%s AND owner_id=%s AND test=%s",
                        self.owner,
                    )
                    result = Result("review")
                elif (
                    state.access_epoch != current.access_epoch
                    or not self.connected(current)
                    or not self._allowed(db, request.allowed)
                ):
                    result = Result("denied")
                elif self._remaining(request.deadline) <= 0:
                    result = Result("late")
                elif (
                    insufficient
                    and not upgraded
                    and better
                    and quote is not None
                    and current == state
                ):
                    if model.level == "Standard" and quote > state.threshold:
                        result = Result("approval")
                    elif sum(self.totals(db, self.today(db))) * 5 < state.monthly * 4:
                        db.execute(
                            "UPDATE ai_jobs SET state='invalid' WHERE bot_id=%s AND owner_id=%s AND test=%s AND job=%s",
                            key,
                        )
                        upgraded = True
                        continue
                db.execute(
                    """UPDATE ai_jobs SET state=%s,result=%s,quote=%s,revision=%s WHERE bot_id=%s AND owner_id=%s AND test=%s AND job=%s""",
                    (
                        result.status,
                        Jsonb(result.value)
                        if result.value is not None and kind not in CHAT_KINDS
                        else None,
                        quote,
                        current.revision,
                        *key,
                    ),
                )
            if (
                kind != "knowledge"
                and kind not in CHAT_KINDS
                and result.status == "temporary"
                and not retried
                and not upgraded
            ):
                retried = True
                continue
            return result

    def cost(self, identifier: UUID) -> tuple[Decimal, Decimal]:
        with psycopg.connect(self.session.database) as db:
            row = db.execute(
                """SELECT coalesce(sum(actual),0),coalesce(sum(upper_bound) FILTER(WHERE actual IS NULL),0)
                FROM ai_attempts WHERE bot_id=%s AND owner_id=%s AND test=%s AND job=%s""",
                (*self.owner, identifier),
            ).fetchone()
            assert row
            return Decimal(row[0]), Decimal(row[1])
