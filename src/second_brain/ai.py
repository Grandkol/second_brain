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

from second_brain.ai_provider import Model, Object, Provider, Reply
from second_brain.preferences import read_preferences
from second_brain.task_versions import Connection, TaskSession
from second_brain.tasks import DEFAULT_ZONE

__all__ = [
    "AI",
    "KINDS",
    "STATES",
    "Model",
    "Provider",
    "Result",
    "dollars",
    "initialize_ai",
]

INTERACTIVE = ThreadPoolExecutor(max_workers=8)

KINDS = {
    "time": ("Срок", "Fast"),
    "plan": ("План", "Fast"),
    "speech": ("Речь", "Fast"),
    "title": ("Заголовок", "Fast"),
    "summary": ("Конспект", "Standard"),
    "structure": ("Структура", "Standard"),
    "develop": ("Развитие мысли", "Advanced"),
    "verify": ("Проверка", "Advanced"),
}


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
        CREATE TABLE IF NOT EXISTS ai_months (
            bot_id bigint, owner_id bigint, test boolean, period date, zone text NOT NULL,
            monthly numeric NOT NULL, peak int NOT NULL DEFAULT 0, warned int NOT NULL DEFAULT 0, PRIMARY KEY(bot_id,owner_id,test,period)
        );
        CREATE TABLE IF NOT EXISTS ai_jobs (
            bot_id bigint, owner_id bigint,test boolean, job uuid, kind text NOT NULL,
            resumes int NOT NULL DEFAULT 0, priority int NOT NULL DEFAULT 0, position bigint GENERATED ALWAYS AS IDENTITY, started timestamptz,
            fingerprint text NOT NULL DEFAULT '', state text NOT NULL, result jsonb, quote numeric, revision bigint,
            PRIMARY KEY(bot_id,owner_id,test,job)
        );
        CREATE TABLE IF NOT EXISTS ai_attempts (
            bot_id bigint, owner_id bigint,test boolean, job uuid, attempt uuid PRIMARY KEY,
            day date NOT NULL, model text NOT NULL, upper_bound numeric NOT NULL, actual numeric,
            FOREIGN KEY(bot_id,owner_id,test,job) REFERENCES ai_jobs
        )
    """)


class Account(NamedTuple):
    monthly: Decimal
    paused: bool
    enabled: bool
    selected: dict[str, str]
    revision: int
    threshold: Decimal
    failure: str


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


class Result(NamedTuple):
    status: str
    value: Object | None = None


STATES = {
    "waiting": "Ожидает",
    "approved": "Доплата разрешена",
    "ready": "Готово",
    "settled": "Сверено",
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


def dollars(amount: Decimal) -> str:
    return f"${amount:.2f}".replace(".", ",")


@dataclass(frozen=True)
class AI:
    session: TaskSession
    provider: Provider | None
    clock: Callable[[], datetime]
    zone: str = DEFAULT_ZONE

    @property
    def owner(self) -> tuple[int, int, bool]:
        return (
            self.session.bot_id,
            self.session.owner_id,
            bool(self.provider and self.provider.test),
        )

    def lock(self, db: Connection) -> Account:
        db.execute(
            "INSERT INTO ai_accounts(bot_id,owner_id,test) VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
            self.owner,
        )
        row = db.execute(
            "SELECT monthly,paused,enabled,selected,revision,threshold,failure FROM ai_accounts WHERE bot_id=%s AND owner_id=%s AND test=%s FOR UPDATE",
            self.owner,
        ).fetchone()
        assert row
        db.execute(
            """UPDATE ai_jobs SET state='review' WHERE bot_id=%s AND owner_id=%s AND test=%s
            AND state='running' AND started<%s::timestamptz-interval '2 minutes'""",
            (*self.owner, self.clock()),
        )
        return Account(*row)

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

    def paused(self) -> bool:
        with psycopg.connect(self.session.database) as db:
            state = self.lock(db)
            return (
                state.paused
                or sum(self.totals(db, self.today(db))) * 10 >= state.monthly * 9
            )

    def model(self, state: Account, kind: str) -> Model | None:
        if not self.provider:
            return None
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
            """INSERT INTO ai_months SELECT bot_id,owner_id,test,%s,%s,monthly FROM ai_accounts
            WHERE bot_id=%s AND owner_id=%s AND test=%s ON CONFLICT DO NOTHING""",
            (day.replace(day=1), zone, *self.owner),
        )
        return day

    def reconcile(self, identifier: UUID, actual: Decimal) -> bool:
        with psycopg.connect(self.session.database) as db:
            self.lock(db)
            key = (*self.owner, identifier)
            if actual < 0 or not actual.is_finite():
                return False
            row = db.execute(
                """UPDATE ai_jobs SET state='settled' WHERE bot_id=%s AND owner_id=%s AND test=%s AND job=%s
                AND state='review' RETURNING job""",
                key,
            ).fetchone()
            if not row:
                return False
            changed = db.execute(
                """UPDATE ai_attempts SET actual=%s WHERE bot_id=%s AND owner_id=%s AND test=%s AND job=%s
                AND actual IS NULL RETURNING upper_bound""",
                (actual, *key),
            ).fetchone()
            if changed and actual > changed[0]:
                db.execute(
                    "UPDATE ai_accounts SET failure='review',revision=revision+1 WHERE bot_id=%s AND owner_id=%s AND test=%s",
                    self.owner,
                )
                db.execute(
                    "UPDATE ai_jobs SET state='review' WHERE bot_id=%s AND owner_id=%s AND test=%s AND job=%s",
                    key,
                )
            elif not changed:
                db.execute(
                    """UPDATE ai_accounts SET failure='',revision=revision+1 WHERE bot_id=%s AND owner_id=%s AND test=%s
                    AND failure='review' AND NOT EXISTS(SELECT FROM ai_jobs JOIN ai_attempts USING(bot_id,owner_id,test,job)
                    WHERE bot_id=%s AND owner_id=%s AND test=%s AND state='review' AND actual>upper_bound)""",
                    (*self.owner, *self.owner),
                )
            return True

    def totals(self, db: Connection, day: date) -> tuple[Decimal, Decimal]:
        row = db.execute(
            """SELECT coalesce(sum(actual),0),coalesce(sum(upper_bound) FILTER(WHERE actual IS NULL),0)
            FROM ai_attempts WHERE bot_id=%s AND owner_id=%s AND test=%s AND date_trunc('month',day)=%s""",
            (*self.owner, day.replace(day=1)),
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

    def warning(self) -> str:
        with psycopg.connect(self.session.database) as db:
            state = self.lock(db)
            day = self.today(db)
            self._record_level(
                db, day, sum(self.totals(db, day), Decimal(0)), state.monthly
            )
            return self._warning(db, day)

    def _warning(self, db: Connection, day: date) -> str:
        row = db.execute(
            """UPDATE ai_months SET warned=peak WHERE bot_id=%s AND owner_id=%s AND test=%s AND period=%s
            AND warned<peak RETURNING peak""",
            (*self.owner, day.replace(day=1)),
        ).fetchone()
        if not row:
            return ""
        action = {
            80: "Автоповышение отключено",
            90: "Платный фон и автоповторы остановлены",
            100: "Новые платные операции остановлены",
        }
        return f"Лимит AI достиг {row[0]}% с учётом резервов. {action[row[0]]}. Подробности в /budget."

    def budget(self, period: date | None = None) -> str:
        with psycopg.connect(self.session.database) as db:
            state = self.lock(db)
            today = self.today(db)
            period = period or today.replace(day=1)
            month = db.execute(
                "SELECT monthly,zone FROM ai_months WHERE bot_id=%s AND owner_id=%s AND test=%s AND period=%s",
                (*self.owner, period),
            ).fetchone()
            if not month:
                return "Период не найден."
            limit, zone = month
            paid, reserved = self.totals(db, period)
            self._record_level(db, period, paid + reserved, limit)
            alert = self._warning(db, period)
            rows = db.execute(
                """SELECT day,model,kind,sum(actual) FROM ai_attempts
                JOIN ai_jobs USING(bot_id,owner_id,test,job)
                WHERE bot_id=%s AND owner_id=%s AND test=%s AND date_trunc('month',day)=%s
                GROUP BY day,model,kind ORDER BY day DESC""",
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
                f"Лимит {dollars(limit)} · Потрачено {dollars(paid)}",
                f"Резерв {dollars(reserved)} · Остаток {dollars(max(Decimal(0), limit - paid - reserved))}",
                *details,
            ]
        )

    def enqueue(
        self,
        identifier: UUID,
        kind: str,
        allowed: Callable[[Connection], bool],
        *,
        background: bool = False,
        bulk: bool = False,
    ) -> bool:
        """Register a source reference only. The worker must re-read and validate it."""
        with psycopg.connect(self.session.database) as db:
            if not self.connected(self.lock(db)) or not self._allowed(db, allowed):
                return False
            priority = 3 if bulk else 2 if background else 0
            return bool(
                db.execute(
                    """INSERT INTO ai_jobs(bot_id,owner_id,test,job,kind,priority,state)
                VALUES (%s,%s,%s,%s,%s,%s,'waiting') ON CONFLICT DO NOTHING""",
                    (*self.owner, identifier, kind, priority),
                ).rowcount
            )

    def next_job(self) -> UUID | None:
        with psycopg.connect(self.session.database) as db:
            state = self.lock(db)
            if not self.connected(state):
                return None
            paused = (
                state.paused
                or sum(self.totals(db, self.today(db))) * 10 >= state.monthly * 9
            )
            row = db.execute(
                """SELECT job FROM ai_jobs WHERE bot_id=%s AND owner_id=%s AND test=%s
                AND state IN ('waiting','approved') AND (priority<2 OR NOT %s)
                ORDER BY priority,position LIMIT 1""",
                (*self.owner, paused),
            ).fetchone()
            return UUID(str(row[0])) if row else None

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
    ) -> Result:
        deadline = monotonic() + (1 if interactive else 60)
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        if re.search(
            r'https?://[^\s"]*\?|file:/|(?:^|[\s"(])(?:[a-z]:[\\/]|(?:~|\.\.)?/[^/\s"]+/)',
            data,
            re.IGNORECASE,
        ):
            return Result("denied")
        if type(max_output) is not int or not 1 <= max_output <= 1000000:
            return Result("unavailable")
        request = Request(
            identifier,
            kind,
            data,
            instructions,
            allowed,
            background,
            deadline,
            validate,
            max_output,
        )
        if not interactive:
            return self._run(request)
        work = INTERACTIVE.submit(self._run, request)
        try:
            return work.result(timeout=max(0, deadline - monotonic()))
        except TimeoutError:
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
                model = self.model(state, kind)
                if (
                    not model
                    or (upper := model.price(model.max_input, request.max_output))
                    is None
                ):
                    return Result("unavailable")
                next_level = {"Fast": "Standard", "Standard": "Advanced"}.get(
                    model.level
                )
                better = next(
                    (m for m in self.provider.models if m.level == next_level), None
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
                if not self._allowed(db, request.allowed):
                    return Result("denied")
                previous = db.execute(
                    """SELECT fingerprint,state,result,revision,kind,priority FROM ai_jobs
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
                    if previous[1] == "cancelled":
                        return Result("cancelled")
                    if previous[4] != kind or (
                        previous[0] and previous[0] != fingerprint
                    ):
                        return Result("stale")
                    if previous[1] == "waiting":
                        priority = previous[5]
                    elif previous[1] == "approved":
                        if previous[3] != state.revision:
                            return Result("stale")
                        upgraded = True
                    elif not retried and not upgraded:
                        return Result(previous[1], previous[2])
                day = self.today(db)
                used = sum(self.totals(db, day))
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
                if (
                    priority
                    and db.execute(
                        """SELECT 1 FROM ai_jobs WHERE bot_id=%s AND owner_id=%s AND test=%s
                    AND state IN ('waiting','approved') AND priority<%s LIMIT 1""",
                        (*self.owner, priority),
                    ).fetchone()
                ):
                    return Result("paused")
                if (priority >= 2 and state.paused) or (
                    upper
                    and (priority >= 2 or retried)
                    and used * 10 >= state.monthly * 9
                ):
                    return Result("paused")
                if upper and used + upper > state.monthly:
                    return Result("budget")
                if monotonic() >= request.deadline:
                    return Result("late")
                db.execute(
                    """INSERT INTO ai_jobs(bot_id,owner_id,test,job,kind,fingerprint,state,started,priority)
                    VALUES (%s,%s,%s,%s,%s,%s,'running',%s,%s) ON CONFLICT(bot_id,owner_id,test,job)
                    DO UPDATE SET state='running',started=EXCLUDED.started,fingerprint=EXCLUDED.fingerprint""",
                    (*key, kind, fingerprint, self.clock(), priority),
                )
                self._record_level(db, day, used + upper, state.monthly)
                db.execute(
                    "INSERT INTO ai_attempts VALUES (%s,%s,%s,%s,%s,%s,%s,%s,NULL)",
                    (*key, attempt, day, model.name, upper),
                )
            with psycopg.connect(self.session.database) as db:
                current = self.lock(db)
                permitted = state == current and self._allowed(db, request.allowed)
            timeout = request.deadline - monotonic()
            if not permitted or timeout <= 0:
                reply = Reply("denied" if not permitted else "late", Decimal(0))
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
                elif not self.connected(current) or not self._allowed(
                    db, request.allowed
                ):
                    result = Result("denied")
                elif monotonic() >= request.deadline:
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
                        Jsonb(result.value) if result.value is not None else None,
                        quote,
                        current.revision,
                        *key,
                    ),
                )
            if result.status == "temporary" and not retried and not upgraded:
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
