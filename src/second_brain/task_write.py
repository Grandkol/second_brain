import ctypes
import json
import os
import re
import stat
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from second_brain.tasks import InvalidTask, Task, parse_task
from second_brain.vault import conflicts, document_directory, read_document
from second_brain.versions import preserve


def changed(task: Task, changes: dict[str, object]) -> Task:
    try:
        raw = patch_header(task.raw, changes)
        updated = parse_task(task.path, raw)
        if (
            updated.properties != {**task.properties, **changes}
            or updated.text != task.text
        ):
            raise InvalidTask("Unexpected changes")
        return updated
    except (
        ValueError,
        TypeError,
        KeyError,
        YAMLError,
        OverflowError,
        RecursionError,
    ) as error:
        raise InvalidTask("Invalid update") from error


def patch_header(
    document: bytes, changes: dict[str, object], *, keep_comments: bool = False
) -> bytes:
    # Patch only the value ranges reported by YAML. Keep the original encoding,
    # newlines, comments, unknown properties and body, including trailing spaces.
    prefix, newline, rest = document.decode().partition("\n")
    if prefix.endswith("\r"):
        prefix, newline = prefix[:-1], "\r\n"
    header, separator, body = rest.partition(newline + "---" + newline)
    tree = YAML(typ="safe").compose(header)
    if not separator or tree.flow_style:
        raise InvalidTask("Unsupported header")
    pending = {
        key: json.dumps(value, ensure_ascii=False) for key, value in changes.items()
    }
    for key, value in reversed(tree.value):
        if key.value not in pending:
            continue
        start = value.start_mark.index
        end = value.end_mark.index
        if start <= key.end_mark.index or value.anchor:
            raise InvalidTask("Ambiguous YAML")
        while end > start and header[end - 1].isspace():
            end -= 1
        replacement = pending.pop(key.value)
        if keep_comments and value.id == "sequence":
            # Comments between items belong to the sequence range, even
            # those following its final scalar. Exclude quoted tag text.
            cursor = start
            comments = []
            for item in value.value:
                stop = item.start_mark.index
                if stop < cursor or item.anchor:
                    raise InvalidTask("Ambiguous YAML")
                comments.extend(re.findall(r"(?<!\S)#[^\r\n]*", header[cursor:stop]))
                cursor = item.end_mark.index
            comments.extend(re.findall(r"(?<!\S)#[^\r\n]*", header[cursor:end]))
            for comment in comments:
                replacement += newline + " " * value.start_mark.column + comment
        header = header[:start] + replacement + header[end:]
    for name, encoded in pending.items():
        header += f"{newline}{name}: {encoded}"
    raw = (prefix + newline + header + separator + body).encode()
    return raw


def atomic_rename(
    directory: int, left: str, right: str, *, exchange: bool = False
) -> None:
    # Linux RENAME_EXCHANGE (2) retains the displaced inode. RENAME_NOREPLACE
    # (1) leaves an occupied staging name untouched.
    libc = ctypes.CDLL(None, use_errno=True)
    if not hasattr(libc, "renameat2") or libc.renameat2(
        directory,
        os.fsencode(left),
        directory,
        os.fsencode(right),
        2 if exchange else 1,
    ):
        raise OSError(ctypes.get_errno(), "Atomic exchange unavailable")


def matches(directory: int, name: str, expected: bytes, fd: int | None = None) -> bool:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as stream:
            info = os.fstat(stream.fileno())
            return (
                stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1
                and (fd is None or os.path.sameopenfile(stream.fileno(), fd))
                and stream.read() == expected
            )
    except OSError:
        return False


