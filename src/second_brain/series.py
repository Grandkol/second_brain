import re
from datetime import date, datetime, timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from second_brain.calendar_series import (
    CALENDAR,
    MISSING,
    ask_missing,
    ask_start,
    calendar_dates,
    calendar_start,
    short_month_possible,
    validate_calendar,
)
from second_brain.dates import (
    DAY,
    NATURAL_DAY,
    Clarify,
    local_time,
    parse_schedule,
)
from second_brain.personal_time import CLOCK, DEFAULT_CLOCK, PersonalClock
from second_brain.personal_time import normalized as normalize_text

DAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
WEEKDAY = (
    r"понедельник(?:ам)?",
    r"вторник(?:ам)?",
    r"сред(?:у|ам)",
    r"четверг(?:ам)?",
    r"пятниц(?:у|ам)",
    r"суббот(?:у|ам)",
    r"воскресень(?:е|ям)",
)
POLICIES = {
    "skip": "Продолжить расписание",
    "one": "Оставить один",
    "all": "Накопить все",
}


def parse_task_schedule(
    text: str,
    created: datetime,
    zone: str,
    now: datetime,
    correction: str | None = None,
    *,
    next_week: bool = False,
    clock: PersonalClock = DEFAULT_CLOCK,
) -> dict[str, object]:
    phrase = (correction or text).lower()
    today = created.astimezone(ZoneInfo(zone)).date()
    if calendar := calendar_start(normalize_text(text), today, correction):
        fields, remaining = calendar
        rule = str(fields["repeat"])
        properties = parse_schedule(
            remaining, created, zone, now, next_week=next_week, clock=clock
        )
        due = date.fromisoformat(str(properties["due"])[:10])
        if rule == "biweekly" and due.weekday():
            raise ask_start(rule, today)
        if short_month_possible(rule, due) and not fields.get("missing_date"):
            raise ask_missing(str(properties["due"]).replace("T", " "))
        if rule == "yearly" and fields.get("missing_date"):
            fields["month_day"] = 29
        properties.update(fields, series_id=str(uuid4()))
        return properties
    repeat = (
        r"\b(?:кажд\w+|еже\w+|раз в \w+|по будням|по (?:" + "|".join(WEEKDAY) + r"))\b"
    )
    if correction and not re.search(repeat, phrase) and re.search(repeat, text.lower()):
        original = re.split(r"\bнапомни(?:ть)?\b", text.lower())[0]
        phrase = re.sub(CLOCK, "", re.sub(DAY, "", original)) + " " + phrase
    if not re.search(repeat, phrase):
        return parse_schedule(
            phrase, created, zone, now, next_week=next_week, clock=clock
        )
    if correction:
        original = re.split(r"\bнапомни(?:ть)?\b", text.lower())[0]
        for pattern in (DAY, CLOCK):
            matches = re.findall(pattern, original)
            if len(matches) == 1 and not re.search(pattern, phrase):
                phrase = f"{matches[0]} {phrase}"
    weekdays = re.search(r"\bпо будням\b", phrase)
    six_days = re.search(r"\b(?:ежедневно|каждый день),? кроме воскресенья\b", phrase)
    if weekdays or six_days:
        days = list(DAYS[:5] if weekdays else DAYS[:6])
        daily = False
    else:
        days = [
            code
            for code, pattern in zip(DAYS, WEEKDAY, strict=True)
            if re.search(rf"\b{pattern}\b", phrase)
        ]
        daily = bool(re.search(r"\b(?:каждый день|ежедневно)\b", phrase))
    # The repeat rule already supplied its weekday(s) to the starting date.
    phrase = re.sub(r"\b(?:" + "|".join(WEEKDAY) + r")\b", "", phrase)
    if daily == bool(days) or re.search(
        r"\b(?:месяц\w*|год\w*|кажд\w+ (?:\d+|второй|вторую|две|три))\b", phrase
    ):
        raise Clarify(repeat=True)
    if not re.search(NATURAL_DAY, phrase):
        offset = (
            0 if daily else min((DAYS.index(d) - today.weekday()) % 7 for d in days)
        )
        phrase = f"{today + timedelta(days=offset)} {phrase}"
    properties = parse_schedule(
        phrase, created, zone, now, next_week=next_week, clock=clock
    )
    properties.update(series_id=str(uuid4()), repeat="daily" if daily else "weekly")
    if days:
        properties["weekdays"] = days
    return properties


def series_hint(props: dict[str, object], due: date | None = None) -> str:
    if "series_id" not in props:
        return ""
    policy = POLICIES.get(str(props.get("missed_policy")))
    label = policy or "Настройка не завершена. Выберите режим пропусков"
    days = strings(props, "weekdays")
    rule = ", ".join(DAY_NAMES[d] for d in days) if days else "ежедневно"
    rule = CALENDAR.get(str(props["repeat"]), rule)
    if props["repeat"] in CALENDAR:
        if props.get("missing_date"):
            rule += "\nЕсли даты нет · " + MISSING[str(props["missing_date"])]
        first = date.fromisoformat(str(props["due"])[:10])
        current = due.date() if isinstance(due, datetime) else due or first
        if current < date.max:
            following = calendar_dates(
                str(props["repeat"]), first, current + timedelta(days=1), props
            )
            if day := next(following, None):
                rule += f"\nСледующая дата по правилу · {day:%d.%m.%Y}"
    return f"\n\nСерия · {rule}\n{label}"


