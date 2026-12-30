import os
from collections import Counter
from pathlib import Path
from typing import NamedTuple
from uuid import UUID

from ruamel.yaml.error import YAMLError

from second_brain.tasks import Task, frontmatter, parse_task
from second_brain.vault import conflicts, read_document

DIGEST_PATH = Path("Сводки/Задачи.md")


class Document(NamedTuple):
    path: Path
    raw: bytes
    task: Task | None
    identifier: UUID | None = None
    problem: str = ""


def inspect(
    path: Path, raw: bytes, counts: Counter[UUID] | None = None
) -> Document | None:
    identifier = None
    try:
        if not raw.removeprefix(b"\xef\xbb\xbf").startswith((b"---\n", b"---\r\n")):
            return None
        fields, body = frontmatter(raw)
        if "id" in fields:
            identifier = UUID(str(fields["id"]))
            if counts is not None:
                counts[identifier] += 1
        if fields.get("type") != "task":
            return None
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
    counts: Counter[UUID] = Counter()
    for root, folders, names in os.walk(vault, onerror=fail):
        folders[:] = [folder for folder in folders if not folder.startswith(".")]
        blocked = conflicts(names)
        for name in names:
            path = (Path(root) / name).relative_to(vault)
            if name.startswith(".") or path.suffix.lower() != ".md":
                continue
            if (
                doc := inspect(path, read_document(vault, path), counts)
            ) and path != DIGEST_PATH:
                if name.casefold() in blocked:
                    doc = doc._replace(task=None, problem="конфликтная копия")
                results.append(doc)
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
