"""Portable, versioned source documents in the Vault."""

import os
import re
from collections import Counter
from datetime import datetime
from difflib import unified_diff
from hashlib import sha256
from itertools import zip_longest
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote, unquote
from uuid import UUID, uuid5

from second_brain import material_policy
from second_brain.article_content import Article, escape
from second_brain.article_paths import IMAGES, TELEGRAM_FILES
from second_brain.knowledge import FIELDS as LABEL_FIELDS
from second_brain.material_actions import projects
from second_brain.notes import Note
from second_brain.privacy import open_folder
from second_brain.task_versions import Connection, TaskSession
from second_brain.tasks import frontmatter
from second_brain.vault import (
    publication_directory,
    read_audio,
    read_document,
    task_markdown,
    walk_active,
)

HISTORY = Path("09 Архив/Версии")

METADATA = {
    "author": "Автор",
    "published": "Дата публикации",
    "title": "Название",
    "url": "Исходный адрес",
    "final_url": "Конечный адрес",
    "site": "Площадка",
    "revision": "Редакция",
    "year": "Год",
    "identifier": "Идентификатор",
    "duration": "Длительность",
    "video_id": "Идентификатор ролика",
    "completeness": "Полнота",
    "reason": "Ограничения",
    "channel": "Канал",
    "publication_ids": "Публикации",
    "source_kind": "Тип источника",
}


def number(fields: dict[str, object]) -> int:
    if fields["type"] == "bookmark":
        return 0
    value = fields["version"]
    if type(value) is not int or value < 1:
        raise ValueError("Invalid source version")
    return value


def render(
    identifier: UUID, fields: dict[str, object], body: str, version: int, now: datetime
) -> str:
    summary = f"[[05 Конспекты/{identifier}-v{version}]]"
    fields.update(
        id=str(identifier),
        version=version,
        saved_at=now.isoformat(),
    )
    fields.pop("source_length", None)
    if material_policy.SOURCE_SUMMARIES:
        fields["summary_link"] = summary
        body += f"\n\n!{summary}"
    else:
        fields.pop("summary_link", None)
    return task_markdown(fields, body)


def web_version(note: Note, article: Article, scope: str, now: datetime) -> str:
    saved, _ = frontmatter(note.raw)
    fields = {k: saved[k] for k in ("url", "created", "source", "private")}
    fields.update(
        source_kind=saved.get("source_kind", "article"),
        type="article",
        completeness="Текст"
        if material_policy.text_only(scope)
        else "Текст и доступные изображения",
    )
    manifest = {}
    for url, (name, data) in article.images.items():
        digest = sha256(data).hexdigest()
        path = IMAGES / note.identifier.hex / (digest + Path(name).suffix)
        article.images[url] = (os.path.relpath(path, note.path.parent), data)
        manifest[str(path)] = digest
    fields["source_files"] = manifest
    fields.update(article.fields)
    fields.update(article.fingerprints())
    title = article.fields.get("title", "")
    body = (f"# {escape(title)}\n\n" if title else "") + article.body
    return render(note.identifier, fields, body, number(saved) + 1, now)


def archive(vault: Path, note: Note, base: str) -> dict[Path, bytes]:
    fields, body = frontmatter(note.raw)
    version = number(fields)
    if not version:
        return {}
    path = HISTORY / note.identifier.hex / f"v{version}.md"
    files: dict[Path, bytes] = {}
    # Labels describe the live document and may have been removed since capture.
    fields["source_keys"] = [
        k for k in frontmatter(base.encode())[0] if k not in LABEL_FIELDS
    ]
    summary = summary_file(vault, note.identifier, version, note.private)
    if summary is not None and "summary_link" in fields:
        target = path.with_name(f"summary-v{version}.md")
        files[target] = summary
        body = body.replace(
            str(fields["summary_link"]), f"[[{target.with_suffix('')}]]", 1
        )
        fields["summary_link"] = f"[[{target.with_suffix('')}]]"
        fields["summary_digest"] = sha256(summary).hexdigest()
    fields["blocks"] = list(blocks(original_body(fields, body)))
    fields.update(
        id=str(uuid5(note.identifier, f"version-{version}")),
        source_id=str(note.identifier),
        original_type=fields["type"],
        type="source_version",
    )
    files[path] = task_markdown(fields, rebase(body, path)).encode()
    return files


