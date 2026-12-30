"""Index a verified archive without starting a Telegram receiver."""

import fcntl
import json
import os
import re
import resource
import sys
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from second_brain import (
    chat_policy,
    chat_sources,
    embeddings,
    graph,
    search_index,
    search_vectors,
)
from second_brain.ai import AI
from second_brain.archive import Parser
from second_brain.archive_paths import directory, pause_file, read_file, write_json
from second_brain.archive_quality import local_search, measure
from second_brain.archive_registry import (
    MANIFEST,
    bind,
    bound,
    current_files,
    export,
    session_for,
)
from second_brain.graph_write import scope
from second_brain.search_documents import Document, indexed_words, scan
from second_brain.task_versions import TaskSession
from second_brain.vault import private_directory


def verify_binding(session: TaskSession, fingerprint: str) -> None:
    with psycopg.connect(session.database) as db:
        if bound(db, session)["fingerprint"] != fingerprint:
            raise ValueError("Wrong plan")


def reason(doc: Document) -> str:
    text = re.sub(r"!\[\[.*?\]\]|!?\[(?:Фото|Файл)?\]\([^)]+\)", "", doc.body)
    if doc.fields.get("source") == "telegram_saved":
        text = re.sub(r"(?m)^(?:Фото|Файл)\. Вложение недоступно — .*?$", "", text)
    if not text.strip() and not doc.url:
        return "media" if doc.body.strip() else "empty"
    return ""


def coverage(session: TaskSession) -> dict[str, Any]:
    try:
        model = embeddings.configured(session)
    except embeddings.Unavailable:
        model = None
    with psycopg.connect(session.database, autocommit=True) as db:
        manifest = bound(db, session)
        files, merged = current_files(db, session, manifest)
        snapshot = scan(db, session)
        words = indexed_words(db, session)
        vectors = search_vectors.indexed(db, session, model.key) if model else {}
        names = graph.addresses(snapshot)
        nodes = {
            key: graph.Indexed(*row)
            for key, *row in db.execute(
                """SELECT node,version,private,bindings,edges,lookups FROM graph_nodes
                 WHERE bot_id=%s AND owner_id=%s AND vault=%s""",
                scope(session),
            )
        }
        relations = graph.relations(db, session, snapshot, False)
        chat = scan(db, session, chat=True)
        ai = AI(session, None, datetime.now)
        ready = chat_policy.ready(db, ai)
        allowed = (
            chat_sources.shareable(chat, chat_policy.documents(db, ai, chat.documents))
            if ready
            else set()
        )
        size = db.execute("""SELECT sum(pg_total_relation_size(t::regclass))
            FROM unnest(ARRAY['search_passages','search_vectors','graph_nodes']) t""").fetchone()
    entries: list[dict[str, Any]] = []
    for f in files:
        if not f["id"]:
            continue
        key = UUID(f["id"])
        doc = snapshot.documents.get(key)
        item: dict[str, Any] = {
            "id": str(key),
            "path": f["target"],
            "source": f["source"],
        }
        entries.append(item)
        if not f["index"]:
            item["reason"] = "excluded"
        elif not doc:
            item["reason"] = (
                "unavailable"
                if Path(f["target"]) in snapshot.unavailable
                else "missing"
            )
        else:
            issue = reason(doc)
            item.update(
                path=str(doc.path),
                private=doc.private,
                reason=issue,
                words=not issue and words.get(key) == doc.version,
                vectors=not issue and vectors.get(key) == doc.version,
                graph=not issue and key in nodes and nodes[key].current(doc, names),
                chat=key in allowed,
            )
    return {
        "fingerprint": manifest["fingerprint"],
        "corpus": sha256(
            json.dumps(
                sorted(
                    (str(k), d.version, d.private)
                    for k, d in snapshot.documents.items()
                )
            ).encode()
        ).hexdigest(),
        "model": model.key if model else None,
        "entries": entries,
        "merged": merged,
        "total": len(entries),
        "pending": sum(
            words.get(key) != doc.version
            or (model is not None and vectors.get(key) != doc.version)
            or (
                graph.enabled()
                and doc.kind != "summary"
                and (key not in nodes or not nodes[key].current(doc, names))
            )
            for key, doc in snapshot.documents.items()
        ),
        "incomplete": snapshot.incomplete,
        "missing": sum(e["reason"] in ("missing", "unavailable") for e in entries),
        "relations": sum(len(items) for items in relations.values()) // 2,
        "chat_ready": ready,
        "index_bytes": int(size[0]) if size else None,
        **{
            field: sum(bool(e.get(field)) for e in entries)
            for field in ("words", "vectors", "graph", "private", "chat")
        },
    }


