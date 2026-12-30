"""Owner-visible local facts and explicitly tentative estimates."""

import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any

from second_brain.archive_paths import Layout, canonical, directory
from second_brain.archive_telegram import content
from second_brain.search_documents import prose_lines


@dataclass
class Facts:
    tags: Counter[str] = field(default_factory=Counter)
    categories: Counter[str] = field(default_factory=Counter)
    headings: Counter[str] = field(default_factory=Counter)
    words: Counter[str] = field(default_factory=Counter)
    addresses: list[tuple[str, str]] = field(default_factory=list)

    comparisons: dict[str, tuple[str, list[str]]] = field(default_factory=dict)

    def compare(self, path: str, record: dict[str, Any]) -> None:
        body, urls = content(record)
        text = " ".join(body.split())
        self.comparisons[path] = (
            sha256(text.encode()).hexdigest() if text else "",
            urls,
        )

    def note(self, path: str, fields: dict[str, Any], body: str) -> None:
        self.compare(path, {"text": body, "url": fields.get("url")})
        for key, counter in (("tags", self.tags), ("categories", self.categories)):
            values = fields.get(key, [])
            if isinstance(values, str):
                values = [values]
            if isinstance(values, list):
                counter.update(v for v in values if isinstance(v, str))
        for _, line in prose_lines(body):
            if heading := re.match(r"^#{1,6}\s+(.+)", line):
                self.headings[heading[1]] += 1
            self.tags.update(re.findall(r"(?<!\S)#([\w/-]+)", line))
            self.words.update(re.findall(r"\b[^\W\d_]{4,}\b", line.casefold()))
            for address in re.findall(r"\[\[([^\]\n]+)\]\]", line):
                self.addresses.append((path, address.partition("|")[0].strip()))

    def links(self, paths: list[str], ready: set[str]) -> list[dict[str, Any]]:
        by_name: dict[str, set[str]] = defaultdict(set)
        for path in paths:
            for name in (path, Path(path).name):
                by_name[canonical(name)].add(path)
                if name.casefold().endswith(".md"):
                    by_name[canonical(name[:-3])].add(path)
        result = []
        for path, address in self.addresses:
            name = address.partition("#")[0].strip()
            targets = sorted(by_name[canonical(name)]) if name else [path]
            status = (
                "broken"
                if not targets
                else "ambiguous"
                if len(targets) > 1
                else "resolved"
            )
            result.append(
                {
                    "path": path,
                    "address": address,
                    "targets": targets,
                    "status": status,
                    "available": len(targets) == 1 and targets[0] in ready,
                }
            )
        return result


def estimate(
    layout: Layout, entries: list[dict[str, Any]], selected_size: int, step: str
) -> dict[str, Any]:
    working = sum(r["size"] + 4096 for r in entries if r["status"] == "ready")
    backup = (
        sum(
            r["size"] + 4096 for r in entries if r["version"] and r["source"] == "vault"
        )
        + selected_size
    )
    temporary = max((r["size"] + 4096 for r in entries), default=0)
    indexed = sum(r["size"] + 4096 for r in entries if r["index"])
    attachments = sum(r["size"] for r in entries if r["kind"] == "attachment")
    media = [m["size"] for r in entries for m in r["attachments"] if "size" in m]
    temporary = max([temporary, selected_size, *media])
    attachments += sum(media)
    working += sum(media)
    backup += sum(media)
    journal = 8192 * (1 + len(entries) + len(media))
    required = {"report": journal}
    if step in {"inspect", "backup"}:
        required["backup"] = 2 * backup + temporary
    if step != "verify":
        required["target"] = working + temporary
    free = {}
    needed: Counter[int] = Counter()
    devices = {}
    for role, root in layout.roots().items():
        path = Path(root)
        with directory(path if path.exists() else path.parent) as fd:
            device = devices[role] = os.fstat(fd).st_dev
            fs = os.fstatvfs(fd)
            free[role] = fs.f_frsize * fs.f_bavail
            needed[device] += required.get(role, 0)
    return {
        "free": free,
        "vps": None,
        "estimate": {
            "backup": backup,
            "restore": backup,
            "journal": journal,
            "working": working,
            "temporary": temporary,
            "attachments": attachments,
            "database": indexed * 2,
            "index": indexed * 3,
        },
        "insufficient": [
            role for role in required if free[role] < needed[devices[role]]
        ],
    }