def original_body(fields: dict[str, object], body: str) -> str:
    if fields["type"] == "bookmark":
        return str(fields.get("reason", ""))
    if "summary_link" not in fields:
        length = fields.get("source_length")
        if length is None:
            return body.rstrip()
        if type(length) is not int or not 0 <= length <= len(body):
            raise ValueError("Invalid source length")
        return body[:length]
    marker = "!" + str(fields["summary_link"])
    head, sep, _ = body.rpartition(marker)
    if not sep:
        raise ValueError("Missing summary slot")
    return head.rstrip()


def rebase(text: str, path: Path) -> str:
    def relative(match: re.Match[str]) -> str:
        return "(" + quote(os.path.relpath(unquote(match[1]), path.parent)) + ")"

    return re.sub(r"\((?:\.\./)*(08%20[^()\s]+)\)", relative, text)


def relocate(candidate: str, previous: Path, destination: Path) -> str:
    fields, body = frontmatter(candidate.encode())
    files = fields.get("source_files", {})
    if fields["type"] != "article" or not files:
        return candidate
    if not isinstance(files, dict):
        raise TypeError("Invalid source files")
    for name in files:
        old = "](" + quote(os.path.relpath(name, previous.parent)) + ")"
        new = "](" + quote(os.path.relpath(name, destination.parent)) + ")"
        if old not in body:
            raise ValueError("Missing source image link")
        body = body.replace(old, new)
    return task_markdown(fields, body)


def metadata(fields: dict[str, object]) -> dict[str, object]:
    return {k: v for k, v in fields.items() if k in METADATA}


def delta(old: str, new: str) -> str:
    if old == new:
        return ""
    return "\n".join(
        line
        for line in unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=1)
        if not line.startswith(("--- ", "+++ ", "@@ "))
    )


def linked(db: Connection, session: TaskSession, note: Note) -> list[str]:
    vault = session.vault
    fields, _ = frontmatter(note.raw)
    ids = fields.get("project_ids", [])
    results: list[str] = []
    if isinstance(ids, list) and ids:
        results.extend(
            f"Проект · {project.path.name}"
            for project in projects(db, session, note)
            if str(project.identifier) in ids
        )
    for root, dirs, files in walk_active(vault):
        if root == vault and ".trash" in dirs:
            dirs.remove(".trash")
        for file in files:
            path = (root / file).relative_to(vault)
            if (
                path == note.path
                or path.suffix.lower() != ".md"
                or not open_folder(vault, path.parent)
            ):
                continue
            raw = read_document(vault, path)
            if not raw.startswith((b"---\n", b"---\r\n")):
                continue
            props, _ = frontmatter(raw)
            if props.get("private", False) is not False:
                continue
            if props.get("source_id") == str(note.identifier):
                kind = (
                    "Задача"
                    if props.get("type") == "task"
                    else "Конспект"
                    if path.parent == Path("05 Конспекты")
                    else "Заметка"
                )
            else:
                continue
            results.append(f"{kind} · {path.name}")
    return sorted(results)


def manual_content(fields: dict[str, object], body: str) -> str:
    # Relation metadata is shown only through the filtered list of links.
    relations = {"project_ids", "projects", "source_id", "source_link"}
    return task_markdown({k: v for k, v in fields.items() if k not in relations}, body)


