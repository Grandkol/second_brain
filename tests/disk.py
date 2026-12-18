import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch


@contextmanager
def fail_directory_sync(target: Path, error: BaseException) -> Iterator[None]:
    fsync = os.fsync

    def interrupt(fd: int) -> None:
        if os.path.samestat(os.fstat(fd), target.stat()):
            raise error
        fsync(fd)

    with patch("os.fsync", interrupt):
        yield
