import os
from pathlib import Path
from uuid import uuid4

from second_brain.vault import document_directory, read_document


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