def attachment_changes(
    old: dict[str, object], new: dict[str, object]
) -> dict[int, str]:
    left = old.get("attachment_digests", [])
    right = new.get("attachment_digests", [])
    if not isinstance(left, list) or not isinstance(right, list):
        raise TypeError("Invalid attachments")
    changes = {}
    for index, (previous, current) in enumerate(zip_longest(left, right), 1):
        if index > len(right):
            if previous:
                changes[index] = "удалено"
        elif not current:
            changes[index] = "пропущено"
        elif current != previous:
            changes[index] = "заменено" if previous else "добавлено"
    return changes


def without_file_paths(text: str) -> str:
    return re.sub(r"\((?:\.\./)*08%20[^()\s]+\)", "(вложение)", text)


def article_changes(base: str, candidate: str, scope: str) -> str:
    """Summarize web article changes without exposing source values or file names."""
    if scope not in {"auto", "text", "images"}:
        return ""
    new, after = frontmatter(candidate.encode())
    if new.get("source_kind") != "article":
        return ""
    old, before = frontmatter(base.encode())
    changes = []
    if old["type"] == "bookmark":
        changes.append("текст статьи вместо закладки")
    else:
        first, second = original_body(old, before), original_body(new, after)
        if "source_digest" in old:
            changed = old["source_digest"] != new.get("source_digest")
        else:
            changed = without_file_paths(first) != without_file_paths(second)
        if changed:
            changes.append("текст")
        links = re.compile(r"\]\((https?://[^)]+)\)")
        if links.findall(first) != links.findall(second):
            changes.append("ссылки")
        for key in ("title", "author", "published", "site", "final_url"):
            if old.get(key) != new.get(key):
                changes.append(METADATA[key].lower())
        if old.get("completeness") and old["completeness"] != new.get("completeness"):
            changes.append(
                "только текст"
                if material_policy.text_only(scope)
                else "текст и изображения"
            )

    lines = []
    if changes:
        lines.append("Изменения · " + ", ".join(changes))
    if old.get("attachment_digests", []) != new.get("attachment_digests", []):
        counts = Counter(attachment_changes(old, new).values())
        if counts:
            totals = [f"{label} {count}" for label, count in counts.items()]
            lines.append("Изображения · " + ", ".join(totals))
    return "\n".join(lines) or "Изменились сведения о статье"


class Comparison(NamedTuple):
    details: str
    manual: bool


def compare(
    db: Connection, session: TaskSession, note: Note, base: str, candidate: str
) -> Comparison:
    vault = session.vault
    old, before = frontmatter(base.encode())
    new, after = frontmatter(candidate.encode())
    current, current_body = frontmatter(note.raw)
    if any(
        old.get(k) != current.get(k)
        for k in (
            "id",
            "version",
            "url",
            "type",
            "private",
            "source_kind",
            "summary_link",
            "source_length",
            "source_digest",
            "attachment_digests",
            "source_files",
        )
    ):
        raise ValueError("Unknown source edition")
    first = original_body(old, before)

    text = delta(
        without_file_paths(first), without_file_paths(original_body(new, after))
    )
    a, b = metadata(old), metadata(new)
    changes = [
        f"{METADATA[k]} · {a.get(k, '—')} → {b.get(k, '—')}"
        for k in sorted(a.keys() | b.keys())
        if a.get(k) != b.get(k)
    ]
    files = [f"№{i} {status}" for i, status in attachment_changes(old, new).items()]
    if (
        not text
        and not changes
        and old.get("attachment_digests", []) == new.get("attachment_digests", [])
        and old.get("source_digest") == new.get("source_digest")
    ):
        return Comparison("", False)
    manual = delta(manual_content(old, before), manual_content(current, current_body))
    links = linked(db, session, note)
    removed = blocks(first).keys() - blocks(original_body(new, after)).keys()
    quotes = "Цитаты · изменено блоков — " + str(len(removed))
    if removed:
        quotes += " (" + ", ".join(sorted(removed)[:5]) + ")"
    if (
        number(old)
        and summary_file(vault, note.identifier, number(old), note.private) is not None
    ):
        quotes += "\nКонспект останется у прежней версии."
    details = "\n".join(
        [
            f"{note.lock}Версия {number(old)} → {number(new)}",
            "Текст\n" + (text or "Без изменений"),
            "Метаданные\n" + ("\n".join(changes) or "Без изменений"),
            "Вложения · " + (", ".join(files) or "Без изменений"),
            "Связи · " + (", ".join(links) or "нет"),
            quotes,
            "Ручные правки\n" + (manual or "нет"),
        ]
    )
    return Comparison(details, bool(manual))


