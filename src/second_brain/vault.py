import os
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from typing import BinaryIO, Literal
from uuid import UUID, uuid4

from ruamel.yaml import YAML

type DocumentKind = Literal["note", "task"]


class WriteFailure(Exception):
    def __init__(self, error: OSError) -> None:
        self.error = error


class AmbiguousNote(Exception):
    def __init__(self, note_id: UUID) -> None:
        self.note_id = note_id


def conflicts(names: list[str]) -> set[str]:
    """Quarantine both names even when an editor changed or removed the UUID."""
    blocked: set[str] = set()
    for name in names:
        key = name.casefold()
        if ".sync-conflict-" in key and key.endswith(".md"):
            blocked.update((key, key.split(".sync-conflict-", 1)[0] + ".md"))
    return blocked


def walk_active(vault: Path) -> Iterator[tuple[Path, list[str], list[str]]]:
    """Exclude source history and Syncthing copies from active records. Path.walk lists symlinks as files."""

    def fail(error: OSError) -> None:
        raise error

    for root, dirs, files in vault.walk(on_error=fail):
        if root == vault and ".stversions" in dirs:
            dirs.remove(".stversions")
        if root == vault / "09 Архив" and "Версии" in dirs:
            dirs.remove("Версии")
        yield root, dirs, files


def task_markdown(properties: dict[str, object], text: str) -> str:
    yaml = YAML(typ="safe")
    yaml.default_flow_style = False
    yaml.allow_unicode = True
    yaml.indent(mapping=2, sequence=4, offset=2)
    header = StringIO()
    yaml.dump(properties, header)
    return f"---\n{header.getvalue()}---\n{text}"


def note_markdown(
    note_id: UUID, created: datetime, text: str, private: bool = False
) -> str:
    created = created.astimezone(UTC)
    marker = "private: true\n" if private else ""
    return f"---\nid: {note_id}\ncreated: {created.isoformat()}\nsource: telegram\n{marker}---\n{text}"


def save_document(
    vault: Path,
    date: datetime,
    text: str,
    note_id: UUID | None = None,
    *,
    kind: DocumentKind = "note",
    resume: bool = False,
    properties: dict[str, object] | None = None,
) -> tuple[str, bytes]:
    created = date.astimezone(UTC)
    note_id = note_id or uuid4()
    name = f"{created:%Y%m%d-%H%M%S}-{note_id}.md"
    if kind == "task":
        content = task_markdown(
            {
                "id": str(note_id),
                "created": created.isoformat(),
                "source": "telegram",
                "type": "task",
                "status": "active",
                **(properties or {}),
            },
            text,
        )
    elif properties and (
        "original_message" in properties or properties.get("source") == "chat"
    ):
        content = task_markdown(
            {
                "id": str(note_id),
                "created": created.isoformat(),
                "source": "telegram",
                **properties,
            },
            text,
        )
    else:
        content = note_markdown(
            note_id, created, text, (properties or {}).get("private") is True
        )
    try:
        _write(vault, name, note_id, content, resume)
        raw = content.encode()
        if read_document(vault, Path("Inbox") / name) != raw:
            raise AmbiguousNote(note_id)
    except OSError as error:
        raise WriteFailure(error) from error
    return name, raw


def _write(vault: Path, name: str, note_id: UUID, content: str, resume: bool) -> None:
    with _inbox(vault, create=True) as (root, inbox):

        def confirm_existing() -> bool:
            if not _published(root, inbox, name, note_id, content.encode()):
                return False
            os.fsync(inbox)
            _verify_inbox(vault, root, inbox)
            return True

        if resume and confirm_existing():
            return
        # An unnamed inode cannot be synced before its contents are complete.
        fd = os.open(".", os.O_WRONLY | os.O_TMPFILE, 0o600, dir_fd=inbox)
        with os.fdopen(fd, "w", encoding="utf-8") as note:
            note.write(content)
            note.flush()
            os.fsync(fd)
            try:
                _publish(vault, root, inbox, fd, name)
            except FileExistsError:
                # A lost database session can let another writer finish first.
                with suppress(AmbiguousNote):
                    if confirm_existing():
                        return
                # Preserve both versions when the collision is ambiguous.
                _publish(vault, root, inbox, fd, f".{name}.conflict")
                raise


def _verify_inbox(vault: Path, root: int, inbox: int) -> None:
    with _inbox(vault, create=False) as (current_root, current_inbox):
        if not os.path.sameopenfile(root, current_root) or not os.path.sameopenfile(
            inbox, current_inbox
        ):
            raise OSError("Vault directory changed")


def _publish(vault: Path, root: int, inbox: int, fd: int, name: str) -> None:
    _link_verified(inbox, fd, name, lambda: _verify_inbox(vault, root, inbox))


