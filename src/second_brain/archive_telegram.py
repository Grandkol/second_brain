"""Restrict a Telegram Desktop export to its Saved Messages branch."""

import json
import os
import re
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import quote

from second_brain.archive_paths import TEMP, directory, read_file, valid_name
from second_brain.notes import source_address
from second_brain.vault import task_markdown

SAVED = "Избранное Telegram"


def encode(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, allow_nan=False
    ).encode()


def unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate JSON keys")
    return result


def positive(identifier: object) -> bool:
    return type(identifier) is int and identifier > 0


def saved_messages(root: Path, account: int | None = None) -> dict[str, Any]:
    data = json.loads(read_file(root, Path("result.json")), object_pairs_hook=unique)
    if not isinstance(data, dict):
        raise TypeError("Invalid export")
    owner = None
    if "chats" in data:
        chats = data["chats"]
        if not isinstance(chats, dict) or not isinstance(chats.get("list"), list):
            raise ValueError("Invalid chats")
        person = data.get("personal_information")
        if isinstance(person, dict):
            owner = person.get("user_id")
        choices = [
            c
            for c in chats["list"]
            if isinstance(c, dict) and c.get("type") == "saved_messages"
        ]
        if len(choices) != 1:
            raise ValueError("Ambiguous history")
        data = choices[0]
    identifier = data.get("id", account)
    if (
        data.get("type") != "saved_messages"
        or not isinstance(data.get("messages"), list)
        or not positive(identifier)
        or (owner is not None and (not positive(owner) or owner != identifier))
        or (account is not None and account != identifier)
    ):
        raise ValueError("Unidentified history")
    return dict(data)


def content(record: dict[str, Any]) -> tuple[str, list[str]]:
    lines: list[str] = []
    urls: dict[str, None] = {}

    def add(value: object) -> None:
        if address := source_address(value):
            urls[address] = None

    for key in ("link", "url", "forwarded_from_link"):
        add(record.get(key))
    for field in ("text", "caption"):
        value = record.get(field, "")
        parts = []
        for piece in value if isinstance(value, list) else [value]:
            if isinstance(piece, dict):
                add(piece.get("href"))
                piece = piece.get("text")
            if not isinstance(piece, str) or "\x00" in piece:
                raise ValueError("Invalid history text")
            parts.append(piece)
        if text := "".join(parts):
            lines.append(text)
        entities = record.get(field + "_entities", [])
        if isinstance(entities, list):
            for entity in entities:
                if isinstance(entity, dict):
                    add(entity.get("href"))
                    if entity.get("type") == "link":
                        add(entity.get("text"))
    body = "\n\n".join(lines)
    for match in re.finditer(r"https?://[^\s<>]+", body, re.IGNORECASE):
        add(match[0].rstrip(".,!?:;)]"))
    return body, list(urls)


def literal(text: str) -> str:
    # Preserve visible text without enabling embeds, graph blocks or task syntax.
    return text.translate(str.maketrans({"[": "&#91;", "<": "&lt;", chr(96): "&#96;"}))


def message_issue(record: dict[str, Any]) -> str:
    if record.get("type") == "service":
        return "service"
    if record.get("type") != "message" or not positive(record.get("id")):
        return "invalid_message"
    try:
        datetime.fromisoformat(str(record.get("date")))
    except ValueError:
        return "invalid_date"
    try:
        text, urls = content(record)
    except ValueError:
        return "invalid_message"
    if not text.strip() and not urls and "file" not in record and "photo" not in record:
        return "empty"
    return ""


def markers(root: Path, path: Path) -> dict[str, dict[str, Any]]:
    result = {}
    for parent in path.parents:
        marker = parent / ".private"
        try:
            raw = read_file(root, marker)
        except FileNotFoundError:
            continue
        result[str(marker)] = {"version": sha256(raw).hexdigest(), "size": len(raw)}
    return result


