"""Owner's local archive review and optional, explicitly authorized analysis."""

import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg

from second_brain import (
    archive_copy,
    archive_registry,
    archive_tasks,
    graph_block,
    graph_write,
    knowledge,
)
from second_brain.ai import AI, STATES
from second_brain.ai_provider import configured_provider
from second_brain.archive import Parser
from second_brain.archive_costs import (
    Plan,
    active,
    binding,
    estimate,
    set_active,
)
from second_brain.archive_paths import directory, write_json
from second_brain.search_documents import Document, scan
from second_brain.task_versions import TaskSession
from second_brain.tasks import frontmatter
from second_brain.vault import private_directory, read_document, walk_active

__all__ = ["active", "main", "register", "set_active"]


def attributes(doc: Document) -> dict[str, Any]:
    return {
        "source": "Избранное"
        if doc.fields.get("source") == "telegram_saved"
        else "Obsidian",
        "folder": str(doc.path.parent),
        "kind": doc.kind,
        "private": doc.private,
        "language": "кириллица"
        if re.search("[а-яё]", knowledge.text(doc), re.IGNORECASE)
        else "другая письменность",
    }


def select_sample(docs: dict[UUID, Document]) -> list[UUID]:
    features = {
        d.id: set(attributes(d).items())
        for d in docs.values()
        if knowledge.eligible(d) and d.kind != "task" and knowledge.text(d)
    }
    sample: list[UUID] = []
    seen: set[tuple[str, Any]] = set()
    while features and len(sample) < 50:
        identifier = max(features, key=lambda i: (len(features[i] - seen), i))
        sample.append(identifier)
        seen.update(features.pop(identifier))
    return sample


def include_unindexed(vault: Path, docs: dict[UUID, Document]) -> None:
    """A later move out of an excluded directory does not create new content."""
    visible = {doc.path for doc in docs.values()}
    for root, _, names in walk_active(vault):
        for name in names:
            path = (root / name).relative_to(vault)
            if path in visible or path.suffix.casefold() != ".md":
                continue
            fields, body = frontmatter(read_document(vault, path))
            if "id" not in fields:
                continue
            identifier = UUID(str(fields["id"]))
            if identifier in docs:
                raise ValueError("Duplicate archive UUID")
            if fields.get("type", "note") in ("note", "project"):
                body, _ = graph_block.split(body)
            docs[identifier] = Document(
                identifier, "", path, fields, body, private=True
            )


def register(session: TaskSession) -> int:
    """Run on a prepared working copy before the first worker starts."""
    with psycopg.connect(session.database) as db:
        knowledge.lock(db, session)
        key = (*session[2:], binding(db, session))
        registered = db.execute("SELECT to_regclass('archive_binding')").fetchone() != (
            None,
        )
        if registered:
            manifest = archive_registry.bound(db, session)
        if db.execute(
            "SELECT 1 FROM archive_analysis WHERE bot_id=%s AND owner_id=%s AND binding=%s",
            key,
        ).fetchone():
            return len(knowledge.imported(db, session))
        if registered:
            files, _ = archive_registry.current_files(db, session, manifest)
            archive_copy.verify_files(
                session.vault,
                {"links": []},
                {f["key"]: f | {"state": "done"} for f in files},
                complete=True,
            )
        docs = scan(db, session).documents
        db.execute(
            """INSERT INTO archive_analysis (bot_id,owner_id,binding,sample) VALUES(%s,%s,%s,%s)
            """,
            (*key, select_sample(docs)),
        )
        if binding(db, session) != key[-1]:
            raise ValueError("Wrong archive")
        archive_tasks.register(db, session)
        include_unindexed(session.vault, docs)
        with db.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO archive_documents VALUES (%s,%s,%s,%s,%s)",
                [
                    (*session[2:], d.id, knowledge.content(d), d.private)
                    for d in docs.values()
                ],
            )
        if registered:
            if set(docs) != {UUID(f["id"]) for f in files if f["id"]}:
                raise ValueError("Incomplete archive")
            db.execute(
                "UPDATE archive_binding SET registration=%s",
                (archive_registry.registration(db, session),),
            )
        return len(docs)


