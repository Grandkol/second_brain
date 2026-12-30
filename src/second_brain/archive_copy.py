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
from second_brain.archive_telegram import Export, encode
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
    root = layout.telegram if op["source"] == "telegram" else layout.vault
    assert root
    raw = read_file(root, Path(op["path"]))
    if sha256(raw).hexdigest() != op["version"]:
        raise ValueError("Changed source")
    return raw


def materialize(layout: Layout, op: dict[str, Any], export: Export | None) -> bytes:
    if op["action"] == "protect":
        return b""
    if op["kind"] == "message":
        assert export
        return export.render(op)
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
    rows: dict[str, dict[str, Any]] = {}
    for row in sorted(report["plan"]["entries"], key=lambda r: r["kind"] != "marker"):
        if row["status"] != "ready":
            continue
        key = row["source"] + "/" + row["path"]
        for item in row["attachments"]:
            if marker := item.get("marker"):
                rows[key + "/.private"] = {
                    "source": "telegram",
                    "target": marker,
                    "kind": "marker",
                    "action": "protect",
                    "private": True,
                    "id": "",
                }
            if "version" in item:
                rows[key + "/" + item["field"]] = {
                    **item,
                    "source": "telegram",
                    "kind": "attachment",
                    "action": "copy",
                    "id": "",
                }
        rows[key] = row
    return rows


def scope(report: dict[str, Any]) -> str:
    plan = report["plan"]
    fixed = {
        "roots": {k: v for k, v in plan["roots"].items() if k != "telegram"},
        "directories": plan["directories"],
        "vault": [r for r in plan["entries"] if r["source"] == "vault"],
        "account": plan["telegram"].get("id"),
        "markers": plan["telegram"].get("markers"),
    }
    return sha256(encode(fixed)).hexdigest()


