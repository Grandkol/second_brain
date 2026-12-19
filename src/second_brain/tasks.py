import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from second_brain.dates import local_time
from second_brain.series import series_hint, validate_series
from second_brain.vault import read_document

type Clock = Callable[[], datetime]
DEFAULT_ZONE = "Europe/Moscow"


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Schedule:
    due: date | None
    zone: str
    reminders: tuple[str, ...]
    snoozed_until: datetime | None
    snoozed_from: datetime | None

    @property
    def version(self) -> str:
        fields = (
            self.due,
            self.zone,
            self.reminders,
            self.snoozed_until,
            self.snoozed_from,
        )
        return sha256(json.dumps(fields, default=str).encode()).hexdigest()

    def signals(self) -> list[tuple[datetime, str]]:
        signals: dict[datetime, str] = {}
        if self.snoozed_until:
            signals[self.snoozed_until] = "snooze"
        for rule in self.reminders:
            if rule not in ("due", "prior_digest", "digest"):
                signals[datetime.fromisoformat(rule)] = "separate"
        if self.snoozed_until and self.snoozed_from:
            signals.pop(self.snoozed_from, None)
        if (
            isinstance(self.due, datetime)
            and "due" in self.reminders
            and (not self.snoozed_until or self.snoozed_from)
        ):
            signals[self.due.astimezone(UTC)] = "due"
        return sorted(signals.items())

    def describe(self, at: datetime | None = None) -> str:
        if self.due is None:
            label = "без срока"
            if not self.signals():
                return "без срока и напоминаний"
        elif isinstance(self.due, datetime):
            label = f"Срок {self.due:%d.%m.%Y %H:%M} {self.zone}"
        else:
            label = f"Срок {self.due:%d.%m.%Y}"
        if signals := [t for t, _ in self.signals() if at is None or t >= at]:
            first = min(signals).astimezone(ZoneInfo(self.zone))
            return f"{label}. Напоминание {first:%d.%m.%Y %H:%M} {self.zone}"
        if "prior_digest" in self.reminders:
            return f"{label}. Напоминания в сводке накануне и в день срока"
        return f"{label}. Без отдельного напоминания"


def utc_moment(value: object) -> datetime:
    moment = datetime.fromisoformat(str(value))
    if moment.tzinfo is None:
        raise ValueError("Missing UTC offset")
    return moment.astimezone(UTC)


def schedule(properties: dict[str, object]) -> Schedule:
    zone = str(properties.get("timezone", DEFAULT_ZONE))
    ZoneInfo(zone)
    value = str(properties.get("due", ""))
    due: date | None = None
    if value:
        if len(value) == 10:
            due = date.fromisoformat(value)
        else:
            due = local_time(datetime.fromisoformat(value), ZoneInfo(zone))
    reminders = properties.get("reminders", [])
    if not isinstance(reminders, list):
        raise TypeError("Invalid reminders")
    snooze = properties.get("snoozed_until")
    return Schedule(
        due,
        zone,
        tuple(
            str(item)
            if item in ("due", "prior_digest", "digest")
            else utc_moment(item).isoformat()
            for item in reminders
        ),
        utc_moment(snooze) if snooze else None,
        utc_moment(properties["snoozed_from"])
        if snooze and properties.get("snoozed_from")
        else None,
    )


@dataclass(frozen=True)
class Task:
    path: Path
    raw: bytes
    properties: dict[str, object]
    text: str
    id: UUID
    status: str
    schedule: Schedule
    occurrence: str = ""

    @property
    def version(self) -> str:
        return sha256(self.raw).hexdigest()

    def card(self, at: datetime | None = None) -> str:
        state = {
            "active": "активна",
            "completed": "выполнена",
            "cancelled": "отменена",
            "skipped": "пропущена",
        }[self.status]
        schedule_text = self.schedule.describe(at)
        if self.status != "active":
            schedule_text = schedule_text.split(". ")[0] + ". Напоминания отключены"
        elif self.schedule.snoozed_until and (
            at is None or self.schedule.snoozed_until > at
        ):
            repeat = self.schedule.snoozed_until.astimezone(
                ZoneInfo(self.schedule.zone)
            )
            schedule_text += f". Повтор {repeat:%d.%m.%Y %H:%M} {self.schedule.zone}"
        return f"Задача {state}. {schedule_text}{series_hint(self.properties)}\n{self.text[:3500]}"


class InvalidTask(ValueError):
    pass


def read_task(vault: Path, path: Path) -> Task:
    raw = read_document(vault, path)
    try:
        return parse_task(path, raw)
    except (
        ValueError,
        TypeError,
        KeyError,
        OverflowError,
        YAMLError,
        RecursionError,
    ) as error:
        raise InvalidTask("Invalid task") from error


def frontmatter(raw: bytes) -> tuple[dict[str, object], str]:
    document = raw.decode("utf-8-sig").replace("\r\n", "\n")
    if not document.startswith("---\n"):
        raise ValueError("Missing header")
    header, text = document[4:].split("\n---\n", 1)
    props = YAML(typ="safe").load(header)
    if not isinstance(props, dict):
        raise TypeError("Invalid properties")
    return props, text


def parse_task(path: Path, raw: bytes) -> Task:
    props, text = frontmatter(raw)
    if props.get("type") != "task" or props.get("status") not in (
        "active",
        "completed",
        "cancelled",
    ):
        raise ValueError("Invalid task")
    validate_series(props)
    return Task(
        path,
        raw,
        props,
        text,
        UUID(str(props["id"])),
        str(props["status"]),
        schedule(props),
    )
