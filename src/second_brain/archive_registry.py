"""Portable import manifest and binding to one isolated database."""

import json
import os
from hashlib import sha256
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from second_brain import archive_copy, delivery
from second_brain.archive_paths import Layout, directory, read_file, write_json
from second_brain.archive_telegram import encode
from second_brain.graph_write import scope
from second_brain.task_versions import Connection, TaskSession

MANIFEST = "search-manifest.json"


def export(report: Path, folder: int) -> None:
    data = json.loads(read_file(report, Path("report.json")))
    roots = data["plan"]["roots"]
    layout = Layout(
        Path(roots["vault"]) if "vault" in roots else None,
        Path(roots["telegram"]) if "telegram" in roots else None,
        report,
        Path(roots["target"]),
        Path(roots["backup"]),
    )
    if (
        roots != layout.roots()
        or sha256(json.dumps(data["plan"], sort_keys=True).encode()).hexdigest()
        != data["fingerprint"]
    ):
        raise ValueError("Invalid report")
    layout.validate()
    journal = archive_copy.read_journal(layout)
    ops = archive_copy.records(layout, data, journal)
    if journal.get("identity") != archive_copy.identity(layout) or any(
        op["state"] != "done" for op in ops.values()
    ):
        raise ValueError("Incomplete publication")
    archive_copy.verify_files(layout.target, data, ops, complete=True)
    files = [
        {
            **{
                field: op[field]
                for field in ("target", "id", "result", "private", "source", "kind")
            },
            "key": sha256(key.encode()).hexdigest(),
            "index": op.get("index", False),
            "parents": [ops["telegram/" + p]["id"] for p in op.get("parents", [])],
        }
        for key, op in ops.items()
    ]
    manifest = {"fingerprint": journal["approved"], "files": files}
    digest = sha256(encode(manifest)).hexdigest()
    if journal.get("transfer", digest) != digest:
        raise ValueError("Changed transfer")
    journal["transfer"] = digest
    write_json(folder, "journal.json", journal)
    write_json(folder, MANIFEST, manifest)


def session_for(target: Path) -> TaskSession:
    return TaskSession(
        os.environ["ARCHIVE_DATABASE_URL"],
        target,
        int(os.environ["TELEGRAM_BOT_ID"]),
        int(os.environ["TELEGRAM_OWNER_ID"]),
    )


def identity(target: Path) -> str:
    with directory(target) as folder:
        info = os.fstat(folder)
        return f"{info.st_dev}:{info.st_ino}"


def registration(db: Connection, session: TaskSession) -> str:
    """Fingerprint immutable enrollment separately from activation and access changes."""
    row = db.execute(
        """SELECT sample,
          (SELECT jsonb_agg(jsonb_build_array(note_id,digest) ORDER BY note_id)
             FROM archive_documents WHERE bot_id=a.bot_id AND owner_id=a.owner_id),
          (SELECT jsonb_agg(jsonb_build_array(path,task_id,version) ORDER BY path)
             FROM archive_tasks WHERE bot_id=a.bot_id AND owner_id=a.owner_id)
        FROM archive_analysis a WHERE bot_id=%s AND owner_id=%s""",
        session[2:],
    ).fetchone()
    if not row:
        raise ValueError("Missing registration")
    return sha256(json.dumps(row, default=str).encode()).hexdigest()


def bound(db: Connection, session: TaskSession) -> dict[str, Any]:
    row = db.execute(
        "SELECT manifest,registration FROM archive_binding WHERE bot_id=%s AND owner_id=%s AND vault=%s AND folder=%s",
        (*scope(session), identity(session.vault)),
    ).fetchone()
    if not row:
        raise ValueError("Wrong Vault")
    if row[1] is not None and row[1] != registration(db, session):
        raise ValueError("Incomplete registration")
    manifest: dict[str, Any] = row[0]
    return manifest


def guard(vault: Path) -> Path:
    # Fence a previously unpaired database from claiming an indexed copy
    # before it has ever run a polling session. No content goes into the fence.
    return vault.parent / (
        ".second-brain-archive-" + sha256(vault.name.encode()).hexdigest()
    )