def media(root: Path, record: dict[str, Any], key: str) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    for field in ("photo", "file"):
        if field not in record:
            continue
        name = record[field]
        if (
            not isinstance(name, str)
            or not all(valid_name(p) for p in name.split("/"))
            or name.casefold() == "result.json"
            or name.casefold().endswith((".md", *TEMP))
            or ".sync-conflict-" in name.casefold()
            or Path(name).name.startswith("~")
            or any(p.startswith(".") for p in name.split("/"))
        ):
            files.append({"field": field, "warning": "unsafe_media"})
            continue
        try:
            raw = read_file(root, Path(name))
        except (OSError, ValueError):
            files.append({"field": field, "warning": "missing_media"})
            continue
        files.append(
            {
                "field": field,
                "path": name,
                "size": len(raw),
                "markers": markers(root, Path(name)),
                "version": sha256(raw).hexdigest(),
                "target": f"{SAVED}/Вложения/{key}/{field}/{Path(name).name}",
            }
        )
    return files


class Export:
    """Parse once and verify the source identity at every publication."""

    def __init__(self, root: Path, branch: dict[str, Any]) -> None:
        self.root = root
        self.signature = self.stat()
        chat = saved_messages(root, branch["id"])
        if (
            self.signature != self.stat()
            or sha256(encode(chat)).hexdigest() != branch["version"]
        ):
            raise ValueError("Changed history")
        self.markers = branch["markers"]
        self.account = branch["id"]
        self.records = {
            f"{self.account}-{record['id']}": record
            for record in chat["messages"]
            if isinstance(record, dict) and positive(record.get("id"))
        }

    def stat(self) -> tuple[int, int, int]:
        with directory(self.root) as fd:
            info = os.stat("result.json", dir_fd=fd, follow_symlinks=False)
            return info.st_dev, info.st_ino, info.st_ctime_ns

    def check(self, op: dict[str, Any]) -> None:
        if (
            self.signature != self.stat()
            or markers(self.root, Path("result.json")) != self.markers
        ):
            raise ValueError("Changed history")
        for item in op.get("attachments", [op]):
            if (
                "path" in item
                and markers(self.root, Path(item["path"])) != item["markers"]
            ):
                raise ValueError("Changed media privacy")

    def render(self, op: dict[str, Any]) -> bytes:
        record = self.records[op["path"]]
        if sha256(encode(record)).hexdigest() != op["version"]:
            raise ValueError("Changed message")
        fields: dict[str, object] = {
            "id": op["id"],
            "created": record["date"],
            "type": "note",
            "source": "telegram_saved",
            "telegram_account_id": self.account,
            "telegram_message_id": record["id"],
        }
        for name in (
            "date_unixtime",
            "forwarded_from",
            "forwarded_from_id",
            "forwarded_from_link",
            "forwarded_date",
            "saved_from",
            "saved_from_id",
            "author",
            "album_id",
            "media_group_id",
            "grouped_id",
        ):
            value = record.get(name)
            if type(value) in (int, str) and "\x00" not in str(value):
                fields["telegram_" + name] = value
        reply = record.get("reply_to_message_id")
        if positive(reply) and f"{self.account}-{reply}" in self.records:
            fields["telegram_reply_to_message_id"] = reply
        text, urls = content(record)
        if urls:
            fields["url"] = urls[0]
            fields["telegram_urls"] = urls
        parts = [literal(text)] if text.strip() else []
        parts.extend(literal(url) for url in urls if url not in text)
        if op["private"]:
            fields["private"] = True
        for item in op["attachments"]:
            label = "Фото" if item["field"] == "photo" else "Файл"
            if warning := item.get("warning"):
                reason = (
                    "небезопасный путь"
                    if warning == "unsafe_media"
                    else "нет файла в экспорте"
                )
                parts.append(f"{label}. Вложение недоступно — {reason}.")
            else:
                relative = Path(item["target"]).relative_to(Path(op["target"]).parent)
                parts.append(f"[{label}]({quote(str(relative))})")
        return task_markdown(fields, "\n\n".join(parts) + "\n").encode()