def _link_verified(
    directory: int, fd: int, name: str, verify: Callable[[], None]
) -> None:
    verify()
    os.link(f"/proc/self/fd/{fd}", name, dst_dir_fd=directory)
    try:
        os.fsync(directory)
    finally:
        try:
            verify()
        except OSError:
            # Remove only our link if the open directory left the Vault.
            entry = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if os.path.samestat(entry, os.fstat(fd)):
                os.unlink(name, dir_fd=directory)
                os.fsync(directory)
            raise
    if not os.path.samestat(
        os.stat(name, dir_fd=directory, follow_symlinks=False), os.fstat(fd)
    ):
        raise OSError("Published file changed")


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
def _inbox(vault: Path, *, create: bool) -> Iterator[tuple[int, int]]:
    if not vault.is_absolute() or len(vault.parts) < 2 or ".." in vault.parts:
        raise OSError("Unsafe Vault path")
    with ExitStack() as stack:
        root = stack.enter_context(_directory(vault.anchor))
        for component in vault.parts[1:]:
            root = stack.enter_context(_directory(component, root))
        if create:
            try:
                os.mkdir("Inbox", 0o700, dir_fd=root)
            except FileExistsError:
                pass
            os.fsync(root)
        with _directory("Inbox", root) as inbox:
            yield root, inbox


@contextmanager
def _directory(path: str, parent: int | None = None) -> Iterator[int]:
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def document_directory(vault: Path, relative: Path) -> Iterator[int]:
    if (
        not vault.is_absolute()
        or len(vault.parts) < 2
        or ".." in vault.parts
        or relative.is_absolute()
        or ".." in relative.parts
        or relative.suffix.lower() != ".md"
    ):
        raise OSError("Unsafe document path")
    with ExitStack() as stack:
        directory = stack.enter_context(_directory(vault.anchor))
        for component in (vault / relative.parent).parts[1:]:
            directory = stack.enter_context(_directory(component, directory))
        yield directory


def read_document(vault: Path, relative: Path) -> bytes:
    with document_directory(vault, relative) as directory:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(relative.name, flags, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("Invalid document")
            data = stream.read()
            with document_directory(vault, relative) as current:
                after = os.stat(relative.name, dir_fd=current, follow_symlinks=False)
                if (
                    not os.path.samestat(info, after)
                    or info.st_ctime_ns != after.st_ctime_ns
                    or info.st_size != len(data)
                ):
                    raise OSError("Document changed")
            return data


@contextmanager
def private_directory(path: Path) -> Iterator[int]:
    if not path.is_absolute() or len(path.parts) < 3 or ".." in path.parts:
        raise OSError("Unsafe audio path")
    with ExitStack() as stack:
        parent = stack.enter_context(_directory(path.anchor))
        for component in path.parts[1:-1]:
            parent = stack.enter_context(_directory(component, parent))
        with suppress(FileExistsError):
            os.mkdir(path.name, 0o700, dir_fd=parent)
        os.fsync(parent)
        with _directory(path.name, parent) as folder:
            info = os.fstat(folder)
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise OSError("Unsafe audio permissions")
            yield folder


def read_audio(folder: int, name: str) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("Unsafe audio file")
        return stream.read()


def store_audio(folder: int, name: str, data: bytes) -> bool:
    fd = os.open(".", os.O_WRONLY | os.O_TMPFILE, 0o600, dir_fd=folder)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(fd)
        try:
            os.link(f"/proc/self/fd/{fd}", name, dst_dir_fd=folder)
            created = True
        except FileExistsError:
            created = False
            if read_audio(folder, name) != data:
                raise OSError("Conflicting audio file") from None
        os.fsync(folder)
        return created


def attach_audio(
    vault: Path, spool: Path | None, identifier: UUID
) -> tuple[Path, bytes | None]:
    name = identifier.hex + ".ogg"
    if spool is None:
        raise WriteFailure(OSError("Missing voice configuration"))
    try:
        with private_directory(spool) as folder:
            data = read_audio(folder, name)
        with private_directory(vault / "Голос") as target:
            store_audio(target, ".private", b"")
            created = store_audio(target, name, data)
            with private_directory(vault / "Голос") as current:
                if (
                    not os.path.sameopenfile(target, current)
                    or read_audio(current, name) != data
                ):
                    raise OSError("Audio directory changed")
        return Path("Голос") / name, data if created else None
    except OSError as error:
        raise WriteFailure(error) from error


@contextmanager
def publication_directory(
    vault: Path, folder: Path, *, create: bool = False
) -> Iterator[int]:
    if folder.is_absolute() or ".." in folder.parts or not folder.parts:
        raise OSError("Unsafe publication path")
    with ExitStack() as stack:
        parent = stack.enter_context(document_directory(vault, Path("root.md")))
        for component in folder.parts:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(component, 0o700, dir_fd=parent)
                os.fsync(parent)
            parent = stack.enter_context(_directory(component, parent))
        yield parent


def publish_file(vault: Path, path: Path, data: bytes, *, create: bool = True) -> None:
    """Publish complete immutable bytes or verify the same interrupted write."""
    with publication_directory(vault, path.parent, create=create) as directory:

        def verify() -> None:
            with publication_directory(vault, path.parent) as current:
                if not os.path.sameopenfile(directory, current):
                    raise OSError("Publication directory changed")

        verify()
        if create and path.name not in os.listdir(directory):
            publish_new(directory, path.name, data, verify)
        else:
            os.fsync(directory)
        if read_audio(directory, path.name) != data:
            raise OSError("Published content differs")
        verify()


def publish_new(
    directory: int, name: str, data: bytes, verify: Callable[[], None]
) -> None:
    """Link completed bytes at an unoccupied name in a verified open directory."""
    if not name or Path(name).name != name or name == "..":
        raise ValueError("Invalid publication name")
    fd = os.open(".", os.O_TMPFILE | os.O_WRONLY, 0o600, dir_fd=directory)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(fd)
        _link_verified(directory, fd, name, verify)
