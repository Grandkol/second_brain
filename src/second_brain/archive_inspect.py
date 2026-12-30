"""Read-only inventory of a selected archive."""

import json
import os
import stat
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from graphlib import CycleError, TopologicalSorter
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID, uuid5

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from second_brain.archive_facts import Facts, estimate
from second_brain.archive_paths import (
    TEMP,
    Layout,
    canonical,
    directory,
    read_file,
    redirected,
    valid_name,
)
from second_brain.archive_telegram import (
    SAVED,
    encode,
    markers,
    media,
    message_issue,
    positive,
    saved_messages,
)
from second_brain.search_documents import EXCLUDED, TEMPLATES

SERVICE = {
    ".obsidian",
    ".trash",
    ".stversions",
    ".stfolder",
    ".git",
    ".second-brain-chat",
    ".second-brain-merges",
}


@dataclass
class Entry:
    source: str
    path: str
    target: str
    kind: str
    size: int = 0
    version: str = ""
    status: str = "ready"
    reason: str = ""
    action: str = "copy"
    private: bool = False
    index: bool = False
    id: str = ""
    parents: list[str] = field(default_factory=list)
    attachments: list[dict[str, Any]] = field(default_factory=list)

    def skip(self, reason: str, status: str = "review") -> None:
        self.reason = reason
        self.status = status
        self.index = False
        self.action = "skip"


def markdown(entry: Entry, raw: bytes, facts: Facts) -> None:
    try:
        body = raw.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeError:
        entry.skip("encoding")
        return
    if "\x00" in body:
        entry.skip("encoding")
        return
    fields: dict[str, Any] = {}
    if body.startswith("---\n"):
        try:
            header, sep, body = body[3:].partition("\n---\n")
            if any(
                line.strip() and not line.lstrip().startswith("#")
                for line in header.splitlines()
            ):
                fields = YAML(typ="safe").load(header)
            if isinstance(fields, dict) and "id" not in fields:
                # Reject headers that cannot accept one additional top-level line.
                YAML(typ="safe").load("id: check" + header)
            if not sep or not isinstance(fields, dict):
                entry.skip("invalid_yaml")
                return
        except (YAMLError, ValueError, TypeError, OverflowError, RecursionError):
            entry.skip("invalid_yaml")
            return
    entry.private |= (
        fields.get("private", False) is not False or fields.get("type") == "digest"
    )
    if "id" in fields:
        try:
            entry.id = str(UUID(str(fields["id"])))
        except ValueError:
            entry.skip("invalid_id")
            return
    else:
        entry.action = "add_id"
    if not body.strip():
        entry.skip("empty")
        return
    facts.note(entry.path, fields, body)
    entry.index = not any(
        p.startswith(".") or p.casefold() in EXCLUDED | TEMPLATES
        for p in Path(entry.path).parts
    ) and fields.get("type", "note") in (
        "note",
        "task",
        "article",
        "bookmark",
        "project",
        "forward",
        "summary",
    )


def inventory(
    root: Path, folders: list[str], facts: Facts, independent: tuple[str, ...] = ()
) -> list[Entry]:
    entries: list[Entry] = []

    def walk(folder: Path, private: bool = False, problem: str = "") -> None:
        with directory(root / folder) as fd:
            before = os.fstat(fd)
            names = sorted(os.listdir(fd))
            counts = Counter(canonical(name) for name in names)
            if counts[".private"]:
                private = True
                try:
                    if counts[".private"] != 1 or ".private" not in names:
                        raise OSError("Uncertain marker")
                    read_file(root, folder / ".private")
                except OSError:
                    problem = "unsafe_marker"
            conflicts = {
                canonical(name).split(".sync-conflict-")[0]
                + Path(name).suffix.casefold()
                for name in names
                if ".sync-conflict-" in name.casefold()
            }
            for name in names:
                path = folder / name
                key = canonical(name)
                issue = problem
                if not valid_name(name):
                    issue = "invalid_name"
                elif counts[key] > 1:
                    issue = "collision"
                elif key in conflicts or ".sync-conflict-" in key:
                    issue = "conflict"
                elif (
                    key in SERVICE
                    or canonical(str(path)) == "09 архив/версии"
                    or key.startswith(("~", ".syncthing."))
                    or key.endswith(TEMP)
                    or key == ".stignore"
                ):
                    issue = "service"
                kind = (
                    "note"
                    if key.endswith(".md")
                    else "marker"
                    if key == ".private"
                    else "attachment"
                )
                row = Entry("vault", str(path), str(path), kind, private=private)
                try:
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if redirected(info) or info.st_dev != os.fstat(fd).st_dev:
                        raise OSError("Redirection")
                    if stat.S_ISDIR(info.st_mode):
                        folders.append(str(path))
                        if key != ".git":
                            walk(path, private, issue)
                        continue
                    row.size = info.st_size
                    raw = read_file(root, path)
                    row.version = sha256(raw).hexdigest()
                    if issue:
                        row.skip(issue, "excluded" if issue == "service" else "review")
                    elif kind == "note":
                        markdown(row, raw, facts)
                except OSError:
                    row.skip("unavailable")
                entries.append(row)
            with directory(root / folder) as current:
                if (
                    not os.path.sameopenfile(fd, current)
                    or os.fstat(fd).st_ctime_ns != before.st_ctime_ns
                ):
                    raise ValueError("Source directory changed")

    walk(Path())
    ids = Counter(row.id for row in entries if row.id)
    remaining = set(independent)
    for row in entries:
        if ids[row.id] > 1:
            if row.path in remaining and row.status == "ready":
                row.id = str(uuid5(UUID(row.id), row.path + row.version))
                row.action = "new_id"
                remaining.remove(row.path)
            else:
                row.skip("duplicate_id")
    if remaining:
        raise ValueError("Invalid independent copy")
    return entries


