"""Rehearse file transfer and confirm one receiver on two independent stores."""

import fcntl
import json
import os
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb

from second_brain import (
    archive_analysis,
    archive_copy,
    archive_ledger,
    archive_registry,
    archive_search,
    embeddings,
    receiver,
    task_files,
)
from second_brain.archive import Parser
from second_brain.archive_backup import snapshot
from second_brain.archive_facts import Facts
from second_brain.archive_inspect import inspect, inventory
from second_brain.archive_paths import Layout, directory, read_file, write_json
from second_brain.task_versions import Connection, TaskSession
from second_brain.task_write import replace_document
from second_brain.undo import remove_note
from second_brain.vault import private_directory


def digest(value: object) -> str:
    return sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def probe(key: UUID) -> tuple[Path, bytes]:
    return Path(f"Проверка-{key.hex}.md"), f"Проверка обмена {key}\n".encode()


def desktop(
    db: Connection, session: TaskSession, report: Path, approval: str | None
) -> None:
    data = json.loads(read_file(report, Path("report.json")))
    plan = data["plan"]
    layout = Layout.from_report(report, data, expected_target=session.vault)
    row = db.execute(
        """SELECT h.probe,h.sources,h.approval,b.manifest,h.baseline FROM archive_handoff h
           CROSS JOIN archive_binding b WHERE b.bot_id=%s AND b.owner_id=%s FOR UPDATE OF h""",
        session[2:],
    ).fetchone()
    if (
        not row
        or (row[4] and not approval)
        or data["fingerprint"] != row[3]["fingerprint"]
    ):
        raise ValueError("Wrong transfer")
    journal = archive_copy.read_journal(layout)
    if journal.get("identity") != archive_copy.identity(layout, synchronized=True):
        raise ValueError("Replaced destination")
    current = inspect(
        layout,
        tuple(e["path"] for e in plan["entries"] if e["action"] == "new_id"),
        step="verify",
        account=plan["telegram"].get("id"),
    )
    if current["plan"] != plan or current["fingerprint"] != data["fingerprint"]:
        raise ValueError("Source changed")
    snapshot(layout, current, create=False)
    ops = archive_copy.records(layout, current, journal)
    if not row[1]:
        path, raw = probe(row[0])
        if approval or read_file(session.vault, path) != raw:
            raise ValueError("Reverse transfer incomplete")
        remove_note(session.vault, path, raw, f".{uuid4().hex}.tmp")
    archive_registry.replay(layout, current, journal, ops)
    if approval:
        if not row[1] or approval != row[2]:
            raise ValueError("Unconfirmed review")
        db.execute("UPDATE archive_handoff SET confirmed=now()")
    else:
        db.execute(
            "UPDATE archive_handoff SET sources=%s,approval=NULL,confirmed=NULL",
            (
                Jsonb(
                    {
                        "totals": data["totals"],
                        "warnings": data["attachments"]["warnings"],
                    }
                ),
            ),
        )