def replace_document(
    vault: Path,
    path: Path,
    expected: bytes | None,
    updated: bytes,
    *,
    authorize: Callable[[], bool] | None = None,
) -> None:
    with document_directory(vault, path) as directory:
        name = path.name
        fd = os.open(".", os.O_WRONLY | os.O_TMPFILE, 0o600, dir_fd=directory)
        with os.fdopen(fd, "wb") as stream:
            stream.write(updated)
            stream.flush()
            os.fsync(fd)
            if expected is None:
                if authorize is not None and not authorize():
                    raise OSError("Document no longer authorized")
                with document_directory(vault, path) as current:
                    if not os.path.sameopenfile(directory, current):
                        raise OSError("Document directory changed")
                os.link(f"/proc/self/fd/{fd}", name, dst_dir_fd=directory)
                os.fsync(directory)
                return
            temporary = f".{uuid4().hex}.tmp"
            os.link(f"/proc/self/fd/{fd}", temporary, dst_dir_fd=directory)
            try:
                if authorize is not None and not authorize():
                    raise OSError("Document no longer authorized")
                with document_directory(vault, path) as current:
                    if (
                        not os.path.sameopenfile(directory, current)
                        or not os.stat(
                            name, dir_fd=directory, follow_symlinks=False
                        ).st_mode
                        & 0o222
                        or not os.access(
                            name, os.W_OK, dir_fd=directory, follow_symlinks=False
                        )
                        or read_document(vault, path) != expected
                    ):
                        raise OSError("Document changed")
                if name.casefold() in conflicts(os.listdir(directory)):
                    raise OSError("Unresolved sync conflict")
                preserve(vault, path, expected)
                atomic_rename(directory, temporary, name, exchange=True)
            except BaseException:
                os.unlink(temporary, dir_fd=directory)
                raise
            if not matches(directory, temporary, expected):
                # If yet another editor won, retain its version and the displaced
                # document. Never unlink the unknown contents of either path.
                if matches(directory, name, updated, fd):
                    atomic_rename(directory, temporary, name, exchange=True)
                    if matches(directory, temporary, updated, fd):
                        os.unlink(temporary, dir_fd=directory)
                os.fsync(directory)
                raise OSError("Concurrent editor")
            os.unlink(temporary, dir_fd=directory)
            os.fsync(directory)


def property_blocks(task: Task) -> tuple[str, dict[str, str]]:
    """Keep the original YAML of each property, including inline comments."""
    prefix, header = task.raw.decode().replace("\r\n", "\n").split("\n", 1)
    header = header.split("\n---\n", 1)[0] + "\n"
    tree = YAML(typ="safe").compose(header)
    if tree.flow_style or any(
        key.start_mark.column or value.anchor for key, value in tree.value
    ):
        raise InvalidTask("Ambiguous header")
    starts = [key.start_mark.index for key, _ in tree.value] + [len(header)]
    blocks = {
        key.value: header[starts[i] : starts[i + 1]]
        for i, (key, _) in enumerate(tree.value)
    }
    if blocks.keys() != task.properties.keys():
        raise InvalidTask("Unsupported keys")
    return prefix + "\n" + header[: starts[0]], blocks


def combine(incoming: Task, server: Task, fields: set[str], text: str) -> Task:
    if not fields and text == incoming.text:
        return incoming
    try:
        prefix, blocks = property_blocks(incoming)
        _, source = property_blocks(server)
        expected = incoming.properties.copy()
        for name in sorted(fields):
            if name in source:
                blocks[name] = source[name]
                expected[name] = server.properties[name]
            else:
                blocks.pop(name, None)
                expected.pop(name, None)
        document = prefix + "".join(blocks.values()) + "---\n" + text
        if incoming.raw.split(b"\n", 1)[0].endswith(b"\r"):
            document = document.replace("\n", "\r\n")
        result = parse_task(incoming.path, document.encode())
        if result.properties != expected or result.text != text:
            raise InvalidTask("Unexpected changes")
        return result
    except (
        ValueError,
        TypeError,
        KeyError,
        YAMLError,
        OverflowError,
        RecursionError,
    ) as error:
        raise InvalidTask("Invalid merge") from error
