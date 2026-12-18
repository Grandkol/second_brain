import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4


def save_note(
    vault: Path, date: datetime, text: str, note_id: UUID | None = None
) -> str:
    created = date.astimezone(UTC)
    note_id = note_id or uuid4()
    name = f"{created:%Y%m%d-%H%M%S}-{note_id}.md"
    content = f"---\nid: {note_id}\ncreated: {created.isoformat()}\nsource: telegram\n---\n{text}"
    with _inbox(vault) as inbox:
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


@contextmanager
def _inbox(vault: Path) -> Iterator[int]:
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
            yield inbox


@contextmanager
def _directory(path: str, parent: int | None = None) -> Iterator[int]:
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)
