"""Preserve local attachments in place and in the protected merge archive."""

import os
import re
from base64 import b64decode, b64encode
from pathlib import Path
from urllib.parse import quote, unquote

from second_brain.privacy import open_folder
from second_brain.search_documents import Document
from second_brain.source_versions import check_files
from second_brain.vault import document_directory, read_audio, store_audio

EMBED = re.compile(
    r"(?<!\\)!\[\[([^\]|#\n]+)[^\]\n]*\]\]|(?<!\\)!?\[[^\]\n]*\]\(([^()\n]+)\)"
)


def safe(path: Path) -> bool:
    return bool(
        path.suffix
        and path.suffix.casefold() != ".md"
        and not path.is_absolute()
        and all(not p.startswith(".") for p in path.parts)
    )


def load(vault: Path, path: Path, private: bool, restore: bytes | None = None) -> bytes:
    if not safe(path) or not private and not open_folder(vault, path.parent):
        raise OSError("Unsafe attachment")
    with document_directory(vault, path.parent / "marker.md") as folder:
        if restore is not None:
            store_audio(folder, path.name, restore)
        return read_audio(folder, path.name)


def collect(
    vault: Path, doc: Document, destination: Path, files: dict[str, str]
) -> str:
    if "source_files" in doc.fields:
        check_files(vault, doc.fields, doc.body, doc.id, doc.private)
        manifest = doc.fields["source_files"]
        if not isinstance(manifest, dict):
            raise ValueError("Invalid manifest")
        for name in sorted(manifest):
            files[name] = b64encode(load(vault, Path(name), doc.private)).decode()

    def move(match: re.Match[str]) -> str:
        raw = match[1] or match[2]
        if not match[1] and re.match(r"[a-zA-Z]+:|#", raw):
            return match[0]
        path = Path(raw if match[1] else unquote(raw))
        if not safe(path) and match[1] or path.suffix.lower() == ".md":
            raise ValueError("Unsupported embedded document")
        if match[2]:
            path = Path(os.path.normpath(doc.path.parent / path))
        data = load(vault, path, doc.private)
        files[str(path)] = b64encode(data).decode()
        if match[1] or doc.path.parent == destination.parent:
            return match[0]
        return (
            match[0][: match.start(2) - match.start()]
            + quote(os.path.relpath(path, destination.parent))
            + ")"
        )

    return EMBED.sub(move, doc.body)


def verify(
    vault: Path,
    files: dict[str, str],
    private: bool,
    *,
    restoring: bool = False,
    allow_missing: bool = False,
) -> None:
    missing = []
    for name, value in files.items():
        path = Path(name)
        try:
            if load(vault, path, private) != b64decode(value):
                raise OSError("Attachment changed")
        except FileNotFoundError:
            if not (restoring or allow_missing):
                raise
            missing.append(path)
    if restoring:
        for path in missing:
            load(vault, path, private, b64decode(files[str(path)]))