def local(ai: AI, count: int, volume: int | None) -> tuple[Plan, dict[str, Any]]:
    session = ai.session
    with psycopg.connect(session.database) as db:
        knowledge.lock(db, session)
        snapshot = scan(db, session)
        config = knowledge.settings(db, session)
        archive = knowledge.imported(db, session)
        row = db.execute(
            "SELECT sample FROM archive_analysis WHERE bot_id=%s AND owner_id=%s AND binding=%s",
            (*session[2:], binding(db, session)),
        ).fetchone()
        if not row:
            raise ValueError("Wrong archive")
        knowledge.close_archive(db, session, snapshot.documents)
        sample = []
        for identifier in row[0]:
            doc = snapshot.documents.get(identifier)
            if not doc or archive.get(doc.id) != knowledge.content(doc):
                continue
            try:
                state = knowledge.observe(db, session, doc, baseline=True)
                sample.append(
                    {
                        "id": str(doc.id),
                        "path": str(doc.path),
                        "version": doc.version,
                        **attributes(doc),
                        "existing": state.observed,
                    }
                )
                knowledge.classify(
                    db, session, doc, state, config.vocabulary, propose_only=True
                )
            except knowledge.INVALID:
                continue
        plan, paid = estimate(db, ai, snapshot, config, row[0], count, volume)
        suggestions = [
            {"id": str(identifier), "field": field, "value": value, "status": status}
            for identifier, field, value, status in db.execute(
                """SELECT note_id,field,value,status FROM knowledge_suggestions JOIN archive_documents USING(bot_id,owner_id,note_id)
                WHERE bot_id=%s AND owner_id=%s AND content=digest AND note_id=ANY(%s) ORDER BY note_id,field,value""",
                (*session[2:], row[0]),
            )
        ]
        quality = {
            field: dict.fromkeys(("pending", "accepted", "corrected", "rejected"), 0)
            for field in ("categories", "tags")
        }
        for item in suggestions:
            if item["field"] in quality:
                quality[item["field"]][item["status"]] += 1
        private = sum(bool(d["private"]) for d in sample)
        return plan, {
            **paid,
            "sample": sample,
            "private": private,
            "limited": len(sample) < 30,
            "reason": "Нет доступных записей"
            if not sample
            else "Менее 30 примеров"
            if len(sample) < 30
            else "",
            "quality": quality,
            "suggestions": suggestions,
            "relations": [
                [str(c.source.id), c.kind, str(c.target.id)]
                for c in graph_write.pending(db, session, snapshot)
                if c.source.id in archive
            ],
        }


def main(argv: list[str] | None = None, *, ai: AI | None = None) -> int:
    parser = Parser(description="Проверка разметки архива", allow_abbrev=False)
    parser.add_argument(
        "action", choices=["register", "local", "trial", "full", "pause", "activate"]
    )
    parser.add_argument("--count", type=int, default=50)
    parser.add_argument("--task", type=UUID)
    parser.add_argument("--volume", type=int)
    parser.add_argument("--approve")
    parser.add_argument("--limit", default="0")
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    try:
        args = parser.parse_args(argv)
        if args.target.is_relative_to(args.report) or args.report.is_relative_to(
            args.target
        ):
            raise ValueError("Overlapping directories")
        if ai is None:
            session = archive_registry.session_for(args.target)
            with psycopg.connect(session.database) as db:
                archive_registry.bound(db, session)
            ai = AI(session, configured_provider(), lambda: datetime.now(UTC))
        with (
            directory(args.target),
            private_directory(args.report) as folder,
            directory(args.report, output=True),
        ):
            report: dict[str, Any]
            if args.action == "activate":
                future = archive_tasks.activate(ai.session, args.task, ai.clock())
                report = {"next": future}
                print(f"Ближайшее напоминание {future}")
            elif args.action == "register":
                report = {"registered": register(ai.session)}
            else:
                if not 1 <= args.count <= 50 or (
                    args.volume is not None and args.volume < 1
                ):
                    raise ValueError("Invalid size")
                if args.action == "pause":
                    with psycopg.connect(ai.session.database) as db:
                        db.execute(
                            "UPDATE archive_analysis SET epoch=epoch+1 WHERE bot_id=%s AND owner_id=%s AND binding=%s",
                            (*ai.session[2:], binding(db, ai.session)),
                        )
                plan, report = local(ai, args.count, args.volume)
                if args.action == "pause":
                    report["status"] = (
                        "Пауза. Для продолжения подтвердите новый расчёт."
                    )
                if args.action in ("trial", "full"):
                    outcome = plan.execute(
                        args.action,
                        report[args.action],
                        args.approve,
                        Decimal(args.limit),
                    )
                    _, report = local(ai, args.count, args.volume)
                    report["status"] = STATES[outcome]
            write_json(folder, "analysis.json", report)
            print("Отчёт о разметке сохранён в analysis.json.")
        return 0
    except (*knowledge.INVALID, InvalidOperation, psycopg.Error):
        print("Анализ остановлен. Сверьте папки, базу, доступ и разрешения.")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
