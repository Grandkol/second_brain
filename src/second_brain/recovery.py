"""Offline recovery of one stopped receiver from a verified PostgreSQL and file backup."""

import fcntl
import json
import os
import stat
from hashlib import file_digest, sha256
from pathlib import Path

import psycopg
from psycopg import sql

from second_brain import archive_costs, archive_ledger, archive_registry, receiver
from second_brain.archive import Parser
from second_brain.archive_paths import directory, read_file
from second_brain.archive_switch import digest
from second_brain.task_versions import Connection, TaskSession


def require_private_directory(folder: int) -> None:
    info = os.fstat(folder)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("Private directory required")


def tree(root: Path, *, copy_to: Path | None = None) -> str:
    """Hash or stage the same bytes from open descriptors, never following links."""
    result = sha256()

    def visit(folder: int, target: Path | None) -> None:
        if target is not None:
            target.mkdir(mode=0o700)
        before = os.fstat(folder)
        for name in sorted(os.listdir(folder)):
            destination = target / name if target is not None else None
            info = os.stat(name, dir_fd=folder, follow_symlinks=False)
            result.update(os.fsencode(name) + b"\0")
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            if stat.S_ISDIR(info.st_mode):
                child = os.open(name, flags | os.O_DIRECTORY, dir_fd=folder)
                try:
                    result.update(b"D")
                    visit(child, destination)
                finally:
                    os.close(child)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                with os.fdopen(os.open(name, flags, dir_fd=folder), "rb") as stream:
                    if not os.path.samestat(info, os.fstat(stream.fileno())):
                        raise ValueError("File replaced")
                    if destination is None:
                        content = file_digest(stream, "sha256")
                    else:
                        content = sha256()
                        with destination.open("xb") as output:
                            while chunk := stream.read(1024 * 1024):
                                content.update(chunk)
                                output.write(chunk)
                    result.update(b"F" + content.digest())
            else:
                raise ValueError("Unsafe backup entry")
            after = os.stat(name, dir_fd=folder, follow_symlinks=False)
            if (
                not os.path.samestat(info, after)
                or info.st_ctime_ns != after.st_ctime_ns
            ):
                raise ValueError("Unstable backup entry")
        result.update(b"\0")
        if os.fstat(folder).st_ctime_ns != before.st_ctime_ns:
            raise ValueError("Unstable directory")

    with directory(root) as folder:
        visit(folder, copy_to)
    return result.hexdigest()


def database_digest(db: Connection) -> str:
    """Compare logical data across pg_dump/pg_restore, independent of OIDs and row order."""
    db.execute("SET LOCAL TIME ZONE 'UTC'")
    db.execute("SET LOCAL DateStyle = 'ISO, YMD'")
    db.execute("SET LOCAL bytea_output = 'hex'")
    rows = db.execute("""SELECT relname,relkind FROM pg_class
        WHERE relnamespace=current_schema()::regnamespace AND relkind IN ('r','S')
        ORDER BY relname COLLATE "C" """).fetchall()
    result = sha256()
    for name, kind in rows:
        table = sql.Identifier(name)
        result.update(digest((name, kind)).encode())
        if kind == "S":
            state = db.execute(
                sql.SQL("SELECT last_value,is_called FROM {}").format(table)
            ).fetchone()
            result.update(digest(state).encode())
            continue
        db.execute(sql.SQL("LOCK TABLE {} IN SHARE MODE NOWAIT").format(table))
        query = sql.SQL("""SELECT sha256(convert_to(to_jsonb(t)::text,'UTF8'))
                          FROM {} t ORDER BY 1""").format(table)
        with db.cursor(name="recovery_rows") as cursor:
            cursor.execute(query)
            for (value,) in cursor:
                result.update(value)
    return result.hexdigest()


