"""One-off archive operations on the ordinary classification account."""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from functools import partial
from hashlib import sha256
from typing import Any
from uuid import UUID, uuid5

from second_brain import knowledge, knowledge_ai
from second_brain.ai import AI, Account, ArchiveRequest, Model
from second_brain.privacy import open_sources
from second_brain.search_documents import Document, Snapshot, scan
from second_brain.task_versions import Connection, TaskSession


def binding(db: Connection, session: TaskSession) -> str:
    info = session.vault.stat()
    row = db.execute(
        "SELECT oid FROM pg_database WHERE datname=current_database()"
    ).fetchone()
    assert row
    return f"{row[0]}:{info.st_dev}:{info.st_ino}:{session.vault}"


def set_active(db: Connection, session: TaskSession, enabled: bool) -> None:
    """Only the cutover coordinator may grant this after reconciling the ledger."""
    changed = db.execute(
        """UPDATE archive_analysis SET active=%s,epoch=epoch+1
        WHERE bot_id=%s AND owner_id=%s AND (NOT %s OR binding=%s)""",
        (enabled, *session[2:], enabled, binding(db, session) if enabled else ""),
    ).rowcount
    if enabled and not changed:
        raise ValueError("Unregistered archive")
    if not enabled:
        db.execute(
            """DELETE FROM knowledge_suggestions s USING ai_jobs j
            WHERE (s.bot_id,s.owner_id,s.ai_job)=(j.bot_id,j.owner_id,j.job)
            AND j.bot_id=%s AND j.owner_id=%s AND j.archive_stage IS NOT NULL AND s.status='pending'""",
            session[2:],
        )


def epoch(db: Connection, session: TaskSession) -> int | None:
    row = db.execute(
        """SELECT epoch FROM archive_analysis WHERE bot_id=%s AND owner_id=%s
        AND binding=%s AND active FOR SHARE""",
        (*session[2:], binding(db, session)),
    ).fetchone()
    return int(row[0]) if row else None


def active(db: Connection, session: TaskSession) -> bool:
    return epoch(db, session) is not None


@dataclass
class Plan:
    ai: AI
    state: Account
    period: date
    generation: int | None
    config: knowledge.Settings
    model: Model | None
    price: Decimal | None
    selected: dict[UUID, Document]
    sizes: dict[UUID, int] = field(default_factory=dict)

    def job(self, doc: Document) -> UUID:
        return uuid5(
            doc.id,
            f"archive:labels:v1:{knowledge.content(doc)}:{self.model.name if self.model else ''}:{self.config.revision}",
        )

    def describe(self, stage: str, docs: list[Document]) -> dict[str, Any]:
        model = self.model
        scope = (
            self.ai.owner,
            stage,
            self.generation,
            self.period,
            self.state.revision,
            model,
            self.config.revision,
            [(d.id, d.version) for d in docs],
        )
        return {
            "approval": sha256(repr(scope).encode()).hexdigest(),
            "provider": "Тест" if self.ai.owner[2] else "OpenAI",
            "model": model.name if model else None,
            "rates": {
                k: str(getattr(model, k))
                for k in ("fixed", "input_rate", "output_rate", "cached_rate")
            }
            if model
            else None,
            "input": "Заголовок, комментарий, отрывок и утверждённые базовые термины. До 2000 входных и 384 выходных токенов.",
            "documents": [str(d.id) for d in docs],
            "characters": sum(self.sizes[d.id] for d in docs),
            "paths": [str(d.path) for d in docs],
            "upper": str(self.price * len(docs)) if self.price is not None else None,
        }

    def allowed(self, db: Connection, doc: Document) -> bool:
        ai = self.ai
        session = ai.session
        if not (
            self.generation is not None
            and ai.lock(db) == self.state
            and self.config.enabled
            and self.state.classify
            and not self.state.paused
            and epoch(db, session) == self.generation
            and ai.today(db).replace(day=1) == self.period
            and knowledge.settings(db, session) == self.config
        ):
            return False
        docs = scan(db, session).documents
        current = docs.get(doc.id)
        if current and current.private:
            knowledge.close_archive(db, session, docs)
        if not db.execute(
            """SELECT 1 FROM archive_documents WHERE bot_id=%s AND owner_id=%s AND note_id=%s
               AND digest=%s AND NOT closed""",
            (*session[2:], doc.id, knowledge.content(doc)),
        ).fetchone():
            return False
        if current != doc or doc.private:
            return False
        return not knowledge.waiting_sources(db, session).intersection(
            (doc.id, *doc.sources)
        ) and open_sources(session.vault, {doc.id, *doc.sources}, db, session[2:])

    def execute(
        self, stage: str, quote: dict[str, Any], approval: str | None, limit: Decimal
    ) -> str:
        ai = self.ai
        model = self.model
        if not (
            model
            and self.price is not None
            and self.generation is not None
            and quote["documents"]
            and approval == quote["approval"]
            and limit.is_finite()
            and limit > 0
            and Decimal(quote["upper"]) <= limit
        ):
            raise ValueError("Missing or stale approval")
        for identifier in quote["documents"]:
            doc = self.selected[UUID(identifier)]
            data = knowledge_ai.payload(
                doc, self.config, model.name, model.knowledge_capacity(test=ai.owner[2])
            )
            if not data:
                return "denied"
            job = self.job(doc)
            result = ai.ask(
                job,
                "knowledge",
                data,
                knowledge_ai.INSTRUCTIONS,
                partial(self.allowed, doc=doc),
                background=True,
                max_output=knowledge_ai.OUTPUT,
                validate=partial(knowledge_ai.valid, data=data),
                archive=ArchiveRequest(
                    stage, doc.id, doc.version, self.config.revision
                ),
            )
            if result.status != "ready" or not result.value:
                return result.status
        return "ready"


