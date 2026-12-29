"""One marked Markdown section, independent of user headings and formatting."""

import re
from datetime import date
from hashlib import sha256
from typing import NamedTuple
from uuid import UUID

LABELS = {
    "project": ("часть проекта", "материал проекта"),
    "task": ("задача по материалу", "поручение по материалу"),
    "source": ("имеет источник", "источник для записи"),
    "link": ("ссылается на", "ссылка из записи"),
    "uses": ("использует", "используется в"),
    "depends": ("зависит от", "от неё зависит"),
    "continues": ("продолжает", "продолжение в"),
    "replaces": ("заменяет решение", "решение заменено в"),
    "contradicts": ("противоречит", "противоречит"),
    "mention": ("упоминает", "упоминается в"),
}
START = "<!-- sb:relations -->"
END = "<!-- /sb:relations -->"
HEADER = START + "\n## Связи\n"
BLOCK = re.compile(
    r"(?:\n\n)?^" + START + r".*?(?:" + END + r"|\Z)", re.MULTILINE | re.DOTALL
)
ROW = re.compile(
    r"- (?:(?P<from_link>\[\[[^\[\]#|\n]+\]\]) )?(.+?) (\[\[[^\[\]#|\n]+\]\]) <!-- sb:1 (\S+) (\w+) (out|in) (\S+) (\w+) (\S+) (owner|auto)(?: (\S+))? ([a-f0-9]{16}) -->"
)


class Entry(NamedTuple):
    identifier: UUID
    kind: str
    direction: str
    other: UUID
    basis: str
    recorded: date
    origin: str
    link: str
    source: UUID | None = None
    from_link: str = ""

    def endpoints(self, carrier: UUID) -> tuple[UUID, UUID]:
        return (
            (self.other, carrier)
            if self.direction == "in"
            else (self.source or carrier, self.other)
        )

    @property
    def address(self) -> str:
        return sha256((self.from_link + "\0" + self.link).encode()).hexdigest()[:16]

    def render(self) -> str:
        label = LABELS[self.kind][self.direction == "in"]
        prefix = self.from_link + " " if self.source else ""
        suffix = f" {self.source}" if self.source else ""
        return f"- {prefix}{label} {self.link} <!-- sb:1 {self.identifier} {self.kind} {self.direction} {self.other} {self.basis} {self.recorded} {self.origin}{suffix} {self.address} -->"


def parse(line: str) -> Entry | None:
    if m := ROW.fullmatch(line):
        try:
            item = Entry(
                UUID(m[4]),
                m[5],
                m[6],
                UUID(m[7]),
                m[8],
                date.fromisoformat(m[9]),
                m[10],
                m[3],
                UUID(m[11]) if m[11] else None,
                m[1] or "",
            )
            if bool(item.source) != bool(item.from_link) or (
                item.source and item.direction != "out"
            ):
                return None
            if item.kind in LABELS and item.render() == line:
                return item
        except ValueError:
            pass
    return None


def split(body: str) -> tuple[str, tuple[str, ...]]:
    if START not in body and "<!-- sb:1 " not in body:
        return body, ()
    blocks = list(BLOCK.finditer(body))
    lines: tuple[str, ...] = ()
    if len(blocks) == 1 and body.count(START) == body.count(END) == 1:
        block = blocks[0][0].lstrip("\n")
        if block.startswith(HEADER) and block.endswith(END):
            lines = tuple(block[len(HEADER) : -len(END)].splitlines())
    cleaned = BLOCK.sub("", body)
    if "<!-- sb:1 " in cleaned:
        # Damaged delimiters must not promote a managed row to ordinary prose.
        return re.sub(r"(?m)^.*<!-- sb:1 .*$", "", cleaned), ("",)
    return cleaned, lines


def add(raw: bytes, entry: Entry) -> bytes:
    text = raw.decode()
    newline = "\r\n" if text.partition("\n")[0].endswith("\r") else "\n"
    line = entry.render()
    if not parse(line):
        raise ValueError("Invalid relation")
    if START not in text and END not in text and "<!-- sb:1 " not in text:
        return (
            raw + ("\n\n" + HEADER + line + "\n" + END).replace("\n", newline).encode()
        )
    normalized = text.replace("\r\n", "\n")
    _, lines = split(normalized)
    if (
        (not lines and HEADER + END not in normalized)
        or normalized.count(END) != 1
        or not all(map(parse, lines))
    ):
        raise ValueError("Edited relation block")
    return text.replace(END, line + newline + END).encode()


def remove(raw: bytes, line: str) -> bytes:
    newline = b"\r\n" if raw.partition(b"\n")[0].endswith(b"\r") else b"\n"
    row = line.encode() + newline
    if raw.count(row) != 1:
        raise ValueError("Changed relation")
    block = newline * 2 + HEADER.encode().replace(b"\n", newline) + row + END.encode()
    return raw.replace(block, b"") if block in raw else raw.replace(row, b"")
