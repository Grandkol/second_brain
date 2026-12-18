import re
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo


class Clarify(ValueError):
    def __init__(
        self, day: date | None = None, *, past: bool = False, repeat: bool = False
    ) -> None:
        if repeat:
            super().__init__(
                "Уточните повтор в ответе, например «каждый день» или «по понедельникам в 09:00»"
            )
            return
        reason = "Срок или напоминание уже прошли. " if past else ""
        label = f" ({day:%d.%m.%Y})" if day else ""
        super().__init__(f"{reason}Уточните дату или время задачи{label}")


def local_time(value: datetime, zone: ZoneInfo) -> datetime:
    local = value.replace(tzinfo=zone, fold=0)
    if value.tzinfo or local.utcoffset() != local.replace(fold=1).utcoffset():
        # Both gaps and folds have different offsets for the two choices.
        raise Clarify(value.date())
    return local


DAY = r"\b(?:к пятнице|послезавтра|завтра|сегодня|вчера|\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4})\b"
HOUR = r"\b\d{1,2}:\d{2}\b"
INTERVAL = r"\bчерез\s+(?:(\d{1,5}|два|две|один|одну)\s+)?(час(?:а|ов)?|минут[уы]?)\b"
VAGUE = r"\b(?:вечером|утром|днём|днем|ночью|позже|через|скоро|на днях|в \d{1,2}(?!:)|\d{1,2}[./]\d{1,2})\b"


def parse_when(
    text: str, created: datetime, tz: ZoneInfo, default_day: date | None = None
) -> date | None:
    today = created.astimezone(tz).date()
    days = re.findall(DAY, text)
    times = re.findall(HOUR, text)
    intervals = re.findall(INTERVAL, text)
    if len(days) + len(intervals) > 1:
        raise Clarify()
    if intervals:
        if times:
            raise Clarify()
        n, unit = intervals[0]
        count = int(n) if n.isdigit() else 2 if n in ("два", "две") else 1
        delta = timedelta(minutes=count if unit.startswith("минут") else 60 * count)
        moment = (created.astimezone(UTC) + delta).astimezone(tz)
        return local_time(moment.replace(tzinfo=None), tz)
    day = default_day
    if days:
        value = days[0]
        offsets = {"вчера": -1, "сегодня": 0, "завтра": 1, "послезавтра": 2}
        if value == "к пятнице":
            day = today + timedelta(days=(4 - today.weekday()) % 7)
        elif value in offsets:
            day = today + timedelta(days=offsets[value])
        elif "." in value:
            day = datetime.strptime(value, "%d.%m.%Y").date()
        else:
            day = date.fromisoformat(value)
    remaining = re.sub(HOUR, "", re.sub(DAY, "", text))
    if len(times) > 1 or re.search(VAGUE, remaining) or re.search(r"\d:", remaining):
        raise Clarify(day)
    if times:
        if day is None:
            raise Clarify()
        try:
            hour = time.fromisoformat(times[0].zfill(5))
        except ValueError:
            raise Clarify(day) from None
        return local_time(datetime.combine(day, hour), tz)
    return day


def parse_schedule(
    text: str, created: datetime, zone: str, now: datetime
) -> dict[str, object]:
    tz = ZoneInfo(zone)
    main, *extra = re.split(r"\bнапомни(?:ть)?\b", text.lower())
    try:
        due = parse_when(main, created, tz)
        if due is None:
            if extra:
                raise Clarify()
            return {}
        day = due.date() if isinstance(due, datetime) else due
        exact = isinstance(due, datetime)
        rules = ["due"] if exact else []
        if isinstance(due, datetime):
            if due.astimezone(UTC) < now.astimezone(UTC):
                raise Clarify(day, past=True)
            plain = due.replace(tzinfo=None)
            value = plain.isoformat(timespec="seconds" if plain.second else "minutes")
        else:
            if due < now.astimezone(tz).date():
                raise Clarify(day, past=True)
            value = due.isoformat()
            if "к пятнице" in re.findall(DAY, main):
                rules.extend(("prior_digest", "digest"))
        for item in extra:
            reminder = parse_when(item, created, tz, day)
            if not isinstance(reminder, datetime):
                raise Clarify(day)
            if reminder.astimezone(UTC) < now.astimezone(UTC):
                raise Clarify(day, past=True)
            rules.append(reminder.astimezone(UTC).isoformat())
    except Clarify:
        raise
    except (ValueError, OverflowError):
        raise Clarify() from None
    result: dict[str, object] = {"due": value, "timezone": zone}
    if rules:
        result["reminders"] = rules
    return result
