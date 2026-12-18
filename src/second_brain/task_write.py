import json
import os
from pathlib import Path
from uuid import uuid4

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from second_brain.tasks import InvalidTask, Task, parse_task
from second_brain.vault import document_directory, read_document


def changed(task: Task, changes: dict[str, object]) -> Task:
    # Patch only the value ranges reported by YAML. Keep the original encoding,
    # newlines, comments, unknown properties and body, including trailing spaces.
    prefix, newline, rest = task.raw.decode().partition("\n")
    if prefix.endswith("\r"):
        prefix, newline = prefix[:-1], "\r\n"
    header, separator, body = rest.partition(newline + "---" + newline)
    try:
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
            header = header[:start] + pending.pop(key.value) + header[end:]
        for name, encoded in pending.items():
            header += f"{newline}{name}: {encoded}"
        raw = (prefix + newline + header + separator + body).encode()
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


def replace_document(
    vault: Path, path: Path, expected: bytes | None, updated: bytes
) -> None:
    with document_directory(vault, path) as directory:
        name = path.name
        fd = os.open(".", os.O_WRONLY | os.O_TMPFILE, 0o600, dir_fd=directory)
        with os.fdopen(fd, "wb") as stream:
            stream.write(updated)
            stream.flush()
            os.fsync(fd)
            if expected is None:
                with document_directory(vault, path) as current:
                    if not os.path.sameopenfile(directory, current):
                        raise OSError("Document directory changed")
                os.link(f"/proc/self/fd/{fd}", name, dst_dir_fd=directory)
                os.fsync(directory)
                return
            temporary = f".{uuid4().hex}.tmp"
            os.link(f"/proc/self/fd/{fd}", temporary, dst_dir_fd=directory)
            try:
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
                os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
            except BaseException:
                os.unlink(temporary, dir_fd=directory)
                raise
            os.fsync(directory)