def combine(note: Note, base: str, candidate: str) -> bytes:
    old, before = frontmatter(base.encode())
    current, body = frontmatter(note.raw)
    fields, new = frontmatter(candidate.encode())
    for key, value in current.items():
        if key in {"summary_link", "source_length"}:
            continue
        if key not in old or (key not in fields and key not in METADATA):
            fields[key] = value
        elif old[key] != value and fields.get(key) != value:
            new += f"\n\nМоя правка · {key} — {value}"
    marker = original_body(old, before)
    if old["type"] != "bookmark" and "summary_link" in old:
        marker = (
            before[: before.rindex("!" + str(old["summary_link"]))]
            + "!"
            + str(old["summary_link"])
        )
    if body.startswith(marker):
        new += body[len(marker) :]
    else:
        new += "\n\n## Моя редакция до обновления\n\n" + body
    return task_markdown(fields, new).encode()


def summary_file(
    vault: Path, identifier: UUID, version: int, private: bool
) -> bytes | None:
    path = Path("05 Конспекты") / f"{identifier}-v{version}.md"
    try:
        raw = read_document(vault, path)
    except FileNotFoundError:
        return None
    if not private and not open_folder(vault, path.parent):
        raise ValueError("Restricted summary")
    if raw.removeprefix(b"\xef\xbb\xbf").startswith((b"---\n", b"---\r\n")):
        fields, _ = frontmatter(raw)
        if (
            str(fields.get("source_id", identifier)) != str(identifier)
            or fields.get("version", version) != version
        ):
            raise ValueError("Wrong summary version")
        if not private and fields.get("private", False) is not False:
            raise ValueError("Private summary")
    return raw


def blocks(body: str) -> dict[str, str]:
    result = {}
    for part in re.split(r"\n{2,}", body.strip()):
        text = part.strip()
        if not text or text.startswith(("![[", "![](", "# ")):
            continue
        digest = sha256(rebase(text, Path("source.md")).encode()).hexdigest()[:12]
        if digest in result:
            result[digest] = ""
        else:
            result[digest] = text
    return {key: text for key, text in result.items() if text}


def check_files(
    vault: Path, fields: dict[str, object], body: str, identifier: UUID, private: bool
) -> int:
    files = fields.get("source_files", {})
    if not isinstance(files, dict):
        raise TypeError("Invalid source files")
    # Earlier articles only have generated links and no manifest.
    if "source_files" not in fields:
        files = {
            unquote(name): ""
            for name in re.findall(r"\((?:\.\./)*(08%20[^()\s]+)\)", body)
        }
    if (
        "source_files" in fields
        and isinstance(digests := fields.get("attachment_digests"), list)
        and set(filter(None, digests)) != set(files.values())
    ):
        raise ValueError("Incomplete manifest")
    for name, digest in files.items():
        path = Path(name)
        if path.parent not in (
            IMAGES / identifier.hex,
            TELEGRAM_FILES / identifier.hex,
        ):
            raise ValueError("Incorrect source folder")
        if not private and not open_folder(vault, path.parent):
            raise ValueError("Restricted file")
        with publication_directory(vault, path.parent) as folder:
            data = read_audio(folder, path.name)
            if digest and sha256(data).hexdigest() != digest:
                raise OSError("Missing original attachment")
    if fields.get("type") == "source_version" and "summary_digest" in fields:
        path = HISTORY / identifier.hex / f"summary-v{number(fields)}.md"
        if sha256(read_document(vault, path)).hexdigest() != fields["summary_digest"]:
            raise OSError("Unverified summary")
        return len(files) + 1
    return len(files)


