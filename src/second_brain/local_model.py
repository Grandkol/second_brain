"""One local, lazy CPU process per configured encoder."""

import atexit
import json
import subprocess
from functools import cache
from pathlib import Path
from threading import Condition, Timer
from typing import NamedTuple, Self


class Profile(NamedTuple):
    revision: str
    weights: str
    tokenizer: str
    threshold: float
    heading_threshold: float


PROFILES = {
    "e5": Profile(
        "Xenova/multilingual-e5-small@761b726dd34fb83930e26aab4e9ac3899aa1fa78",
        "4d24e2bc01a447951524466ef533e52944bf48509e6552810bcee1a2711cb02c",
        "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39",
        0.80,
        0.80,
    ),
    "minilm": Profile(
        "Xenova/paraphrase-multilingual-MiniLM-L12-v2@2c4055b12046f11709e9df2c122e59ffbdc2f900",
        "d6ea442ff6a891daefed7c83b2f596fc5dc66bf697e4d006236f64f34bbcf4c8",
        "b60b6b43406a48bf3638526314f3d232d97058bc93472ff2de930d43686fa441",
        0.48,
        0.70,
    ),
}


class LocalModel:
    def __init__(self, directory: Path, name: str) -> None:
        self.directory = directory
        self.name = name
        profile = PROFILES.get(name)
        self.key = f"{profile.revision}:int8:mean-v1:240" if profile else "invalid"
        self.threshold = profile.threshold if profile else 1.0
        self.heading_threshold = profile.heading_threshold if profile else 1.0
        self.process: subprocess.Popen[bytes] | None = None
        self.condition = Condition()
        self.waiting = 0
        self.busy = False

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self.process is not None:
            with self.process:
                self.process.kill()
            self.process = None

    def connect(self) -> subprocess.Popen[bytes]:
        if self.process and self.process.poll() is None:
            return self.process
        self.close()
        if not self.directory.is_absolute() or self.name not in PROFILES:
            raise OSError("Invalid local model configuration")
        profile = PROFILES[self.name]
        self.process = subprocess.Popen(
            [
                self.directory / "venv/bin/python",
                "-I",
                "-B",
                Path(__file__).with_name("embedding_worker.py"),
                self.directory / self.name,
                self.name,
                profile.weights,
                profile.tokenizer,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={
                "TOKENIZERS_PARALLELISM": "false",
                "OPENBLAS_NUM_THREADS": "1",
                "HF_HUB_OFFLINE": "1",
            },
        )
        return self.process

    def encode(self, texts: list[str], *, query: bool) -> list[list[float]]:
        with self.condition:
            self.waiting += int(query)
            try:
                self.condition.wait_for(
                    lambda: not self.busy and (query or not self.waiting)
                )
            finally:
                self.waiting -= int(query)
            self.busy = True
        try:
            worker = self.connect()
            assert worker.stdin and worker.stdout
            timeout = Timer(15, worker.kill)
            timeout.start()
            try:
                worker.stdin.write(json.dumps([query, texts]).encode() + b"\n")
                worker.stdin.flush()
                response: list[list[float]] = json.loads(
                    worker.stdout.readline(1_048_576)
                )
                return response
            finally:
                timeout.cancel()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            self.close()
            raise OSError("Local model unavailable") from None
        finally:
            with self.condition:
                self.busy = False
                self.condition.notify_all()


@cache
def local_model(directory: Path, name: str) -> LocalModel:
    model = LocalModel(directory, name)
    atexit.register(model.close)
    return model