def rebind(
    db: Connection, session: TaskSession, original: tuple[str, ...], archive: bool
) -> None:
    vault, folder, journal, merges = receiver.storage(session)
    if not folder:
        raise ValueError("Missing destination")
    if original[0] != vault:
        tables = db.execute("""SELECT table_name FROM information_schema.columns
            WHERE table_schema=current_schema() AND column_name='vault'
            AND starts_with(table_name,'graph_')""").fetchall()
        for (table,) in tables:
            db.execute(
                sql.SQL("""UPDATE {} SET vault=%s
                WHERE bot_id=%s AND owner_id=%s AND vault=%s""").format(
                    sql.Identifier(table)
                ),
                (vault, *session[2:], original[0]),
            )
    # Keep the original logical pair in comparisons against pre-move handoff
    # snapshots. Each lease and switch still verifies the physical paths first.
    if len(original) == 4:
        db.execute("ALTER TABLE polling ADD COLUMN IF NOT EXISTS handoff_pair text")
        changed = db.execute(
            """UPDATE polling SET vault=%s,folder=%s,journal=%s,merges=%s,
            handoff_pair=coalesce(handoff_pair,%s)
            WHERE bot_id=%s AND owner_id=%s""",
            (vault, folder, journal, merges, digest(original), *session[2:]),
        ).rowcount
        if changed != 1:
            raise ValueError("Unknown receiver")
    if archive:
        if (
            db.execute(
                """UPDATE archive_binding SET vault=%s,folder=%s
            WHERE bot_id=%s AND owner_id=%s AND vault=%s AND folder=%s""",
                (vault, folder, *session[2:], *original[:2]),
            ).rowcount
            != 1
        ):
            raise ValueError("Unknown archive")
        if (
            db.execute(
                """UPDATE archive_analysis SET binding=%s
            WHERE bot_id=%s AND owner_id=%s""",
                (archive_costs.binding(db, session), *session[2:]),
            ).rowcount
            != 1
        ):
            raise ValueError("Unknown registration")
        db.execute("""UPDATE archive_handoff SET confirmed=NULL,
            approval=CASE WHEN phase!='review' THEN approval END""")


def verify_archive(db: Connection, session: TaskSession, enabled: bool | None) -> None:
    with directory(archive_registry.guard(session.vault), output=True):
        pass
    phase = {None: "review", True: "active", False: "returned"}[enabled]
    if db.execute("SELECT phase FROM archive_handoff").fetchall() != [(phase,)]:
        raise ValueError("Unfinished handoff")
    if db.execute(
        """SELECT active FROM archive_analysis
            WHERE bot_id=%s AND owner_id=%s AND binding=%s""",
        (*session[2:], archive_costs.binding(db, session)),
    ).fetchall() != [(bool(enabled),)]:
        raise ValueError("Wrong activation")
    receiver.verify_archive(db, session)


def original_storage(
    db: Connection, session: TaskSession, archive: bool
) -> tuple[tuple[str, ...], bool | None]:
    rows = []
    if db.execute("SELECT to_regclass('polling')").fetchone() != (None,):
        rows = db.execute("""SELECT vault,folder,journal,merges,enabled,bot_id,owner_id,
            receiving FROM polling FOR UPDATE NOWAIT""").fetchall()
    if archive and not rows:
        # A registered, offline copy has no receiver or journal before cutover.
        pair = db.execute(
            "SELECT vault,folder FROM archive_binding WHERE bot_id=%s AND owner_id=%s",
            session[2:],
        ).fetchone()
        if not pair or db.execute("SELECT 1 FROM chat_journal LIMIT 1").fetchone():
            raise ValueError("Unexpected offline archive")
        return pair, None
    if len(rows) != 1 or rows[0][5:7] != session[2:] or rows[0][7]:
        raise ValueError("Wrong or busy receiver")
    return rows[0][:4], rows[0][4]