def messages(root: Path, chat: dict[str, Any], facts: Facts) -> list[Entry]:
    entries = []
    seen: Counter[int] = Counter()
    groups: dict[str, list[Entry]] = defaultdict(list)
    albums: dict[str, str] = {}
    replies: dict[str, str] = {}
    for i, message in enumerate(chat["messages"]):
        record = message if isinstance(message, dict) else {}
        identifier = record.get("id")
        key = f"{chat['id']}-{identifier}" if positive(identifier) else f"unknown-{i}"
        raw = encode(message)
        row = Entry(
            "telegram",
            key,
            f"{SAVED}/{key}.md",
            "message",
            len(raw),
            sha256(raw).hexdigest(),
            action="message",
            index=True,
        )
        for name in ("album_id", "media_group_id", "grouped_id"):
            if name in record:
                group = record[name]
                if type(group) not in (str, int) or not group or key in albums:
                    row.private = True
                else:
                    albums[key] = str(group)
                    groups[str(group)].append(row)
        if "reply_to_message_id" in record:
            reply = record["reply_to_message_id"]
            if positive(reply):
                replies[key] = f"{chat['id']}-{reply}"
            else:
                row.private = True
        if issue := message_issue(record):
            row.skip(issue, "excluded" if issue == "service" else "review")
        else:
            facts.compare(key, record)
            row.attachments = media(root, record, key)
        if isinstance(identifier, int) and positive(identifier):
            seen[identifier] += 1
            if seen[identifier] > 1:
                row.path += f"-{seen[identifier]}"
        entries.append(row)
    by_target = Counter(row.target for row in entries)
    for row in entries:
        if by_target[row.target] > 1:
            row.skip("duplicate_message")
    ready = {row.path: row for row in entries if row.status == "ready"}
    for key, parent in replies.items():
        if key not in ready:
            continue
        row = ready[key]
        group = groups[albums[parent]] if parent in albums else []
        if parent not in ready or any(part.status != "ready" for part in group):
            row.private = True
        else:
            row.parents = sorted(part.path for part in group) or [parent]
    return entries


def protect_replies(rows: list[Entry]) -> None:
    ready = {r.path: r for r in rows if r.status == "ready"}
    graph = TopologicalSorter({key: row.parents for key, row in ready.items()})
    try:
        graph.prepare()
    except CycleError:
        # Process independent chains, keeping cycles and dependents local.
        pass
    pending = set(ready)
    while graph.is_active():
        for key in graph.get_ready():
            if key in ready:
                row = ready[key]
                row.private |= any(
                    p not in ready or ready[p].private for p in row.parents
                )
                pending.remove(key)
            graph.done(key)
    for key in pending:
        ready[key].private = True
        ready[key].parents = []


