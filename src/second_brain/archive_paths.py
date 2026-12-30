"""Path and file boundaries for the local import."""

import json
import ntpath
import os
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from itertools import combinations
from pathlib import Path, PureWindowsPath
from typing import Any, Self
from unicodedata import normalize
from uuid import uuid4

TEMP = (
    ".tmp",
    ".bak",
    ".swp",
    ".tmp.md",
    ".bak.md",
    ".swp.md",
    "~",
    ".conflict",
    ".backup",
    ".sqlite",
    ".db",
)


def canonical(name: str) -> str:
    return normalize("NFC", name).casefold()


def valid_name(name: str) -> bool:
    return (
        not ntpath.isreserved(name)
        and name not in ("", ".", "..")
        and "/" not in name
        and "\\" not in name
        and not PureWindowsPath(name).drive
        and len(name.encode("utf-16-le")) <= 510
    )


def redirected(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


@contextmanager
def directory(
    path: Path, *, output: bool = False, synchronized: bool = False
) -> Iterator[int]:
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Invalid directory")
    with ExitStack() as stack:
        parent = None
        for level, part in enumerate(path.parts, 1):
            fd = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, fd)
            if redirected(os.fstat(fd)):
                raise ValueError("Redirection")
            for marker in (".git", ".stfolder", ".obsidian") if output else (".git",):
                try:
                    info = os.stat(marker, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if (
                    marker in (".stfolder", ".obsidian")
                    and synchronized
                    and level == len(path.parts)
                    and stat.S_ISDIR(info.st_mode)
                    and not redirected(info)
                ):
                    continue
                if marker == ".git" and stat.S_ISDIR(info.st_mode):
                    git = os.open(marker, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    stack.callback(os.close, git)
                    if "HEAD" not in os.listdir(git):
                        continue
                raise ValueError("Protected directory")
            parent = fd
        yield fd


@dataclass(frozen=True)
class Layout:
    vault: Path | None
    telegram: Path | None
    report: Path
    target: Path
    backup: Path

    def roots(self) -> dict[str, str]:
        return {key: str(path) for key, path in vars(self).items() if path is not None}

    @classmethod
    def from_report(
        cls, report: Path, data: dict[str, Any], *, expected_target: Path | None = None
    ) -> Self:
        roots = data["plan"]["roots"]
        layout = cls(
            Path(roots["vault"]) if "vault" in roots else None,
            Path(roots["telegram"]) if "telegram" in roots else None,
            report,
            Path(roots["target"]),
            Path(roots["backup"]),
        )
        if (
            roots != layout.roots()
            or (expected_target is not None and expected_target != layout.target)
            or sha256(json.dumps(data["plan"], sort_keys=True).encode()).hexdigest()
            != data["fingerprint"]
        ):
            raise ValueError("Invalid report")
        layout.validate()
        return layout

    def validate(self) -> None:
        if not (self.vault or self.telegram):
            raise ValueError("Missing source")
        roots = list(map(Path, self.roots().values()))
        if active := os.getenv("TEST_VAULT_PATH"):
            roots.append(Path(active))
        roots += [
            p
            for p in (Path.cwd(), *Path(__file__).parents)
            if (p / "pyproject.toml").exists()
        ]
        for a, b in combinations([Path(canonical(str(p))) for p in roots], 2):
            if a == b and a not in [Path(canonical(p)) for p in self.roots().values()]:
                continue
            if a.is_relative_to(b) or b.is_relative_to(a):
                raise ValueError("Overlapping directories")
        for path in map(Path, self.roots().values()):
            if not all(valid_name(name) for name in path.parts[1:]) or not path.name:
                raise ValueError("Invalid path")
            output = path not in (self.vault, self.telegram)
            try:
                with directory(path, output=output, synchronized=path == self.target):
                    if path == self.target and any(
                        (path / name).exists() for name in (".stfolder", ".obsidian")
                    ):
                        try:
                            journal = json.loads(
                                read_file(self.report, Path("journal.json"))
                            )
                        except FileNotFoundError:
                            raise ValueError("No transfer journal") from None
                        if journal.get("target") != str(path) or not journal.get(
                            "transfer"
                        ):
                            raise ValueError("Unregistered sync folder")
            except FileNotFoundError:
                if not output:
                    raise
                with directory(path.parent, output=True):
                    pass


def read_file(root: Path, relative: Path) -> bytes:
    if relative.is_absolute() or ".." in relative.parts or not relative.name:
        raise ValueError("Invalid relative path")
    path = root / relative.parent
    with directory(path) as folder:
        info = os.stat(relative.name, dir_fd=folder, follow_symlinks=False)
        if redirected(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("Unsafe file")
        fd = os.open(
            relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder
        )
        with os.fdopen(fd, "rb") as file:
            if not os.path.samestat(info, os.fstat(fd)):
                raise OSError("Changed file")
            raw = file.read()
            with directory(path) as current:
                after = os.stat(relative.name, dir_fd=current, follow_symlinks=False)
                if (
                    not os.path.samestat(info, after)
                    or info.st_ctime_ns != after.st_ctime_ns
                    or info.st_size != len(raw)
                ):
                    raise OSError("Unstable file")
            return raw


def pause_file(
    report: Path, folder: int, name: str, fingerprint: str, *, stop: bool
) -> None:
    from second_brain.undo import remove_note
    from second_brain.vault import store_audio

    expected = json.dumps({"plan": fingerprint, "operation": name}).encode()
    if stop:
        store_audio(folder, name, expected)
    elif name in os.listdir(folder):
        remove_note(report, Path(name), expected, f".{uuid4().hex}.tmp")


def write_json(folder: int, name: str, report: dict[str, Any]) -> None:
    temp = uuid4().hex
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(report, file, ensure_ascii=False, indent=2)
            file.flush()
            os.fsync(fd)
        os.replace(temp, name, src_dir_fd=folder, dst_dir_fd=folder)
    except BaseException:
        os.unlink(temp, dir_fd=folder)
        raise
    os.fsync(folder)