def stand(
    db: Connection, session: TaskSession, *, prefix: str = "", publishing: bool = False
) -> dict[str, Any]:
    row = db.execute(
        """SELECT vault,folder,journal,merges,next_update,attempted,last_message,
                      to_jsonb(polling)->>'received_at',to_jsonb(polling)->>'handoff_pair' FROM polling
                      WHERE bot_id=%s AND owner_id=%s""",
        session[2:],
    ).fetchone()
    if not row or row[:4] != receiver.storage(session, prefix=prefix) or not row[4]:
        raise ValueError("Missing or stale polling boundary")
    if not publishing:
        archive_ledger.check_journal(db, session, prefix=prefix)
    files = inventory(session.vault, [], Facts())
    tasks = task_files.documents(session.vault)
    pending = db.execute("""SELECT
       (SELECT count(*) FROM polling WHERE receiving)
       +(SELECT count(*) FROM telegram_captures WHERE NOT answered OR pending_text IS NOT NULL)
       +(SELECT count(*) FROM task_actions WHERE clicked IS NOT NULL AND NOT finished)
       +(SELECT count(*) FROM task_signals WHERE state NOT IN ('sent','missed_sent','reported_sent'))
       +(SELECT count(*) FROM daily_digests WHERE state IN ('unknown','deferred','rejected','unverified'))
       +(SELECT count(*) FROM task_recovery WHERE unverified_through IS NOT NULL)
       +(SELECT count(*) FROM capture_reports WHERE delivery IN ('ready','unknown'))
       +(SELECT count(*) FROM article_jobs WHERE NOT notified)
       +(SELECT count(*) FROM note_reminders WHERE state='publishing')
       +(SELECT count(*) FROM chat_turns WHERE status='pending')
       +(SELECT count(*) FROM graph_merges WHERE state NOT IN ('installed','undone')),
       (SELECT count(*) FROM ai_jobs WHERE state IN ('local','running','waiting','approval','approved','temporary','key') OR answer_hold>0),
       (SELECT coalesce(sum(actual),0) FROM ai_attempts),
       (SELECT coalesce(sum(upper_bound),0) FROM ai_attempts WHERE actual IS NULL),
       (SELECT max(day)::text FROM daily_digests WHERE state='sent')
    """).fetchone()
    assert pending
    return {
        "offset": row[4],
        # Preserve pre-upgrade handoff snapshots until the next real update.
        **({"received_at": row[7]} if row[7] is not None else {}),
        "last_message": row[6],
        "attempted": row[5],
        "pair": row[8] or digest(row[:4]),
        "ledger": archive_ledger.stamp(db, session),
        "files": digest(sorted((e.path, e.version, e.reason) for e in files)),
        "notes": sum(e.kind == "note" for e in files) - len(tasks),
        "tasks": sum(not d.task or d.task.status == "active" for d in tasks),
        "pending": pending[0],
        "operations": pending[1],
        "spent": str(pending[2]),
        "reserved": str(pending[3]),
        "last_digest": pending[4],
    }


def publish_journal(
    db: Connection, session: TaskSession, baseline: dict[str, Any]
) -> None:
    if (
        db.execute("SELECT enabled FROM polling").fetchall() != [(False,)]
        or archive_analysis.active(db, session)
        or stand(db, session, publishing=True) != baseline["archive"]
    ):
        raise ValueError("Destination changed during journal publication")
    archive_ledger.publish(db, session, baseline["prior"])
    if not db.execute(
        "UPDATE archive_handoff SET phase='prepared' WHERE phase='publishing'"
    ).rowcount:
        raise ValueError("Unexpected handoff phase")


def verified_quality(
    db: Connection, session: TaskSession, report: Path, index: dict[str, Any]
) -> dict[str, Any] | None:
    from second_brain.local_model import LocalModel

    row = db.execute("SELECT quality FROM archive_binding FOR SHARE").fetchone()
    if not row or not row[0]:
        return None
    quality: dict[str, Any] = row[0]
    try:
        if (
            any(
                quality[key] != index[key] for key in ("fingerprint", "model", "corpus")
            )
            or json.loads(read_file(report, Path("quality.json"))) != quality
            or sha256(read_file(report, Path("queries.json"))).hexdigest()
            != quality["sample"]
        ):
            return None
        model = embeddings.configured(session)
        if (
            type(model) is not LocalModel
            or model.name != "minilm"
            or model.key != quality["model"]
        ):
            return None
        embeddings.vectors(model, ["Проверка"], query=True)
    except (OSError, ValueError, embeddings.Unavailable):
        return None
    return quality


