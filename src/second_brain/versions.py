"""Private preimages for local replacements and removals in the configured Vault."""

import os
import re
import stat
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from time import time_ns

from second_brain.archive_paths import directory
from second_brain.vault import read_audio, store_audio

NAME = re.compile(r"[0-9]+-([a-f0-9]{64})\.sbv")


def history(vault: Path) -> Path | None:
    configured = os.getenv("VAULT_HISTORY_DIR")
    if configured is None:
        return None
    target = Path(configured)
    if (
        str(vault) != os.getenv("TEST_VAULT_PATH")
        or not target.is_absolute()
        or ".." in target.parts
        or target.is_relative_to(vault)
        or vault.is_relative_to(target)
    ):
        raise OSError("Unsafe history location")
    return target


def check(folder: int) -> None:
    info = os.fstat(folder)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise OSError("Private history required")


def preserve(vault: Path, path: Path, raw: bytes) -> None:
    if target := history(vault):
        data = bytes(path) + b"\0" + raw
        name = f"{time_ns()}-{sha256(data).hexdigest()}.sbv"
        with directory(target, output=True) as folder:
            check(folder)
            store_audio(folder, name, data)


def read(folder: int, name: str) -> tuple[Path, bytes]:
    match = NAME.fullmatch(name)
    if not match:
        raise ValueError("Invalid version")
    raw = read_audio(folder, name)
    path, marker, data = raw.partition(b"\0")
    relative = Path(os.fsdecode(path))
    if (
        not marker
        or not relative.name
        or relative.is_absolute()
        or ".." in relative.parts
        or sha256(raw).hexdigest() != match[1]
    ):
        raise ValueError("Corrupt version")
    return relative, data


def healthy(vault: Path) -> bool:
    try:
        target = history(vault)
        if target is None:
            return False
        with directory(target, output=True) as folder:
            check(folder)
            return os.access(target, os.W_OK) and ".version-error" not in os.listdir(
                folder
            )
    except (OSError, ValueError):
        return False


def expire(vault: Path, now: datetime) -> None:
    if target := history(vault):
        cutoff = (now - timedelta(days=90)).timestamp()
        with directory(target, output=True) as folder:
            check(folder)
            for name in os.listdir(folder):
                if not NAME.fullmatch(name):
                    continue
                try:
                    info = os.stat(name, dir_fd=folder, follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise ValueError("Invalid history file")
                    if info.st_mtime < cutoff:
                        read(folder, name)
                        os.unlink(name, dir_fd=folder)
                except (OSError, ValueError):
                    store_audio(folder, ".version-error", b"check")
            os.fsync(folder)