def estimate(
    db: Connection,
    ai: AI,
    snapshot: Snapshot,
    config: knowledge.Settings,
    sample: list[UUID],
    count: int,
    volume: int | None,
) -> tuple[Plan, dict[str, Any]]:
    state = ai.lock(db)
    model = ai.model(state, "knowledge")
    price = model.price(model.max_input, knowledge_ai.OUTPUT) if model else None
    plan = Plan(
        ai,
        state,
        ai.today(db).replace(day=1),
        epoch(db, ai.session),
        config,
        model,
        price,
        {},
    )
    costs: dict[str, dict[str, Decimal | int]] = {
        stage: {"spent": Decimal(0), "reserved": Decimal(0), "count": 0}
        for stage in ("trial", "full")
    }
    known = set()
    unsettled = 0
    trial_costs: dict[UUID, Decimal] = {}
    rows = db.execute(
        """SELECT job,archive_stage,actual,upper_bound,state FROM ai_jobs JOIN ai_attempts USING(bot_id,owner_id,test,job)
        WHERE bot_id=%s AND owner_id=%s AND test=%s AND archive_stage IS NOT NULL""",
        ai.owner,
    )
    for job, stage, actual, upper, status in rows:
        known.add(job)
        unsettled += int(status == "review")
        costs[stage]["count"] += 1
        if actual is None:
            costs[stage]["reserved"] += upper
        else:
            costs[stage]["spent"] += actual
            if stage == "trial" and status == "ready":
                trial_costs[job] = actual
    # Idempotently recover paid answers if the caller stopped after settlement.
    ready: dict[UUID, dict[str, Any]] = (
        dict(
            db.execute(
                """SELECT job,result FROM ai_jobs j WHERE bot_id=%s AND owner_id=%s AND test=%s
        AND archive_stage IS NOT NULL AND state='ready' AND access_epoch=%s
        AND result->'candidates'<>'[]'::jsonb AND NOT EXISTS
        (SELECT FROM knowledge_suggestions s WHERE (s.bot_id,s.owner_id,s.ai_job)=(j.bot_id,j.owner_id,j.job))""",
                (*ai.owner, state.access_epoch),
            )
        )
        if plan.generation is not None and ai.connected(state)
        else {}
    )
    observed: list[tuple[Decimal, int]] = []
    eligible = set()
    exclusions: dict[str, str] = {}
    for identifier, digest, blocked in db.execute(
        """SELECT note_id,digest,closed FROM archive_documents WHERE bot_id=%s AND owner_id=%s ORDER BY note_id""",
        ai.session[2:],
    ):
        doc = snapshot.documents.get(identifier)
        if (
            not doc
            or knowledge.content(doc) != digest
            or doc.kind == "task"
            or not knowledge.eligible(doc)
        ):
            exclusions[str(identifier)] = "Версия изменилась или недоступна"
        elif blocked or doc.private or "chat_turn_ids" in doc.fields:
            exclusions[str(identifier)] = "Только локально"
        else:
            if not model or price is None:
                exclusions[str(identifier)] = "Нет модели или тарифа"
                continue
            data = knowledge_ai.payload(
                doc, config, model.name, model.knowledge_capacity(test=ai.owner[2])
            )
            if not data:
                exclusions[str(identifier)] = "Нет подходящего фрагмента"
                continue
            eligible.add(identifier)
            size = sum(len(part) for part in data["material"].values())
            plan.sizes[identifier] = size
            job = plan.job(doc)
            if job not in known:
                plan.selected[identifier] = doc
            elif job in trial_costs:
                observed.append((trial_costs[job], size))
            if (
                job in ready
                and knowledge_ai.valid(ready[job], data)
                and ai._allowed(db, partial(plan.allowed, doc=doc))
            ):
                for item in ready[job]["candidates"]:
                    knowledge.suggest(
                        db,
                        ai.session,
                        doc,
                        item["field"],
                        item["value"],
                        f"AI · «{item['quote']}»",
                        ai_job=job,
                    )
    trial = [plan.selected[i] for i in sample if i in plan.selected][:count]
    full = list(plan.selected.values())[:volume]
    forecast = None
    if observed and price is not None and model and model.fixed is not None:
        fixed = model.fixed
        remaining = sum(plan.sizes[doc.id] for doc in full)
        projections = [
            fixed * len(full) + (cost - fixed) * remaining / size
            for cost, size in observed
        ]
        forecast = [
            str(min(price * len(full), p)) for p in (min(projections), max(projections))
        ]
    return plan, {
        "active": plan.generation is not None,
        "unsettled": unsettled,
        "eligible": len(eligible.intersection(sample)),
        "exclusions": exclusions,
        "trial": plan.describe("trial", trial),
        "full": plan.describe("full", full),
        "forecast": forecast,
        "costs": {
            k: {key: str(v) if isinstance(v, Decimal) else v for key, v in row.items()}
            for k, row in costs.items()
        },
    }
