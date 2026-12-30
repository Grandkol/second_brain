"""Offline capture, encrypted publication and repeatable recovery drills for one test pair."""

import fcntl
import json
import os
import subprocess
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from itertools import combinations
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import psycopg

from second_brain import archive_ledger, recovery
from second_brain.archive import Parser
from second_brain.archive_paths import directory, read_file, write_json
from second_brain.backup_tools import Repository, dump, restored_database, snapshot_id
from second_brain.task_versions import TaskSession


@dataclass(frozen=True)
class Receipt:
    bot: int
    owner: int
    revision: str
    role: str
    postgres: int
    captured: str
    seal: str
    bundle: str

    def check(self, path: Path) -> None:
        if recovery.tree(path) != self.bundle:
            raise ValueError("Bundle changed")


def separate(*paths: Path) -> None:
    for left, right in combinations(paths, 2):
        if left.is_relative_to(right) or right.is_relative_to(left):
            raise ValueError("Overlapping backup directories")


def save_journal(state: Path, folder: int, item: dict[str, Any]) -> None:
    try:
        prior = json.loads(read_file(state, Path("journal.json")))
    except FileNotFoundError:
        if os.path.lexists(state / "latest.json"):
            raise ValueError("Missing independent journal") from None
    else:
        if (
            prior["id"] != item["id"]
            or prior["revision"] > item["revision"]
            or (prior["revision"] == item["revision"] and prior != item)
            or not set(prior["erased"]) <= set(item["erased"])
        ):
            raise ValueError("Inconsistent journal")
    write_json(folder, "journal.json", item)


def capture(work: Path, state: Path, folder: int) -> None:
    session = TaskSession(
        os.environ["TEST_DATABASE_URL"],
        Path(os.environ["TEST_VAULT_PATH"]),
        int(os.environ["TELEGRAM_BOT_ID"]),
        int(os.environ["TELEGRAM_OWNER_ID"]),
    )
    config = Path(os.environ["BACKUP_CONFIG_DIR"])
    journal, merges = archive_ledger.stores(session)
    separate(work, state, config, session.vault, journal.parent, merges)
    if any(work.iterdir()):
        raise ValueError("Fresh staging directory required")
    with directory(config, output=True) as settings:
        recovery.require_private_directory(settings)
        if not os.listdir(settings):
            raise ValueError("Missing configuration")
    bundle = work / "bundle"
    bundle.mkdir(mode=0o700)
    receipt, item = stage_bundle(session, config, bundle)
    save_journal(state, folder, item)
    with directory(work) as staging:
        write_json(staging, "receipt.json", asdict(receipt))


def stage_bundle(
    session: TaskSession, config: Path, bundle: Path
) -> tuple[Receipt, dict[str, Any]]:
    with (
        directory(session.vault) as vault,
        psycopg.connect(session.database) as db,
        db.transaction(force_rollback=True),
    ):
        fcntl.flock(vault, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if db.execute("SELECT to_regclass('archive_binding')").fetchone() != (None,):
            raise ValueError("Archive excluded")
        version = db.info.server_version
        captured = datetime.now(UTC).isoformat()
        seal = recovery.recover(db, session, None, None, stage=bundle)
        item = archive_ledger.check_journal(db, session)
        with directory(bundle) as output:
            write_json(output, "journal.json", item)
        settings_hash = recovery.tree(config, copy_to=bundle / "config")
        dump(session.database, bundle / "database.dump")
        if (
            seal != recovery.recover(db, session, None, None)
            or item != archive_ledger.check_journal(db, session)
            or settings_hash != recovery.tree(config)
        ):
            raise ValueError("Source changed during capture")
    receipt = Receipt(
        *session[2:],
        os.environ["BACKUP_REVISION"],
        "test",
        version,
        captured,
        seal,
        recovery.tree(bundle),
    )
    return receipt, item


def drill(
    repo: Repository, work: Path, state: Path, snapshot: str, receipt: Receipt
) -> None:
    if receipt.role != "test" or receipt.postgres // 10000 != 17:
        raise ValueError("Unexpected installation")
    with TemporaryDirectory(dir=work) as temporary:
        root = Path(temporary)
        bundle = root / "restore"
        repo.restore(snapshot, bundle)
        receipt.check(bundle)
        journal = root / "policy"
        journal.mkdir(mode=0o700)
        (journal / "journal.json").write_bytes(read_file(state, Path("journal.json")))
        with restored_database(bundle, journal) as db:
            session = TaskSession("", bundle / "vault", receipt.bot, receipt.owner)
            with db.transaction(force_rollback=True):
                recovery.recover(db, session, receipt.seal, None)


def publish(repo: Repository, work: Path, state: Path, folder: int) -> None:
    receipt = Receipt(**json.loads(read_file(work, Path("receipt.json"))))
    bundle = work / "bundle"
    receipt.check(bundle)
    if read_file(bundle, Path("journal.json")) != read_file(
        state, Path("journal.json")
    ):
        raise ValueError("Superseded capture")
    candidate = repo.upload(bundle)
    drill(repo, work, state, candidate, receipt)
    snapshot = repo.promote(candidate)
    write_json(folder, snapshot + ".json", asdict(receipt))
    write_json(folder, "latest.json", {"snapshot": snapshot})
    repo.rotate()


def run(argv: list[str] | None = None) -> None:
    parser = Parser(description="Резервирование тестовой установки", allow_abbrev=False)
    parser.add_argument("action", choices=("capture", "publish", "verify"))
    parser.add_argument("--snapshot", help="Полный идентификатор проверенной копии")
    args = parser.parse_args(argv)
    if os.getenv("ARCHIVE_DATABASE_URL") or (
        args.snapshot is not None and args.action != "verify"
    ):
        raise ValueError("Invalid backup scope")
    work = Path(os.environ["BACKUP_WORK_DIR"])
    state = Path(os.environ["BACKUP_STATE_DIR"])
    separate(work, state)
    with (
        directory(state, output=True) as folder,
        directory(work, output=True) as staging,
    ):
        recovery.require_private_directory(folder)
        recovery.require_private_directory(staging)
        fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "capture":
            capture(work, state, folder)
            return
        repo = Repository()
        if repo.local is not None:
            separate(work, state, repo.local)
        if args.action == "publish":
            publish(repo, work, state, folder)
            return
        snapshot = args.snapshot
        if snapshot is None:
            snapshot = json.loads(read_file(state, Path("latest.json")))["snapshot"]
        snapshot_id(snapshot)
        receipt = Receipt(**json.loads(read_file(state, Path(snapshot + ".json"))))
        drill(repo, work, state, snapshot, receipt)


def main(argv: list[str] | None = None) -> int:
    mask = os.umask(0o077)
    try:
        run(argv)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        psycopg.Error,
        subprocess.SubprocessError,
    ):
        print(
            "Операция резервирования не завершена. Проверьте службы, копию, права и свободное место."
        )
        return 2
    finally:
        os.umask(mask)
    print("Операция резервирования выполнена.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