def initialize(
    layout: Layout,
    folder: int,
    report: dict[str, Any],
    operations: int,
    export: Export | None,
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rows = planned(report)
    existing = set()
    if previous:
        existing = set(previous["keys"])
        if previous["scope"] != scope(report) or not existing <= rows.keys():
            raise ValueError("Changed scope")
        for key in existing:
            operation(layout, key, rows[key])
    journal: dict[str, Any] = {
        **(previous or {}),
        "scope": scope(report),
        "target": str(layout.target),
        "approved": report["fingerprint"],
        "keys": list(rows),
    }
    for key, row in rows.items():
        if key in existing:
            continue
        op = {**row, "state": "planned"}
        if row["action"] in {"add_id", "message"}:
            op["id"] = str(uuid4())
        op["result"] = sha256(materialize(layout, op, export)).hexdigest()
        write_json(operations, filename(key), op)
    write_json(folder, "journal.json", journal)
    return journal


def read_journal(layout: Layout) -> dict[str, Any]:
    journal: dict[str, Any] = json.loads(read_file(layout.report, Path("journal.json")))
    if journal["target"] != str(layout.target):
        raise ValueError("Wrong target")
    return journal


def identity(layout: Layout, *, synchronized: bool = False) -> list[int]:
    with directory(layout.target, output=True, synchronized=synchronized) as target:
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
    return {key: operation(layout, key, row) for key, row in rows.items()}


def operation(layout: Layout, key: str, row: dict[str, Any]) -> dict[str, Any]:
    op: dict[str, Any] = json.loads(
        read_file(layout.report / "operations", Path(filename(key)))
    )
    for field, value in row.items():
        if field == "id" and row["action"] in {"add_id", "message"}:
            continue
        if op[field] != value:
            raise ValueError("Journal mismatch")
    if op["state"] not in {"planned", "pending", "done"}:
        raise ValueError("Invalid operation")
    return op


def saved_summary(layout: Layout, folder: int, report: dict[str, Any]) -> None:
    if not layout.telegram:
        return
    journal = read_journal(layout) if "journal.json" in os.listdir(folder) else None
    known = set(journal["keys"]) if journal else set()
    rows = planned(report)
    counts = {
        "new": sum(rows[k]["kind"] == "message" for k in rows.keys() - known),
        "written": 0,
        "unchanged": 0,
        "missing": 0,
        "moved": 0,
        "changed": 0,
        "pending": 0,
        "source_changed": 0,
    }
    counts["missing_journal"] = not journal and (
        layout.target.exists() or "operations" in os.listdir(folder)
    )
    report["saved"] = counts
    if not journal or "identity" not in journal:
        return
    if identity(layout, synchronized="transfer" in journal) != journal["identity"]:
        raise ValueError("Replaced target")
    current = {row.path: row for row in inventory(layout.target, [], Facts())}
    ids = {row.id for row in current.values() if row.id}
    for key in known:
        if not key.startswith("telegram/") or key.count("/") != 1:
            continue
        op = operation(layout, key, {})
        row = rows.get(key)
        if (
            not row
            or op["version"] != row["version"]
            or op["attachments"] != row["attachments"]
        ):
            counts["source_changed"] += 1
        found = current.get(op["target"])
        if op["state"] != "done":
            counts["pending"] += 1
        elif not found:
            counts["moved" if op["id"] in ids else "missing"] += 1
        elif (
            found.version == op["result"]
            and found.private == op["private"]
            and found.status == "ready"
        ):
            counts["unchanged"] += 1
        else:
            counts["changed"] += 1


def check_markers(
    layout: Layout, path: Path, markers: dict[Path, dict[str, Any]]
) -> None:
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
            planned_marker = markers.get(marker)
            if (
                root == layout.vault
                and planned_marker
                and planned_marker["source"] != "vault"
            ):
                planned_marker = None
            if current != (planned_marker["result"] if planned_marker else None):
                raise OSError("Privacy marker changed")


def publish(
    layout: Layout,
    op: dict[str, Any],
    data: bytes,
    journal: dict[str, Any],
    markers: dict[Path, dict[str, Any]],
    export: Export | None,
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
                if op["source"] == "telegram":
                    assert export
                    export.check(op)
                if op["action"] == "protect":
                    return
                if op["kind"] != "message":
                    source_bytes(layout, op)
                else:
                    for item in op["attachments"]:
                        if "version" not in item:
                            continue
                        target = Path(item["target"])
                        check_markers(layout, target, markers)
                        source_bytes(layout, {**item, "source": "telegram"})
                        if (
                            sha256(read_file(layout.target, target)).hexdigest()
                            != item["version"]
                        ):
                            raise ValueError("Changed attachment")
            except ValueError:
                raise OSError("Source changed during publication") from None

        publish_new(fd, path.name, data, authorize)


class WorkingConflict(ValueError):
    """The owner needs to reconcile the working copy."""


def verify_files(
    target: Path,
    report: dict[str, Any],
    ops: dict[str, dict[str, Any]],
    *,
    complete: bool,
    registered: bool = False,
) -> None:
    facts = Facts()
    rows = [
        row
        for row in inventory(target, [], facts)
        if not (
            row.reason == "service"
            and (
                row.path == ".stignore"
                or row.path.startswith((".stfolder/", ".stversions/"))
                or (registered and row.path.startswith(".obsidian/"))
            )
        )
    ]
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
            action != "prepare"
            or layout.target.name in os.listdir(parent)
            or report.get("saved", {}).get("missing_journal")
        ):
            raise ValueError("Missing journal or occupied target")
        with private_directory(layout.report / "operations") as operations:
            export = (
                Export(layout.telegram, report["plan"]["telegram"])
                if layout.telegram
                else None
            )
            journal = (
                read_journal(layout)
                if exists
                else initialize(layout, folder, report, operations, export)
            )
            moved = (
                "transfer" in journal and journal["approved"] != report["fingerprint"]
            )
            if moved:
                keys = list(planned(report))
                if (
                    action != "prepare"
                    or journal["scope"] != scope(report)
                    or set(keys) != set(journal["keys"])
                ):
                    raise ValueError("Reconcile the transferred plan first")
                journal = journal | {"keys": keys, "approved": report["fingerprint"]}
            if (
                exists
                and action == "prepare"
                and journal["approved"] != report["fingerprint"]
            ):
                journal = initialize(
                    layout, folder, report, operations, export, journal
                )
            ops = records(layout, report, journal)
            if "identity" not in journal and action != "verify":
                with private_directory(layout.target) as target:
                    if os.listdir(target):
                        raise ValueError("Occupied target")
                    journal["identity"] = identity(layout)
                    write_json(folder, "journal.json", journal)
            if (
                identity(layout, synchronized="transfer" in journal)
                != journal["identity"]
            ):
                raise ValueError("Replaced target")
            if "transfer" in journal:
                from second_brain.archive_registry import replay

                replay(layout, report, journal, ops)
                if moved:
                    write_json(folder, "journal.json", journal)
                return
            complete = action == "verify" or all(
                op["state"] == "done" for op in ops.values()
            )
            verify_files(layout.target, report, ops, complete=complete)
            if complete:
                return
            markers = {
                Path(op["target"]): op for op in ops.values() if op["kind"] == "marker"
            }
            for key, op in ops.items():
                if "stop.json" in os.listdir(folder):
                    raise ValueError("Stopped")
                if op["state"] == "done":
                    continue
                name = filename(key)
                path = Path(op["target"])
                data = materialize(layout, op, export)
                if sha256(data).hexdigest() != op["result"]:
                    raise ValueError("Changed operation")
                try:
                    current = read_file(layout.target, path)
                except FileNotFoundError:
                    op["state"] = "pending"
                    write_json(operations, name, op)
                    publish(layout, op, data, journal, markers, export)
                    current = read_file(layout.target, path)
                    if op["kind"] == "message":
                        report["saved"]["written"] += 1
                if op["state"] != "pending" or current != data:
                    raise ValueError("Changed destination")
                op["state"] = "done"
                write_json(operations, name, op)
            verify_files(layout.target, report, ops, complete=True)
