"""Private, read-back verified snapshots of the selected inputs."""

import os
import stat
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from second_brain.archive_paths import Layout, directory, read_file
from second_brain.archive_telegram import encode, saved_messages
from second_brain.vault import private_directory, store_audio


def manifest(report: dict[str, Any]) -> dict[Path, str]:
    plan = report["plan"]
    files = {}
    if plan["telegram"]:
        files[Path("telegram/result.json")] = plan["telegram"]["version"]
        for name, info in plan["telegram"]["markers"].items():
            files[Path("telegram") / name] = info["version"]
    for row in plan["entries"]:
        if row["source"] == "vault" and row["version"] and row["status"] != "excluded":
            files[Path("vault") / row["path"]] = row["version"]
        for item in row["attachments"]:
            for name, info in item.get("markers", {}).items():
                files[Path("telegram") / name] = info["version"]
            if "version" in item:
                files[Path("telegram") / item["path"]] = item["version"]
    return files


def store(root: Path, path: Path, raw: bytes) -> None:
    for folder in reversed(path.parents):
        with private_directory(root / folder):
            pass
    with private_directory(root / path.parent) as fd:
        store_audio(fd, path.name, raw)


def check_files(root: Path, expected: dict[Path, str]) -> None:
    folders = {p for name in expected for p in name.parents} | {Path()}
    names: dict[Path, set[str]] = {p: set() for p in folders}
    for path in expected.keys() | (folders - {Path()}):
        names[path.parent].add(path.name)
    for folder in folders:
        with directory(root / folder, output=True) as fd:
            if set(os.listdir(fd)) != names[folder]:
                raise ValueError("Unexpected snapshot contents")
            for name in [".", *names[folder]]:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    raise ValueError("Unsafe snapshot permissions")
                if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                    raise ValueError("Invalid snapshot entry")
    for path, version in expected.items():
        if sha256(read_file(root, path)).hexdigest() != version:
            raise ValueError("Snapshot changed")


def snapshot(layout: Layout, report: dict[str, Any], *, create: bool) -> None:
    files = manifest(report)
    root = layout.backup / report["fingerprint"]
    if create:
        with private_directory(layout.backup), private_directory(root):
            for path, version in files.items():
                if path == Path("telegram/result.json"):
                    assert layout.telegram
                    raw = encode(
                        saved_messages(
                            layout.telegram, report["plan"]["telegram"]["id"]
                        )
                    )
                else:
                    source = Path(layout.roots()[path.parts[0]])
                    raw = read_file(source, Path(*path.parts[1:]))
                if sha256(raw).hexdigest() != version:
                    raise ValueError("Source changed")
                store(root, path, raw)

    check_files(root, files)
    if create:
        with TemporaryDirectory(dir=layout.backup) as restored:
            for path in files:
                store(Path(restored), path, read_file(root, path))
            check_files(Path(restored), files)
    report["backup"] = {"verified": len(files), "restored": len(files)}
