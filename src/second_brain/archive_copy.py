"""Resumable, create-only publication of an approved archive."""

import fcntl
import json
import os
import re
from codecs import BOM_UTF8
from collections import defaultdict
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

from ruamel.yaml.error import YAMLError

from second_brain.archive_facts import Facts
from second_brain.archive_inspect import inventory
from second_brain.archive_paths import Layout, directory, read_file, write_json
from second_brain.tasks import frontmatter
from second_brain.vault import private_directory, publish_new


def with_id(raw: bytes, identifier: str) -> bytes:
    text = raw.removeprefix(BOM_UTF8)
    bom = raw[: len(raw) - len(text)]
    first, separator, _ = text.partition(b"\n")
    newline = b"\r\n" if first.endswith(b"\r") else b"\n"
    line = b"id: " + identifier.encode() + newline
    if first.removesuffix(b"\r") == b"---" and separator:
        at = len(first) + 1
        data = bom + text[:at] + line + text[at:]
    else:
        boundary = b"---" + newline
        data = bom + boundary + line + boundary + text
    try:
        if frontmatter(data)[0]["id"] != identifier:
            raise ValueError("Invalid UUID insertion")
    except YAMLError:
        raise ValueError("Unsupported front matter") from None
    return data


def filename(key: str) -> str:
    return sha256(key.encode()).hexdigest() + ".json"


def source_bytes(layout: Layout, op: dict[str, Any]) -> bytes:
    assert layout.vault
    raw = read_file(layout.vault, Path(op["path"]))
    if sha256(raw).hexdigest() != op["version"]:
        raise ValueError("Changed source")
    return raw


def materialize(layout: Layout, op: dict[str, Any]) -> bytes:
    raw = source_bytes(layout, op)
    if op["action"] == "new_id":
        match = re.search(rb"""(?m)^id:[ \t]*['"]?([0-9a-fA-F-]{36})""", raw)
        if not match:
            raise ValueError("Unsupported UUID spelling")
        data = raw[: match.start(1)] + str(op["id"]).encode() + raw[match.end(1) :]
        if frontmatter(data)[0]["id"] != op["id"]:
            raise ValueError("Unsupported UUID location")
        return data
    return with_id(raw, op["id"]) if op["action"] == "add_id" else raw


def planned(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        "vault/" + row["path"]: row
        for row in sorted(
            report["plan"]["entries"], key=lambda r: r["kind"] != "marker"
        )
        if row["source"] == "vault" and row["status"] == "ready"
    }


def initialize(
    layout: Layout, folder: int, report: dict[str, Any], operations: int
) -> dict[str, Any]:
    journal: dict[str, Any] = {
        "target": str(layout.target),
        "approved": report["fingerprint"],
        "keys": [],
    }
    for key, row in planned(report).items():
        op = {**row, "state": "planned"}
        if row["action"] == "add_id":
            op["id"] = str(uuid4())
        journal["keys"].append(key)
        op["result"] = sha256(materialize(layout, op)).hexdigest()
        write_json(operations, filename(key), op)
    write_json(folder, "journal.json", journal)
    return journal


def read_journal(layout: Layout) -> dict[str, Any]:
    journal: dict[str, Any] = json.loads(read_file(layout.report, Path("journal.json")))
    if journal["target"] != str(layout.target):
        raise ValueError("Wrong target")
    return journal


def identity(layout: Layout) -> list[int]:
    with directory(layout.target, output=True) as target:
        info = os.fstat(target)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise OSError("Unsafe target permissions")
        return [info.st_dev, info.st_ino]


