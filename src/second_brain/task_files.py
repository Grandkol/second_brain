import os
from collections import Counter
from pathlib import Path
from typing import NamedTuple
from uuid import UUID

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from second_brain.tasks import Task, parse_task
from second_brain.vault import read_document

DIGEST_PATH = Path("Сводки/Задачи.md")


class Document(NamedTuple):
    path: Path
    raw: bytes
    task: Task | None
    identifier: UUID | None = None
    problem: str = ""


def inspect(path: Path, raw: bytes) -> Document | None:
    identifier = None
    try:
        text = raw.decode("utf-8-sig").replace("\r\n", "\n")
        if not text.startswith("---\n"):
            return None
        header, body = text[4:].split("\n---\n", 1)
        fields = YAML(typ="safe").load(header)
        if not isinstance(fields, dict) or fields.get("type") != "task":
            return None
        if "id" in fields:
            identifier = UUID(str(fields["id"]))
        if ".sync-conflict-" in path.name.lower():
            return Document(path, raw, None, identifier, "конфликтная копия")
        if not body.strip():
            raise ValueError("Empty task")
        if not identifier:
            return Document(path, raw, None)
        return Document(path, raw, parse_task(path, raw), identifier)
    except (ValueError, TypeError, KeyError, OverflowError, YAMLError, RecursionError):
        return Document(path, raw, None, identifier, "повреждены поля задачи")


def documents(vault: Path) -> list[Document]:
    def fail(error: OSError) -> None:
        raise error

    if vault.resolve() != vault:
        raise OSError("Invalid Vault")
    results = []
    for root, folders, names in os.walk(vault, onerror=fail):
        folders[:] = [folder for folder in folders if not folder.startswith(".")]
        for name in names:
            path = (Path(root) / name).relative_to(vault)
            if (
                name.startswith(".")
                or path == DIGEST_PATH
                or path.suffix.lower() != ".md"
            ):
                continue
            if doc := inspect(path, read_document(vault, path)):
                results.append(doc)
    counts = Counter(doc.identifier for doc in results)
    return [
        doc._replace(task=None, problem=doc.problem or "повтор UUID")
        if doc.identifier and counts[doc.identifier] > 1
        else doc
        for doc in results
    ]


def with_id(doc: Document, identifier: UUID) -> Task:
    first, _, rest = doc.raw.partition(b"\n")
    newline = b"\r\n" if first.endswith(b"\r") else b"\n"
    raw = first + b"\n" + f"id: {identifier}".encode() + newline + rest
    updated = inspect(doc.path, raw)
    if not updated or not updated.task:
        raise ValueError("Invalid new task")
    return updated.task