def run(argv: list[str] | None) -> int:
    parser = Parser(description="Проверка локального поиска", allow_abbrev=False)
    parser.add_argument(
        "action", choices=("manifest", "index", "quality", "search", "stop", "resume")
    )
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--target", type=Path)
    parser.add_argument("--sample-sha256")
    parser.add_argument("--approve-reduced")
    args = parser.parse_args(argv)
    report: Path = args.report
    target: Path | None = args.target
    if target and (report.is_relative_to(target) or target.is_relative_to(report)):
        raise ValueError("Overlapping directories")
    with directory(report, output=True), private_directory(report) as folder:
        if args.action == "stop":
            plan = json.loads(read_file(report, Path(MANIFEST)))
            pause_file(
                report, folder, "search-stop.json", plan["fingerprint"], stop=True
            )
            print("Запрошена остановка после текущей группы.")
            return 0
        fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "manifest" or MANIFEST not in os.listdir(folder):
            export(report, folder)
        if args.action == "manifest":
            print("Список соответствий подготовлен.")
            return 0
        if not target or str(target) == os.getenv("TEST_VAULT_PATH"):
            raise ValueError("Invalid destination")
        with directory(target, output=True, synchronized=True):
            session = session_for(target)
            bind(session, json.loads(read_file(report, Path(MANIFEST))))
            if args.action == "search":
                result = local_search(
                    session, json.loads(read_file(report, Path("query.json")))
                )
                write_json(folder, "results.json", result)
                print(
                    f"Результатов {len(result['hits'])} · предупреждений {len(result['warnings'])}"
                )
                return 2 if result["violation"] else 0
            if args.action == "quality":
                with psycopg.connect(session.database) as db:
                    db.execute("UPDATE archive_binding SET quality=NULL")
                stats = coverage(session)
                summary = measure(
                    session,
                    read_file(report, Path("queries.json")),
                    args.sample_sha256,
                    stats,
                    args.approve_reduced,
                )
                write_json(folder, "quality.json", summary)
                if summary["personal_passed"] or summary["reduced_passed"]:
                    with psycopg.connect(session.database) as db:
                        db.execute(
                            "UPDATE archive_binding SET quality=%s", (Jsonb(summary),)
                        )
                print(
                    f"Попадания {summary['hits']} из {summary['positive']} · пустые выдачи {summary['empty']} из {summary['negative']}"
                )
                if not (summary["personal_passed"] or summary["reduced_passed"]):
                    print(
                        "Качество личного поиска не подтверждено. Оставьте действующий стенд и проверьте отчёт."
                    )
                return 0
            start = monotonic()
            previous = None
            if args.action == "resume" and "search-stop.json" in os.listdir(folder):
                plan = json.loads(read_file(report, Path(MANIFEST)))
                pause_file(
                    report, folder, "search-stop.json", plan["fingerprint"], stop=False
                )
            while "search-stop.json" not in os.listdir(folder):
                search_index.refresh(session, batch_size=32)
                stats = coverage(session)
                stats.update(
                    seconds=monotonic() - start,
                    memory_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                )
                write_json(folder, "search.json", stats)
                progress = (
                    stats["pending"],
                    stats["words"],
                    stats["vectors"],
                    stats["graph"],
                )
                print(
                    f"Всего {stats['total']} · слова {stats['words']} · векторы {stats['vectors']} · граф {stats['graph']}"
                )
                if progress == previous or not stats["pending"]:
                    return 0
                previous = progress
            print("Обработка остановлена.")
            return 2


def main(argv: list[str] | None = None) -> int:
    try:
        return run(argv)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        psycopg.Error,
        OverflowError,
        RecursionError,
    ):
        print(
            "Проверьте план, передачу файлов, права доступа и отдельную базу поиска.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