def bind(session: TaskSession, manifest: dict[str, Any]) -> None:
    folder = identity(session.vault)
    # Never bootstrap on top of a running bot, even when both use the same owner.
    with psycopg.connect(session.database) as db:
        if db.execute("SELECT to_regclass('archive_binding')").fetchone() == (None,):
            if db.execute(
                "SELECT 1 FROM pg_tables WHERE schemaname=current_schema()"
            ).fetchone():
                raise ValueError("Database is not empty")
            files = {f["key"]: f | {"state": "done"} for f in manifest["files"]}
            archive_copy.verify_files(
                session.vault, {"links": []}, files, complete=True
            )
            if identity(session.vault) != folder:
                raise ValueError("Replaced destination")
            guard(session.vault).mkdir(mode=0o700, exist_ok=True)
            with directory(guard(session.vault), output=True):
                pass
            db.execute("""CREATE TABLE archive_binding(
                singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
                bot_id bigint, owner_id bigint, vault text, folder text NOT NULL, manifest jsonb NOT NULL, registration text)""")
            db.execute(
                "INSERT INTO archive_binding(bot_id,owner_id,vault,folder,manifest) VALUES (%s,%s,%s,%s,%s)",
                (*scope(session), folder, Jsonb(manifest)),
            )
        elif bound(db, session) != manifest:
            raise ValueError("Wrong transfer")
        elif db.execute("SELECT to_regclass('search_passages')").fetchone() != (None,):
            return
    delivery.initialize(session.database)


def current_files(
    db: Connection, session: TaskSession, manifest: dict[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    # Keep immutable original identities. Project the journal through the same
    # committed operations that hide or restore the secondary documents.
    merged: dict[str, str] = {}
    versions: dict[str, str] = {}
    for state, change in db.execute(
        """SELECT state,archive_versions FROM graph_merges
           WHERE bot_id=%s AND owner_id=%s AND vault=%s AND state!='undone'
           ORDER BY created,operation""",
        scope(session),
    ):
        if state != "installed" or not change:
            raise ValueError("Unfinished merge")
        primary, other = change["primary"], change["other"]
        for key in list(merged):
            if merged[key] == other:
                merged[key] = primary
        merged[other] = primary
        versions.update(change["installed"])
    files = [
        f | {"result": versions.get(f["id"], f["result"])}
        for f in manifest["files"]
        if f["id"] not in merged
    ]
    return files, merged


def replay(
    layout: Layout,
    report: dict[str, Any],
    journal: dict[str, Any],
    ops: dict[str, dict[str, Any]],
) -> None:
    try:
        session = session_for(layout.target)
        with psycopg.connect(session.database) as db:
            row = db.execute(
                "SELECT vault,manifest FROM archive_binding WHERE bot_id=%s AND owner_id=%s",
                session[2:],
            ).fetchone()
            if not row:
                raise ValueError("Unknown archive")
            session = session._replace(vault=Path(row[0]))
            manifest = row[1]
            if sha256(encode(manifest)).hexdigest() != journal["transfer"]:
                raise ValueError("Different plan")
            originals = {f["key"]: f for f in manifest["files"]}
            for key, op in ops.items():
                source = originals[sha256(key.encode()).hexdigest()]
                if (
                    op["state"] != "done"
                    or op["id"] != source["id"]
                    or op["result"] != source["result"]
                ):
                    raise ValueError("Changed journal")
            files, merged = current_files(db, session, manifest)
    except psycopg.Error:
        raise ValueError("Archive history unavailable") from None
    expected = {f["key"]: f | {"state": "done"} for f in files}
    archive_copy.verify_files(layout.target, report, expected, complete=True)
    report["working"]["merged"] = merged
    if "saved" in report:
        report["saved"].update(
            merged=sum(
                op["kind"] == "message" and op["id"] in merged for op in ops.values()
            ),
            unchanged=sum(
                f["kind"] == "message" and originals[f["key"]]["result"] == f["result"]
                for f in files
            ),
            changed=sum(
                f["kind"] == "message" and originals[f["key"]]["result"] != f["result"]
                for f in files
            ),
            missing=0,
        )