def run(
    action: str, report: Path, target: Path, folder: int, approval: str | None
) -> int:
    session = archive_registry.session_for(target)
    if action in ("proof", "confirm"):
        if (action == "confirm") != bool(approval):
            raise ValueError("Missing approval")
        with psycopg.connect(session.database) as db:
            desktop(db, session, report, approval)
        print("Исходники, резерв и рабочая копия сверены.")
        return 0
    manifest = json.loads(read_file(report, Path(archive_registry.MANIFEST)))
    archive_search.verify_binding(session, manifest["fingerprint"])
    archive_analysis.register(session)
    with psycopg.connect(session.database) as db:
        if archive_registry.bound(db, session) != manifest:
            raise ValueError("Changed manifest")
        if action == "probe":
            if archive_analysis.active(db, session):
                raise ValueError("Already active")
            db.execute("""CREATE TABLE IF NOT EXISTS archive_handoff(
                singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
                probe uuid NOT NULL,sources jsonb,approval text,confirmed timestamptz,baseline jsonb,phase text NOT NULL DEFAULT 'review',cycle bigint NOT NULL DEFAULT 0)""")
            db.execute(
                "INSERT INTO archive_handoff(probe) VALUES(%s) ON CONFLICT DO NOTHING",
                (uuid4(),),
            )
            db.commit()
            current = db.execute(
                "SELECT probe FROM archive_handoff WHERE sources IS NULL FOR UPDATE"
            ).fetchone()
            if not current:
                raise ValueError("Already verified")
            path, raw = probe(current[0])
            try:
                if read_file(target, path) != raw:
                    raise ValueError("Edited probe")
            except FileNotFoundError:
                replace_document(target, path, None, raw)
            print("Дождитесь контрольной заметки на компьютере и выполните proof.")
            return 0
        row = db.execute("""SELECT sources,approval,confirmed>now()-interval '10 minutes',baseline,phase,cycle
                          FROM archive_handoff FOR UPDATE""").fetchone()
        if not row or not row[0]:
            raise ValueError("No desktop verification")
        old = TaskSession(
            os.environ["TEST_DATABASE_URL"],
            Path(os.environ["TEST_VAULT_PATH"]),
            *session[2:],
        )
        if old.vault.is_relative_to(target) or target.is_relative_to(old.vault):
            raise ValueError("Overlapping stores")
        with psycopg.connect(old.database) as previous:
            if action != "check" or row[4] in {"publishing", "prepared"}:
                receiver.lock(previous, old.bot_id)
                receiver.lock(db, session.bot_id)
            enabled = previous.execute("SELECT enabled FROM polling").fetchall()
            phase = row[4]
            if enabled not in ([(True,)], [(False,)]) or (
                phase not in {"prepared", "returning"}
                and enabled[0][0] != (phase in {"review", "returned", "publishing"})
            ):
                raise ValueError("Unexpected receiver state")
            if action != "check":
                db.execute("SELECT 1 FROM archive_analysis FOR UPDATE")
            before = stand(previous, old, prefix="TEST_")
            if phase == "publishing":
                if action != "check" and (
                    action != "switch"
                    or approval != row[1]
                    or not row[2]
                    or before != row[3]["stand"]
                ):
                    raise ValueError("Recheck interrupted handoff")
                publish_journal(db, session, row[3])
                phase = "prepared"
            if phase in {"prepared", "returned", "returning"}:
                if (
                    row[3]["archive"] != stand(db, session)
                    or db.execute("SELECT enabled FROM polling").fetchall()
                    != [(False,)]
                    or archive_analysis.active(db, session)
                ):
                    raise ValueError("Verify the offline archive")
                if phase == "prepared":
                    if action == "check" and enabled[0][0]:
                        phase = "returned"
                        db.execute("UPDATE archive_handoff SET phase='returned'")
                    elif action != "switch" or row[3]["stand"] != before:
                        raise ValueError("Verify the interrupted switch")
            if phase in {"active", "returning"}:
                if action != "rollback" or approval != row[1]:
                    raise ValueError("Already switched")
                latest = stand(db, session)
                differences = [
                    key
                    for key, value in latest.items()
                    if row[3]["archive"].get(key) != value
                ]
                if row[3]["stand"] != before:
                    differences.append("stand")
                if not row[2]:
                    differences.append("desktop")
                if differences:
                    write_json(
                        folder,
                        "switch.json",
                        {
                            "approval": row[1],
                            "differences": differences,
                            "baseline": row[3],
                            "stand": before,
                            "archive": latest,
                        },
                    )
                    print(
                        "Возврат остановлен. Сохраните обе версии, сверьте журнал приёма, платежи и доставки по switch.json."
                    )
                    return 2
                if phase == "active":
                    if not archive_analysis.active(db, session):
                        raise ValueError("Inactive receiver")
                    archive_analysis.set_active(db, session, False)
                    db.execute("UPDATE polling SET enabled=false")
                    db.execute("UPDATE archive_handoff SET phase='returning'")
                    db.commit()
                if not enabled[0][0]:
                    previous.execute("UPDATE polling SET enabled=true")
                    previous.commit()
                db.execute(
                    "UPDATE archive_handoff SET phase='returned',confirmed=NULL,approval=NULL,cycle=cycle+1"
                )
                print("Возврат завершён. Запустите только прежнего получателя.")
                return 0
            files, _ = archive_registry.current_files(db, session, manifest)
            archive_copy.verify_files(
                target,
                {"links": []},
                {f["key"]: f | {"state": "done"} for f in files},
                complete=True,
            )
            index = archive_search.coverage(session)
            quality = verified_quality(db, session, report, index)
            result = {
                "cycle": row[5],
                "quality": quality,
                **row[0],
                "stand": before,
                "indexed": index["words"],
                "vectors": index["vectors"],
                "plan": manifest["fingerprint"],
                "private": index["private"],
                "obsidian": sum(
                    bool(f["id"]) and f["source"] == "vault" for f in files
                ),
                "saved": sum(f["kind"] == "message" for f in files),
            }
            print(
                f"Obsidian · {result['obsidian']} · Избранное · {result['saved']} · предупреждений {result['warnings']} · в индексе {result['indexed']}"
            )
            print(
                f"На стенде заметок {before['notes']} · активных задач {before['tasks']} · незавершённых доставок {before['pending']} · операций AI {before['operations']} · расходы ${before['spent']} · резерв ${before['reserved']}"
            )
            blocked = (
                quality is None
                or any(before[k] for k in ("tasks", "pending", "operations"))
                or any(index[k] for k in ("missing", "pending", "incomplete"))
            )
            if action == "check":
                result["approval"] = None if blocked else digest(result)
                db.execute(
                    "UPDATE archive_handoff SET approval=%s,confirmed=NULL",
                    (result["approval"],),
                )
                write_json(folder, "switch.json", result)
                print(
                    "Устраните расхождения и повторите проверку."
                    if blocked
                    else "Проверьте switch.json и подтвердите решение на компьютере."
                )
                return 2 if blocked else 0
            if (
                blocked
                or not approval
                or row[1] != approval
                or not row[2]
                or approval != digest(result)
            ):
                raise ValueError("Stale approval")
            if action != "switch" or archive_analysis.active(db, session):
                raise ValueError("Unsupported action")
            if set(archive_ledger.stores(old, prefix="TEST_")) & set(
                archive_ledger.stores(session)
            ):
                raise ValueError("Shared auxiliary storage")
            if phase != "prepared":
                receiver.initialize(db)
                prior = archive_ledger.transfer(
                    previous, old, db, session, refresh=phase == "returned"
                )
                db.execute(
                    """INSERT INTO polling(bot_id,owner_id,vault,folder,journal,merges,next_update,last_message,received_at,enabled) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,false)
                    ON CONFLICT(bot_id,owner_id) DO UPDATE SET next_update=excluded.next_update,last_message=excluded.last_message,received_at=excluded.received_at""",
                    (
                        *session[2:],
                        *receiver.storage(session),
                        before["offset"],
                        before["last_message"],
                        before.get("received_at"),
                    ),
                )
                baseline = {
                    "stand": before,
                    "archive": stand(db, session, publishing=True),
                    "prior": prior,
                }
                db.execute(
                    "UPDATE archive_handoff SET baseline=%s,phase='publishing'",
                    (Jsonb(baseline),),
                )
                # Persist the disabled destination and exact journal intent first.
                db.commit()
                db.execute("SELECT 1 FROM archive_handoff FOR UPDATE")
                publish_journal(db, session, baseline)
            # Session locks protect both polling boundaries across commits.
            db.commit()
            if enabled[0][0]:
                previous.execute("UPDATE polling SET enabled=false")
                previous.commit()
            if not db.execute(
                """UPDATE archive_handoff SET phase='active',confirmed=NULL
                WHERE phase='prepared' AND approval=%s AND confirmed>now()-interval '10 minutes'""",
                (approval,),
            ).rowcount:
                raise ValueError("Expired decision")
            archive_analysis.set_active(db, session, True)
            db.execute("UPDATE polling SET enabled=true")
            db.commit()
            print("Рабочая копия подключена. Запустите только нового получателя.")
            return 0


def main(argv: list[str] | None = None) -> int:
    parser = Parser(description="Смена хранилища и возврат", allow_abbrev=False)
    parser.add_argument(
        "action", choices=("probe", "proof", "check", "confirm", "switch", "rollback")
    )
    parser.add_argument("--target", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--approve")
    try:
        args = parser.parse_args(argv)
        if args.target.is_relative_to(args.report) or args.report.is_relative_to(
            args.target
        ):
            raise ValueError("Overlapping directories")
        with (
            directory(args.target),
            directory(args.report, output=True),
            private_directory(args.report) as folder,
        ):
            fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return run(args.action, args.report, args.target, folder, args.approve)
    except (ValueError, OSError, TypeError, KeyError, psycopg.Error):
        print(
            "Остановлено. Сохраните обе стороны. Сверьте план, папки, базу, журнал и новые события. Повторите проверку."
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
