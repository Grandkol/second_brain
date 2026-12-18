import os
from collections.abc import Iterator
from contextlib import contextmanager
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
    with _directory(vault) as root:
        try:
            os.mkdir("Inbox", 0o700, dir_fd=root)
        except FileExistsError:
            pass
        with _directory("Inbox", root) as inbox:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            fd = os.open(name, flags, 0o600, dir_fd=inbox)
            with os.fdopen(fd, "w", encoding="utf-8") as note:
                note.write(content)
                note.flush()
                os.fsync(fd)
    return name


@contextmanager
def _directory(path: Path | str, parent: int | None = None) -> Iterator[int]:
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)