def strings(props: dict[str, object], field: str) -> list[str]:
    value = props.get(field, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError("Invalid series list")
    return value


def validate_local(value: str, zone: ZoneInfo) -> None:
    if len(value) == 10:
        date.fromisoformat(value)
    elif re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?", value):
        local_time(datetime.fromisoformat(value), zone)
    else:
        raise ValueError("Invalid local time")


def normalized(value: str) -> str:
    if len(value) == 10:
        return date.fromisoformat(value).isoformat()
    moment = datetime.fromisoformat(value)
    return moment.isoformat(timespec="seconds" if moment.second else "minutes")


def exception_map(props: dict[str, object]) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    unclear: set[str] = set()
    for value in strings(props, "exceptions"):
        original, kind, *args = value.split()
        zone = ZoneInfo(str(props["timezone"]))
        try:
            validate_local(original, zone)
        except Clarify:
            unclear.add(normalized(original))
        original = normalized(original)
        start = normalized(str(props["due"]))
        if original < start or original[10:] != start[10:]:
            raise ValueError("Inconsistent original occurrence")
        entry = result.setdefault(original, {})
        if (
            kind in entry
            or len(args) > 1
            or kind
            not in ("completed", "cancelled", "snoozed", "snoozed_from", "moved")
        ):
            raise ValueError("Invalid exception")
        if kind == "moved":
            if not args:
                raise ValueError("Invalid move")
            validate_local(args[0], zone)
            args[0] = normalized(args[0])
        elif (
            args
            and not datetime.fromisoformat(args[0]).tzinfo
            or kind in ("snoozed", "snoozed_from")
            and not args
        ):
            raise ValueError("Invalid timestamp")
        entry[kind] = args[0] if args else ""
    if any("moved" not in result[key] for key in unclear):
        raise ValueError("Missing move for clock transition")
    return result


def validate_series(props: dict[str, object]) -> None:
    if "series_id" not in props and "repeat" not in props:
        return
    UUID(str(props["series_id"]))
    days = strings(props, "weekdays")
    if (
        not props.get("due")
        or not props.get("timezone")
        or props["repeat"] not in ("daily", "weekly", *CALENDAR)
        or (props["repeat"] == "weekly") != bool(days)
        or any(day not in DAYS for day in days)
        or ("missed_policy" in props and props["missed_policy"] not in POLICIES)
    ):
        raise ValueError("Invalid series")
    if props["repeat"] in CALENDAR:
        validate_calendar(props)
    exception_map(props)
    periods(props)


DAY_NAMES = dict(zip(DAYS, ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"), strict=True))


def series_choices(props: dict[str, object]) -> dict[str, str]:
    days = strings(props, "weekdays")
    choices = {**POLICIES, "daily": "Ежедневно"}
    for code, label in DAY_NAMES.items():
        choices[code] = f"Только {label}"
        if days and code not in days:
            choices["+" + code] = f"Добавить {label}"
    return choices


def edit_series(
    props: dict[str, object], action: str, now: datetime
) -> dict[str, object]:
    days = strings(props, "weekdays")
    changes: dict[str, object] = {}
    if action in POLICIES:
        changes["missed_policy"] = action
    else:
        changes["repeat"] = "daily" if action == "daily" else "weekly"
        changes["weekdays"] = (
            []
            if action == "daily"
            else [*days, action[1:]]
            if action.startswith("+")
            else [action]
        )
    if "missed_policy" in props:
        history = strings(props, "series_history").copy()
        today = now.astimezone(ZoneInfo(str(props["timezone"]))).date()
        if not history or not history[-1].startswith(f"{today} "):
            rule = " ".join(days) if days else str(props["repeat"])
            history.append(f"{today} {props['missed_policy']} {rule}")
        changes["series_history"] = history
    return changes


def periods(props: dict[str, object]) -> list[tuple[date, str, str]]:
    result = []
    last = date.min
    for line in strings(props, "series_history"):
        end, policy, *days = line.split()
        through = date.fromisoformat(end)
        if (
            through <= last
            or policy not in POLICIES
            or not days
            or (
                " ".join(days) not in ("daily", *CALENDAR)
                and any(day not in DAYS for day in days)
            )
        ):
            raise ValueError("Invalid history")
        result.append((through, policy, " ".join(days)))
        last = through
    result.append(
        (
            date.max,
            str(props.get("missed_policy", "")),
            " ".join(strings(props, "weekdays")) or str(props["repeat"]),
        )
    )
    return result