def folder_visible(vault: Path, directory: Path) -> bool:
    for folder in (directory, *directory.parents):
        try:
            return open_folder(vault, folder)
        except FileNotFoundError:
            continue
    raise OSError("Missing Vault")


def history(vault: Path, note: Note, private: bool) -> dict[int, bytes]:
    current = number(frontmatter(note.raw)[0])
    versions = {current: note.raw} if current else {}
    directory = HISTORY / note.identifier.hex
    if not private and not folder_visible(vault, directory):
        raise ValueError("Restricted history")
    try:
        with publication_directory(vault, directory) as folder:
            names = os.listdir(folder)
    except FileNotFoundError:
        return versions
    for name in names:
        if not name.lower().endswith(".md") or name.startswith("summary-v"):
            continue
        raw = read_document(vault, directory / name)
        fields, _ = frontmatter(raw)
        if fields.get("type") != "source_version" or fields.get("source_id") != str(
            note.identifier
        ):
            continue
        version = number(fields)
        if version >= current:
            continue
        if not private and fields.get("private") is not False:
            continue
        if version in versions or fields.get("id") != str(
            uuid5(note.identifier, f"version-{version}")
        ):
            raise ValueError("Ambiguous version")
        versions[version] = raw
    return versions


def restored(vault: Path, note: Note, raw: bytes, now: datetime) -> str:
    fields, body = frontmatter(raw)
    active, _ = frontmatter(note.raw)
    keys = fields["source_keys"]
    if not isinstance(keys, list):
        raise TypeError("Missing version data")
    check_files(vault, fields, body, note.identifier, note.private)
    new = {k: fields[k] for k in keys if k not in LABEL_FIELDS}
    new.update(type=fields["original_type"], private=active["private"])
    return render(
        note.identifier,
        new,
        rebase(original_body(fields, body), note.path),
        number(active) + 1,
        now,
    )


def claim_id(block: str, text: str) -> str:
    # One more hex digit than a legacy block reference. Fits a Telegram button.
    return sha256(f"{block}:{text}".encode()).hexdigest()[:13]


def references(vault: Path, identifier: UUID, raw: bytes) -> dict[str, tuple[str, str]]:
    """Recover the claim index from Markdown without consulting the AI queue."""
    fields, body = frontmatter(raw)
    version = number(fields)
    if fields.get("private", False) is not False:
        raise ValueError("Restricted edition")
    check_files(vault, fields, body, identifier, False)
    active = summary_file(vault, identifier, version, False)
    if fields["type"] == "source_version" and "summary_digest" in fields:
        path = HISTORY / identifier.hex / f"summary-v{version}.md"
        if not open_folder(vault, path.parent):
            raise ValueError("Restricted archive")
        active = read_document(vault, path)
    if not active:
        return {}
    header, _ = frontmatter(active)
    if (
        header["source_id"] != str(identifier)
        or header["version"] != version
        or header.get("private", False) is not False
        or header["type"] != "summary"
    ):
        raise ValueError("Unknown summary")
    items = header["evidence"]
    earlier = header.get("earlier_evidence", [])
    if not isinstance(items, list) or not isinstance(earlier, list):
        raise TypeError("Invalid evidence")
    return {
        claim_id(item["block"], item["text"]): (item["block"], item["text"])
        for item in items + earlier
        if isinstance(item, dict)
        and isinstance(item.get("text"), str)
        and isinstance(item.get("block"), str)
        and re.fullmatch("[0-9a-f]{12}", item["block"])
    }
