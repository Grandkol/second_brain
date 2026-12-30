"""Constrain subprocess credentials, destinations and output for offline backups."""

import json
import os
import re
import stat
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import psycopg
from psycopg.conninfo import conninfo_to_dict

from second_brain.archive_paths import directory
from second_brain.task_versions import Connection

BASE = {"PATH": os.environ["PATH"], "LC_ALL": "C.UTF-8", "TZ": "UTC"}
HOST = "second-brain-test"
PENDING = "second-brain-pending"
VERIFIED = "second-brain-verified"


def execute(
    *command: str, env: dict[str, str], cwd: Path, output: bool = False
) -> bytes:
    result = subprocess.run(
        command,
        env=BASE | env,
        cwd=cwd,
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE if output else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=1800,
    )
    return result.stdout or b""


def dump(dsn: str, target: Path) -> None:
    options = conninfo_to_dict(dsn)
    allowed = {
        "host",
        "port",
        "dbname",
        "user",
        "password",
        "sslmode",
        "connect_timeout",
        "passfile",
    }
    if (
        not options.keys() <= allowed
        or not {"host", "dbname", "user"} <= options.keys()
    ):
        raise ValueError("Explicit connection required")
    env = {
        "PG" + key.upper(): str(value)
        for key, value in options.items()
        if value is not None
    }
    env["PGDATABASE"] = env.pop("PGDBNAME")
    execute(
        "pg_dump",
        "--no-password",
        "--format=custom",
        "--no-owner",
        "--file",
        str(target),
        env=env,
        cwd=target.parent,
    )


@contextmanager
def restored_database(bundle: Path, journal: Path) -> Iterator[Connection]:
    """Only restore into a fresh socket-only cluster owned by this process."""
    if "PGHOSTADDR" in os.environ or "PGSERVICE" in os.environ:
        raise ValueError("Unexpected libpq override")
    data = bundle.parent / "pgdata"
    with TemporaryDirectory(dir="/tmp") as socket:
        env = {"PGHOST": socket, "PGUSER": "postgres", "PGDATA": str(data)}
        execute(
            "initdb",
            "-U",
            "postgres",
            "--auth-local=trust",
            "--auth-host=reject",
            "--encoding=UTF8",
            "--no-sync",
            env=env,
            cwd=data.parent,
        )
        try:
            execute(
                "pg_ctl",
                "-w",
                "-o",
                f"-c listen_addresses= -k {socket}",
                "start",
                env=env,
                cwd=data.parent,
            )
            execute(
                "pg_restore",
                "--dbname=postgres",
                "--no-password",
                "--no-owner",
                "--no-acl",
                "--single-transaction",
                "--exit-on-error",
                str(bundle / "database.dump"),
                env=env,
                cwd=data.parent,
            )
            with (
                recovery_paths(bundle, journal),
                psycopg.connect(
                    host=socket, user="postgres", dbname="postgres", port=5432
                ) as db,
            ):
                yield db
        finally:
            if (data / "postmaster.pid").exists():
                execute(
                    "pg_ctl", "-w", "-m", "immediate", "stop", env=env, cwd=data.parent
                )


@contextmanager
def recovery_paths(bundle: Path, journal: Path) -> Iterator[None]:
    paths = {
        "CHAT_RESTRICTIONS_DIR": str(journal),
        "GRAPH_ARCHIVE_DIR": str(bundle / "merges"),
    }
    previous = {key: os.environ.get(key) for key in paths}
    try:
        os.environ.update(paths)
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def snapshot_id(value: str) -> str:
    if not re.fullmatch("[a-f0-9]{64}", value):
        raise ValueError("Invalid snapshot ID")
    return value


class Repository:
    def __init__(self) -> None:
        location = os.environ["RESTIC_REPOSITORY"]
        key = Path(os.environ["RESTIC_PASSWORD_FILE"])
        with directory(key.parent, output=True):
            info = key.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
            ):
                raise ValueError("Unsafe password file")
        self.env = {"RESTIC_REPOSITORY": location, "RESTIC_PASSWORD_FILE": str(key)}
        self.local: Path | None = None
        if location.startswith("s3:https://"):
            url = urlsplit(location[3:])
            if (
                not url.hostname
                or url.username is not None
                or not url.path.strip("/")
                or url.query
                or url.fragment
            ):
                raise ValueError("Invalid S3 repository")
            for name in (
                "AWS_ACCESS_KEY_ID",
                "AWS_SECRET_ACCESS_KEY",
                "AWS_SESSION_TOKEN",
                "AWS_DEFAULT_REGION",
            ):
                if name in os.environ:
                    self.env[name] = os.environ[name]
        else:
            self.local = Path(location)
            with directory(self.local, output=True):
                if key.is_relative_to(self.local):
                    raise ValueError("Key inside repository")

    def command(self, *args: str, cwd: Path = Path("/"), output: bool = False) -> bytes:
        return execute(
            "restic",
            "--no-cache",
            "--json",
            *args,
            cwd=cwd,
            env=self.env,
            output=output,
        )

    def upload(self, bundle: Path) -> str:
        result = self.command(
            "backup",
            "--force",
            "--host",
            HOST,
            "--tag",
            PENDING,
            ".",
            cwd=bundle,
            output=True,
        )
        for line in result.splitlines():
            item = json.loads(line)
            if item["message_type"] == "summary":
                return snapshot_id(item["snapshot_id"])
        raise ValueError("No backup summary")

    def restore(self, snapshot: str, target: Path) -> None:
        self.command(
            "restore", snapshot_id(snapshot), "--target", str(target), "--verify"
        )

    def promote(self, candidate: str) -> str:
        result = self.command(
            "tag", "--set", VERIFIED, snapshot_id(candidate), output=True
        )
        for line in result.splitlines():
            # Restic 0.18 also writes a plain-text lock notice in JSON mode.
            if not line.startswith(b"{"):
                continue
            item = json.loads(line)
            if item.get("old_snapshot_id") == candidate:
                return snapshot_id(item["new_snapshot_id"])
        raise ValueError("Snapshot not promoted")

    def rotate(self) -> None:
        # Only the single writer for this installation uses this staging tag.
        pending = json.loads(
            self.command("snapshots", "--host", HOST, "--tag", PENDING, output=True)
        )
        abandoned = [
            snapshot_id(item["id"])
            for item in pending
            if item["hostname"] == HOST and item["tags"] == [PENDING]
        ]
        if abandoned:
            self.command("forget", *abandoned, "--prune")
        self.command(
            "forget",
            "--host",
            HOST,
            "--tag",
            VERIFIED,
            "--group-by",
            "host",
            "--keep-hourly",
            "24",
            "--keep-daily",
            "14",
            "--keep-weekly",
            "8",
            "--keep-monthly",
            "12",
            "--prune",
        )