def records(
    layout: Layout, report: dict[str, Any], journal: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    rows = planned(report)
    if journal["keys"] != list(rows) or journal["approved"] != report["fingerprint"]:
        raise ValueError("Unapproved plan")
    result = {}
    for key, row in rows.items():
        op = json.loads(read_file(layout.report / "operations", Path(filename(key))))
        for field, value in row.items():
            if field == "id" and row["action"] == "add_id":
                continue
            if op[field] != value:
                raise ValueError("Journal mismatch")
        if op["state"] not in {"planned", "pending", "done"}:
            raise ValueError("Invalid operation")
        result[key] = op
    return result


def check_markers(layout: Layout, path: Path, markers: dict[Path, str]) -> None:
    for folder in path.parents:
        marker = folder / ".private"
        if marker == path:
            continue
        for root in (layout.vault, layout.target):
            if root is None:
                continue
            try:
                current = sha256(read_file(root, marker)).hexdigest()
            except FileNotFoundError:
                current = None
            if current != markers.get(marker):
                raise OSError("Privacy marker changed")


def publish(
    layout: Layout,
    op: dict[str, Any],
    data: bytes,
    journal: dict[str, Any],
    markers: dict[Path, str],
) -> None:
    path = Path(op["target"])
    for folder in reversed(path.parents):
        with private_directory(layout.target / folder):
            pass
    with directory(layout.target / path.parent, output=True) as fd:

        def authorize() -> None:
            with directory(layout.target / path.parent, output=True) as current:
                if not os.path.sameopenfile(fd, current):
                    raise OSError("Destination moved")
            if identity(layout) != journal["identity"]:
                raise OSError("Replaced target")
            try:
                check_markers(layout, path, markers)
                source_bytes(layout, op)
            except ValueError:
                raise OSError("Source changed during publication") from None

        publish_new(fd, path.name, data, authorize)


class WorkingConflict(ValueError):
    """The owner needs to reconcile the working copy."""


def verify_files(
    layout: Layout,
    report: dict[str, Any],
    ops: dict[str, dict[str, Any]],
    *,
    complete: bool,
) -> None:
    facts = Facts()
    rows = inventory(layout.target, [], facts)
    expected = {op["target"]: op for op in ops.values()}
    paths = [r.path for r in rows]
    found = set(paths)
    current = {row.path: row for row in rows}
    by_id: dict[str, list[str]] = defaultdict(list)
    for entry in rows:
        if entry.id:
            by_id[entry.id].append(entry.path)
    conflicts = []
    for path, op in expected.items():
        row = current.get(path)
        if row is None:
            if not complete and op["state"] != "done":
                continue
        elif (
            op["state"] != "planned"
            and row.version == op["result"]
            and row.id == op["id"]
            and row.status == "ready"
            and row.private == op["private"]
        ):
            continue
        conflicts.append(
            {"path": path, "occupied": row is not None, "matches": by_id[op["id"]]}
        )
    extra = sorted(found - expected.keys())
    if conflicts or extra:
        report["working"] = {"conflicts": conflicts, "extra": extra}
        raise WorkingConflict
    if not complete:
        return
    links = {
        (r["path"], r["address"]): r["targets"] for r in facts.links(paths, set(paths))
    }
    changed = [
        {**r, "now": links.get((r["path"], r["address"]), [])}
        for r in report["links"]
        if r["path"] in found and links.get((r["path"], r["address"])) != r["targets"]
    ]
    report["working"] = {"verified": len(rows), "links_changed": changed}


def prepare(layout: Layout, folder: int, report: dict[str, Any], action: str) -> None:
    with directory(layout.target.parent, output=True) as parent:
        fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
        exists = "journal.json" in os.listdir(folder)
        if not exists and (
            action != "prepare" or layout.target.name in os.listdir(parent)
        ):
            raise ValueError("Missing journal or occupied target")
        with private_directory(layout.report / "operations") as operations:
            journal = (
                read_journal(layout)
                if exists
                else initialize(layout, folder, report, operations)
            )
            ops = records(layout, report, journal)
            if "identity" not in journal and action != "verify":
                with private_directory(layout.target) as target:
                    if os.listdir(target):
                        raise ValueError("Occupied target")
                    journal["identity"] = identity(layout)
                    write_json(folder, "journal.json", journal)
            if identity(layout) != journal["identity"]:
                raise ValueError("Replaced target")
            verify_files(layout, report, ops, complete=action == "verify")
            if action == "verify":
                return
            markers = {
                Path(op["target"]): op["result"]
                for op in ops.values()
                if op["kind"] == "marker"
            }
            for key, op in ops.items():
                if "stop.json" in os.listdir(folder):
                    raise ValueError("Stopped")
                if op["state"] == "done":
                    continue
                name = filename(key)
                path = Path(op["target"])
                data = materialize(layout, op)
                if sha256(data).hexdigest() != op["result"]:
                    raise ValueError("Changed operation")
                try:
                    current = read_file(layout.target, path)
                except FileNotFoundError:
                    op["state"] = "pending"
                    write_json(operations, name, op)
                    publish(layout, op, data, journal, markers)
                    current = read_file(layout.target, path)
                if op["state"] != "pending" or current != data:
                    raise ValueError("Changed destination")
                op["state"] = "done"
                write_json(operations, name, op)
            verify_files(layout, report, ops, complete=True)
