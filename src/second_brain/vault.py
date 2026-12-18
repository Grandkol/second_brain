import os
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO
from uuid import UUID, uuid4


class AmbiguousNote(Exception):
    def __init__(self, note_id: UUID) -> None:
        self.note_id = note_id


def save_note(
    vault: Path,
    date: datetime,
    text: str,
    note_id: UUID | None = None,
    *,
    resume: bool = False,
) -> str:
    created = date.astimezone(UTC)
    note_id = note_id or uuid4()
    name = f"{created:%Y%m%d-%H%M%S}-{note_id}.md"
    content = f"---\nid: {note_id}\ncreated: {created.isoformat()}\nsource: telegram\n---\n{text}"
    with _inbox(vault) as (root, inbox):
        if resume and _published(root, inbox, name, note_id, content.encode()):
            os.fsync(inbox)
            return name
        # An unnamed inode cannot be synced before its contents are complete.
        fd = os.open(".", os.O_WRONLY | os.O_TMPFILE, 0o600, dir_fd=inbox)
        with os.fdopen(fd, "w", encoding="utf-8") as note:
            note.write(content)
            note.flush()
            os.fsync(fd)
            source = f"/proc/self/fd/{fd}"
            try:
                os.link(source, name, dst_dir_fd=inbox)
            except FileExistsError:
                # The same operation may be retried. Never replace either version.
                os.link(source, f".{name}.conflict", dst_dir_fd=inbox)
                os.fsync(inbox)
                raise
        os.fsync(inbox)
    return name


def _published(
    root: int, inbox: int, name: str, note_id: UUID, expected: bytes
) -> bool:
    # Only the original document in Inbox can complete an interrupted write.
    found = False
    marker = str(note_id).encode()

    def inspect(directory: int) -> None:
        nonlocal found
        for entry in os.listdir(directory):
            info = os.stat(entry, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode) or entry == f".{name}.conflict":
                raise AmbiguousNote(note_id)
            if stat.S_ISDIR(info.st_mode):
                with _directory(entry, directory) as child:
                    inspect(child)
                continue
            if not entry.lower().endswith(".md"):
                continue
            if not stat.S_ISREG(info.st_mode):
                raise AmbiguousNote(note_id)
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(entry, flags, dir_fd=directory)
            with os.fdopen(fd, "rb") as note:
                if not os.path.samestat(info, os.fstat(fd)):
                    raise AmbiguousNote(note_id)
                if entry == name and os.path.samestat(
                    os.fstat(directory), os.fstat(inbox)
                ):
                    if note.read(len(expected) + 1) != expected:
                        raise AmbiguousNote(note_id)
                    found = True
                elif _contains_uuid(note, marker):
                    raise AmbiguousNote(note_id)

    inspect(root)
    return found


def _contains_uuid(note: BinaryIO, marker: bytes) -> bool:
    # Treat even a reference as ambiguous. Edits may invalidate the YAML header.
    tail = b""
    while chunk := note.read(65536):
        data = tail + chunk.lower()
        if marker in data:
            return True
        tail = data[-len(marker) :]
    return False


@contextmanager
def _inbox(vault: Path) -> Iterator[tuple[int, int]]:
    if not vault.is_absolute() or len(vault.parts) < 2 or ".." in vault.parts:
        raise OSError("Unsafe Vault path")
    with ExitStack() as stack:
        root = stack.enter_context(_directory(vault.anchor))
        for component in vault.parts[1:]:
            root = stack.enter_context(_directory(component, root))
        try:
            os.mkdir("Inbox", 0o700, dir_fd=root)
        except FileExistsError:
            pass
        with _directory("Inbox", root) as inbox:
            os.fsync(root)
            yield root, inbox


@contextmanager
def _directory(path: str, parent: int | None = None) -> Iterator[int]:
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)
