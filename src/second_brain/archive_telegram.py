"""Restrict a Telegram Desktop export to its Saved Messages branch."""

import json
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

from second_brain.archive_paths import read_file, valid_name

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


def saved_messages(root: Path) -> dict[str, Any]:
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
    if (
        data.get("type") != "saved_messages"
        or not isinstance(data.get("messages"), list)
        or not positive(data.get("id"))
        or (owner is not None and (not positive(owner) or owner != data["id"]))
    ):
        raise ValueError("Unidentified history")
    return dict(data)


def message_issue(record: dict[str, Any]) -> str:
    if record.get("type") == "service":
        return "service"
    if record.get("type") != "message" or not positive(record.get("id")):
        return "invalid_message"
    try:
        datetime.fromisoformat(str(record.get("date")))
    except ValueError:
        return "invalid_date"
    if not any(record.get(k) for k in ("text", "caption", "file", "photo")):
        return "empty"
    return ""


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
            or name.casefold().endswith(".md")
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
                "version": sha256(raw).hexdigest(),
                "target": f"{SAVED}/Вложения/{key}/{field}/{Path(name).name}",
            }
        )
    return files