def inspect(
    layout: Layout,
    independent: tuple[str, ...] = (),
    *,
    step: str = "inspect",
    account: int | None = None,
) -> dict[str, Any]:
    folders: list[str] = []
    facts = Facts()
    entries = (
        inventory(layout.vault, folders, facts, independent) if layout.vault else []
    )
    telegram: dict[str, Any] = {}
    if layout.telegram:
        selected = saved_messages(layout.telegram, account)
        raw = encode(selected)
        telegram = {
            "id": selected.get("id", account),
            "markers": markers(layout.telegram, Path("result.json")),
            "version": sha256(raw).hexdigest(),
            "size": len(raw),
        }
        by_path = {canonical(r.target): r for r in entries}
        directories = {canonical(name) for name in folders}
        saved = messages(layout.telegram, selected | {"id": telegram["id"]}, facts)
        for row in saved:
            row.private |= bool(telegram["markers"]) or any(
                item.get("markers") for item in row.attachments
            )
            targets = [
                row.target,
                *[m["target"] for m in row.attachments if "target" in m],
            ]
            for target in targets:
                private = False
                path = Path(canonical(target))
                if str(path) in directories:
                    row.skip("collision")
                for part in (path, *path.parents):
                    if existing := by_path.get(str(part)):
                        existing.skip("collision")
                        row.skip("collision")
                    if str(part / ".private") in by_path:
                        private = True
                row.private |= private
                for item in row.attachments:
                    if item.get("target") == target:
                        item["private"] = private
        protect_replies(saved)
        for row in saved:
            for item in row.attachments:
                if row.private and "target" in item and not item["private"]:
                    marker = Path(item["target"]).parent.parent / ".private"
                    item.update(private=True, marker=str(marker))
                    if canonical(str(marker.parent)) in directories:
                        row.skip("collision")
            entries.append(row)
        ready = {r.path for r in saved if r.status == "ready"}
        for row in saved:
            if any(parent not in ready for parent in row.parents):
                row.parents = []
    report: dict[str, Any] = {
        "plan": {
            "telegram": telegram,
            "roots": layout.roots(),
            "entries": [asdict(e) for e in entries],
            "directories": folders,
        },
        "totals": {},
        "formats": {},
        "bytes": {},
    }
    for source in ("vault", "telegram"):
        if source not in layout.roots():
            continue
        rows = [r for r in entries if r.source == source]
        report["totals"][source] = {
            status: sum(r.status == status for r in rows)
            for status in ("ready", "excluded", "review")
        }
        report["formats"][source] = dict(
            Counter(Path(r.path).suffix.casefold() for r in rows)
        )
        report["bytes"][source] = sum(r.size for r in rows)
    attachments = [item for row in entries for item in row.attachments]
    report["attachments"] = {
        "available": sum("version" in item for item in attachments)
        + sum(r.kind == "attachment" and r.status == "ready" for r in entries),
        "warnings": sum("warning" in item for item in attachments),
    }
    if telegram:
        protected = dict(telegram["markers"])
        for item in attachments:
            protected.update(item.get("markers", {}))
        telegram["marker_bytes"] = sum(m["size"] for m in protected.values())
        report["formats"]["telegram"] = {
            ".json": 1,
            **Counter(
                Path(item["path"]).suffix.casefold()
                for item in attachments
                if "path" in item
            ),
        }
        report["bytes"]["telegram"] = telegram["size"] + sum(
            item.get("size", 0) for item in attachments
        )
    duplicates: dict[tuple[str, bool], list[str]] = defaultdict(list)
    sources: dict[tuple[str, bool], list[str]] = defaultdict(list)
    for row in entries:
        if row.kind in ("note", "message") and row.status == "ready":
            text, urls = facts.comparisons[row.path]
            if text:
                duplicates[(text, row.private)].append(row.path)
            for url in urls:
                sources[(url, row.private)].append(row.path)
    report.update(
        tags=facts.tags,
        categories=facts.categories,
        headings=facts.headings,
        suggestions={
            "topics": dict(facts.words.most_common(30)),
            "same_url": [paths for paths in sources.values() if len(paths) > 1],
            "duplicates": [paths for paths in duplicates.values() if len(paths) > 1],
        },
        links=facts.links(
            [row.path for row in entries if row.status != "excluded"],
            {row.path for row in entries if row.status == "ready"},
        ),
        space=estimate(
            layout,
            report["plan"]["entries"],
            telegram.get("size", 0) + telegram.get("marker_bytes", 0),
            step,
        ),
        fingerprint=sha256(
            json.dumps(report["plan"], sort_keys=True).encode()
        ).hexdigest(),
    )
    return report


def changes(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    def versions(plan: dict[str, Any]) -> dict[str, Any]:
        return (
            {r["source"] + "/" + r["path"]: r for r in plan["entries"]}
            | {"root/" + k: v for k, v in plan["roots"].items()}
            | {"vault/" + p + "/": True for p in plan["directories"]}
            | {"telegram/result.json": plan["telegram"]}
        )

    before = versions(old)
    after = versions(new)
    return sorted(
        key for key in before.keys() | after.keys() if before.get(key) != after.get(key)
    )