def recover(
    db: Connection,
    session: TaskSession,
    seal: str | None,
    approval: str | None,
    *,
    stage: Path | None = None,
) -> str:
    receiver.lock(db, session.bot_id)
    db.execute("SET LOCAL lock_timeout = '2s'")
    pair = receiver.storage(session)
    archive = db.execute("SELECT to_regclass('archive_binding')").fetchone() != (None,)
    original, enabled = original_storage(db, session, archive)
    if (
        not original[1]
        or not pair[1]
        or os.path.lexists(archive_registry.guard(session.vault)) != archive
    ):
        raise ValueError("Wrong Vault")
    journal, merges = archive_ledger.stores(session)
    if journal.parent.is_relative_to(merges) or merges.is_relative_to(journal.parent):
        raise ValueError("Overlapping stores")
    if enabled is None:
        if os.path.lexists(journal):
            raise ValueError("Unexpected offline journal")
    else:
        with directory(journal.parent, output=True):
            pass
    if os.path.lexists(merges):
        with directory(merges, output=True) as folder:
            require_private_directory(folder)
    elif db.execute(
        "SELECT 1 FROM graph_merges WHERE expires>now() LIMIT 1"
    ).fetchone():
        raise ValueError("Missing merge store")
    files = tree(session.vault, copy_to=stage / "vault" if stage else None)
    undo = (
        tree(merges, copy_to=stage / "merges" if stage else None)
        if os.path.lexists(merges)
        else None
    )
    fingerprint = digest(("recovery-v1", session[2:], database_digest(db), files, undo))
    if seal is None:
        if original != pair[: len(original)]:
            raise ValueError("Cannot seal a different Vault")
    else:
        if seal != fingerprint:
            raise ValueError("Backup changed")
        rebind(db, session, original, archive)
    if archive:
        verify_archive(db, session, enabled)
    item = None
    if enabled is not None:
        saved = archive_ledger.journal_record(db, session)
        item = archive_ledger.check_journal(db, session, recover=seal is not None)
        if not set(saved["erased"]) <= set(item["erased"]):
            raise ValueError("Missing prior erasures")
    if receiver.storage(session) != pair:
        raise ValueError("Destination replaced")
    if seal is None:
        return fingerprint
    token = digest(
        (seal, pair, db.info.dbname, archive_costs.binding(db, session), item)
    )
    if approval is not None and (
        approval != token
        or tree(session.vault) != files
        or (tree(merges) if os.path.lexists(merges) else None) != undo
        or (
            item is not None
            and json.loads(read_file(journal.parent, Path(journal.name))) != item
        )
        or receiver.storage(session) != pair
    ):
        raise ValueError("Stale approval")
    return token


def main(argv: list[str] | None = None) -> int:
    parser = Parser(
        description="Восстановление остановленной установки", allow_abbrev=False
    )
    parser.add_argument("action", choices=("seal", "check", "restore"))
    parser.add_argument("--seal")
    parser.add_argument("--approve")
    parser.add_argument("--source-offline", action="store_true")
    try:
        args = parser.parse_args(argv)
        apply = args.action == "restore"
        if (
            (args.action == "seal") != (args.seal is None)
            or apply != (args.approve is not None)
            or apply != args.source_offline
        ):
            raise ValueError("Missing confirmation")
        session = TaskSession(
            os.environ["TEST_DATABASE_URL"],
            Path(os.environ["TEST_VAULT_PATH"]),
            int(os.environ["TELEGRAM_BOT_ID"]),
            int(os.environ["TELEGRAM_OWNER_ID"]),
        )
        with (
            directory(session.vault) as folder,
            psycopg.connect(session.database) as db,
        ):
            fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with db.transaction(force_rollback=not apply):
                token = recover(db, session, args.seal, args.approve)
        if apply:
            print(
                "Привязки восстановлены. Проверьте состояние перед запуском одного получателя."
            )
        elif args.action == "check":
            print("Копия проверена. Код подтверждения", token)
        else:
            print("Контрольная сумма копии", token)
        return 0
    except (OSError, ValueError, TypeError, KeyError, psycopg.Error):
        print(
            "Остановлено. Проверьте параметры, остановку получателя, копию, права и независимый журнал."
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
