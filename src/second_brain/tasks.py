import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from hashlib import sha256
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from second_brain.dates import Clarify, local_time
from second_brain.reminder_rules import is_relative_rule
from second_brain.series import series_hint, validate_series
from second_brain.vault import read_document

type Clock = Callable[[], datetime]
DEFAULT_ZONE = "Europe/Moscow"


def utc_now() -> datetime:
    return datetime.now(UTC)


def duration(delta: timedelta) -> str:
    hours, minutes = divmod(int(delta.total_seconds()) // 60, 60)
    if not hours:
        return f"{minutes} мин" if minutes else "менее минуты"
    return f"{hours} ч" + (f" {minutes} мин" if minutes else "")


@dataclass(frozen=True)
class Schedule:
    due: date | None
    zone: str
    reminders: tuple[str, ...]
    snoozed_until: datetime | None
    snoozed_from: datetime | None
    deadline: bool = False
    event_end: datetime | None = None

    def event_duration(self) -> timedelta:
        assert isinstance(self.due, datetime) and self.event_end
        return self.event_end.astimezone(UTC) - self.due.astimezone(UTC)

    def event_finish(self, start: datetime) -> datetime:
        zone = ZoneInfo(self.zone)
        moved = local_time(start, zone)
        finish = (
            (moved.astimezone(UTC) + self.event_duration())
            .astimezone(zone)
            .replace(tzinfo=None)
        )
        if finish.date() != start.date():
            raise Clarify(
                start.date(), reason="Укажите начало и конец в пределах одного дня. "
            )
        local_time(finish, zone)
        return finish

    def event_label(self, zone: tzinfo | None = None) -> str:
        assert isinstance(self.due, datetime) and self.event_end
        start = self.due.astimezone(zone) if zone else self.due
        end = self.event_end.astimezone(zone) if zone else self.event_end
        finish = end.strftime(
            "%H:%M" if end.date() == start.date() else "%d.%m.%Y %H:%M"
        )
        return f"{start:%d.%m.%Y %H:%M}–{finish} · {duration(self.event_duration())}"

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
        for rule in self.reminders:
            if rule.startswith("days_before "):
                continue
            if rule.startswith("before "):
                if isinstance(self.due, datetime):
                    signals[
                        self.due.astimezone(UTC)
                        - timedelta(minutes=int(rule.split()[1]))
                    ] = "separate"
            elif rule.startswith("on_day "):
                if self.due:
                    moment = datetime.combine(
                        self.due, time.fromisoformat(rule.split()[1])
                    )
                    signals[local_time(moment, ZoneInfo(self.zone)).astimezone(UTC)] = (
                        "separate"
                    )
            elif rule not in ("due", "prior_digest", "digest"):
                signals[datetime.fromisoformat(rule)] = "separate"
        at_due = (
            self.due.astimezone(UTC)
            if isinstance(self.due, datetime) and "due" in self.reminders
            else None
        )
        if at_due:
            signals[at_due] = "due"
        if self.snoozed_until:
            source = self.snoozed_from or at_due
            if source:
                signals.pop(source, None)
            signals.setdefault(self.snoozed_until, "snooze")
        return sorted(signals.items())

    def describe(
        self,
        at: datetime | None = None,
        *,
        active: bool = True,
        display_zone: str | None = None,
    ) -> str:
        zone = ZoneInfo(display_zone or self.zone)
        suffix = "" if display_zone or self.zone == DEFAULT_ZONE else f" · {self.zone}"
        if isinstance(self.due, datetime):
            due = self.due.astimezone(zone)
            hour = due.strftime("%H:%M:%S" if due.second else "%H:%M")
            label = (
                f"Событие · {self.event_label(zone)}{suffix}"
                if self.event_end
                else f"Срок · {due:%d.%m.%Y} {hour}{suffix}"
            )
        elif self.due:
            label = f"Срок · {self.due:%d.%m.%Y}"
        else:
            label = "Задача без срока"
        if self.deadline:
            label = label.replace("Срок", "Крайний срок")
        if not active:
            return f"{label}\nНапоминания отключены"
        lines = [label]
        pending = [(t, k) for t, k in self.signals() if at is None or t >= at]
        if pending:
            for moment, kind in pending:
                if kind == "due":
                    lines.append("Напоминание в срок")
                else:
                    title = "Повтор" if kind == "snooze" else "Напоминание"
                    lines.append(
                        f"{title} · {moment.astimezone(zone):%d.%m.%Y %H:%M}{suffix}"
                    )
        days = [
            f"за {r.split()[1]} дн."
            for r in self.reminders
            if r.startswith("days_before ")
        ]
        if "prior_digest" in self.reminders:
            days.append("накануне")
        if "digest" in self.reminders:
            days.append("в день срока")
        if days:
            lines.append("В сводке " + " и ".join(days))
        elif pending:
            return "\n".join(lines)
        elif self.due is None:
            return "Задача без срока и напоминаний"
        else:
            lines.append("Без отдельного напоминания")
        return "\n".join(lines)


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
    event_end = None
    if properties.get("event_end") is not None:
        event_end = local_time(
            datetime.fromisoformat(str(properties["event_end"])), ZoneInfo(zone)
        )
        if (
            not isinstance(due, datetime)
            or event_end.date() != due.date()
            or event_end <= due
            or properties.get("due_kind") == "deadline"
        ):
            raise ValueError("Invalid event interval")
    reminders = properties.get("reminders", [])
    if not isinstance(reminders, list):
        raise TypeError("Invalid reminders")
    snooze = properties.get("snoozed_until")
    plan = Schedule(
        due,
        zone,
        tuple(
            str(item) if is_relative_rule(str(item)) else utc_moment(item).isoformat()
            for item in reminders
        ),
        utc_moment(snooze) if snooze else None,
        utc_moment(properties["snoozed_from"])
        if snooze and properties.get("snoozed_from")
        else None,
        properties.get("due_kind") == "deadline",
        event_end,
    )
    # Reject an invalid local reminder before accepting a new or edited file.
    if any(rule.startswith(("on_day ", "before ")) for rule in plan.reminders):
        plan.signals()
    return plan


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
    active_from: datetime | None = None

    @property
    def version(self) -> str:
        return sha256(self.raw).hexdigest()

    def card(
        self,
        at: datetime | None = None,
        *,
        zone: str | None = None,
        feedback: str = "",
        source_url: str = "",
    ) -> str:
        state = {
            "active": "активна",
            "completed": "выполнена",
            "cancelled": "отменена",
            "skipped": "пропущена",
            "paused": "на паузе",
        }[self.status]
        details = self.schedule.describe(
            at, active=self.status == "active", display_zone=zone
        )
        details += series_hint(self.properties, self.schedule.due)
        if source_url and source_url not in self.text:
            link = f"\n\n🔗 {source_url}"
            if len((details + link).encode("utf-16-le")) <= 7000:
                details += link
        categories = self.properties.get("categories")
        if isinstance(categories, str):
            categories = [categories]
        if (
            isinstance(categories, list)
            and categories
            and all(isinstance(v, str) for v in categories)
        ):
            details += "\n📂 " + " · ".join(
                v.replace("/", " → ")[:100] for v in categories[:2]
            )
        private = "\n🔒 Приватная задача" if self.properties.get("private") else ""
        prefix = feedback + "\n\n" if feedback else ""
        if self.status == "active":
            prefix += "📅 "
            title = task_title(self, first_line=True)
            original, _, body = self.text.strip().partition("\n")
            if original != title and re.search(
                r"[,;]\s*напомни(?:ть)?\s+", original, flags=re.IGNORECASE
            ):
                body = f"Исходный текст\n{self.text.strip()}"
        else:
            prefix += f"Задача {state}\n\n"
            title, body = self.text, ""
        # Reserve space for the result, schedule and privacy before the title.
        budget = 8192 - len((prefix + "\n\n" + private).encode("utf-16-le"))
        details = fit(details, budget - 2)
        title = fit(title, budget - len(details.encode("utf-16-le")))
        card = f"{prefix}{title}\n\n{details}{private}"
        if body:
            card += fit("\n\n" + body, 8192 - len(card.encode("utf-16-le")))
        return card


def fit(value: str, budget: int) -> str:
    raw = value.encode("utf-16-le")
    if len(raw) <= budget:
        return value
    if budget < 2:
        return ""
    return raw[: budget - 2].decode("utf-16-le", errors="ignore") + "…"


def task_title(task: Task, *, first_line: bool = False) -> str:
    text = task.text.strip().partition("\n")[0] if first_line else task.text
    text = " ".join(text.split())
    if not task.schedule.due:
        return text
    # Keep the original wording in the document and in the full card.
    name = re.split(r"[,;]\s*напомни(?:ть)?\s+", text, maxsplit=1, flags=re.IGNORECASE)[
        0
    ]
    day = r"(?:сегодня|завтра|послезавтра|\d{4}-\d{2}-\d{2})"
    hour = r"(?:(?:в\s+)?\d{1,2}:\d{2}|в\s+\d{1,2}(?=\s|$))"
    if task.schedule.event_end:
        hour = r"с\s+\d{1,2}(?::\d{2})?\s+до\s+\d{1,2}(?::\d{2})?"
    if not isinstance(task.schedule.due, datetime):
        return (
            re.sub(rf"^{day}\s+|\s+{day}$", "", name, flags=re.IGNORECASE).strip()
            or text
        )
    when = rf"(?:{day}(?:\s+{hour})?|{hour})"
    name = re.sub(rf"^{when}\s+|\s+{when}$", "", name, flags=re.IGNORECASE)
    return name.strip() or text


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
