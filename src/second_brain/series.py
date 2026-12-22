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
    MONTH_DAY,
    NATURAL_DAY,
    ORDINAL,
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
HOURLY = r"\bкаждые (\d{1,3}) час(?:а|ов)? в течение недели\b"
AFTER_COMPLETION = (
    r"\bчерез (\d{1,3}|три|два|один) (?:день|дня|дней) после выполнения\b"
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
    source = normalize_text(text)
    interval = re.search(HOURLY, source)
    completion = re.search(AFTER_COMPLETION, source)
    until_done = re.search(r"\bпока не выполню\b", source)
    if match := interval or completion or until_done:
        if until_done:
            remaining, matched = re.subn(r"\b(?:каждый день|ежедневно)\b", "", source)
            if matched != 1 or completion or interval:
                raise Clarify(repeat=True)
            count = 1
        else:
            count = int({"один": "1", "два": "2", "три": "3"}.get(match[1], match[1]))
            if not count:
                raise Clarify(repeat=True)
            remaining = source[: match.start()] + " " + source[match.end() :]
        props = parse_schedule(
            correction or remaining,
            created,
            zone,
            now,
            next_week=next_week,
            clock=clock,
        )
        if completion and "due" in props:
            props.update(
                series_id=str(uuid4()),
                repeat="completion",
                interval_days=count,
                missed_policy="one",
            )
            props.setdefault("reminders", ["due"])
            return props
        if "T" not in str(props.get("due", "")):
            day = date.fromisoformat(str(props.get("due", today)))
            choices = tuple(
                f"{day + timedelta(days=n)} {hour}:00"
                for n in range(2)
                for hour in ("09", "18")
                if f"{day + timedelta(days=n)} {hour}:00"
                >= now.astimezone(ZoneInfo(zone)).strftime("%Y-%m-%d %H:%M")
            )
            raise Clarify(
                day,
                prompt="Выберите начало серии или ответьте датой и временем.",
                choices=choices,
            )
        if until_done:
            props.update(
                series_id=str(uuid4()), repeat="until_done", missed_policy="one"
            )
            return props
        start = datetime.fromisoformat(str(props["due"]))
        props.update(
            series_id=str(uuid4()),
            repeat="hourly",
            interval_hours=count,
            until=(start + timedelta(days=7)).isoformat(timespec="minutes"),
        )
        return props
    if calendar := calendar_start(source, today, correction):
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
        # Keep recurrence weekdays, but a full correction replaces the start date.
        dates = (
            rf"{DAY}|\b(?:{MONTH_DAY}|{ORDINAL})\b"
            if re.search(NATURAL_DAY, phrase)
            else DAY
        )
        phrase = re.sub(CLOCK, "", re.sub(dates, "", original)) + " " + phrase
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
    if props["repeat"] == "until_done":
        rule = "ежедневное напоминание до выполнения или отмены"
        label = "Только одно открытое поручение"
    if props["repeat"] == "completion":
        rule = f"через {props['interval_days']} дн. после выполнения"
        label = "Только одно открытое поручение"
    if props["repeat"] == "hourly":
        start = datetime.fromisoformat(str(props["due"]))
        end = datetime.fromisoformat(str(props["until"]))
        rule = f"каждые {props['interval_hours']} ч\nНачало · {start:%d.%m.%Y %H:%M}\nДо {end:%d.%m.%Y %H:%M} (не включая)"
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
    for beginning, until in pauses(props)[-2:]:
        label += f"\nПауза · с {beginning:%d.%m.%Y %H:%M} до {until:%d.%m.%Y %H:%M}"
    for key, entry in sorted(exception_map(props).items())[-4:]:
        original = display_local(key)
        if "skipped" in entry:
            label += f"\n{original} · пропущен"
        elif "moved" in entry:
            label += f"\n{original} → {display_local(entry['moved'])}"
    return f"\n\nСерия · {rule}\n{label}"


def display_local(key: str) -> str:
    return datetime.fromisoformat(key).strftime(
        "%d.%m.%Y %H:%M" if "T" in key else "%d.%m.%Y"
    )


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
        if (original < start and props["repeat"] != "completion") or (
            props["repeat"] not in ("hourly", "completion")
            and original[10:] != start[10:]
        ):
            raise ValueError("Inconsistent original occurrence")
        entry = result.setdefault(original, {})
        if (
            kind in entry
            or len(args) > 1
            or kind
            not in (
                "completed",
                "cancelled",
                "skipped",
                "snoozed",
                "snoozed_from",
                "moved",
            )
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


def completion_chain(
    props: dict[str, object], changes: dict[str, dict[str, str]]
) -> set[str]:
    key = normalized(str(props["due"]))
    chain = {key}
    zone = ZoneInfo(str(props["timezone"]))
    while "completed" in changes.get(key, {}):
        finished = datetime.fromisoformat(changes[key]["completed"]).astimezone(zone)
        following = finished.replace(tzinfo=None, microsecond=0) + timedelta(
            days=int(str(props["interval_days"]))
        )
        key = normalized(following.isoformat())
        if key in chain:
            raise ValueError("Repeated completion")
        chain.add(key)
    if changes.keys() - chain:
        raise ValueError("Unknown completion")
    return chain


def within_series(props: dict[str, object], local: datetime) -> bool:
    return props.get("repeat") != "hourly" or datetime.fromisoformat(
        str(props["due"])
    ) <= local.replace(tzinfo=None) < datetime.fromisoformat(str(props["until"]))


def pauses(props: dict[str, object]) -> list[tuple[datetime, datetime]]:
    result = []
    for line in strings(props, "pauses"):
        beginning, until = line.split()
        start, end = datetime.fromisoformat(beginning), datetime.fromisoformat(until)
        if start.tzinfo or end.tzinfo or start >= end:
            raise ValueError("Invalid pause")
        result.append((start, end))
    return sorted(result)


def paused(props: dict[str, object], day: date) -> bool:
    local = (
        day.replace(tzinfo=None)
        if isinstance(day, datetime)
        else datetime.combine(day, datetime.min.time())
    )
    return any(start <= local < end for start, end in pauses(props))


def validate_series(props: dict[str, object]) -> None:
    if "series_id" not in props and "repeat" not in props:
        return
    UUID(str(props["series_id"]))
    days = strings(props, "weekdays")
    if (
        not props.get("due")
        or not props.get("timezone")
        or props["repeat"]
        not in ("daily", "weekly", "hourly", "completion", "until_done", *CALENDAR)
        or (props["repeat"] == "weekly") != bool(days)
        or any(day not in DAYS for day in days)
        or ("missed_policy" in props and props["missed_policy"] not in POLICIES)
    ):
        raise ValueError("Invalid series")
    if props["repeat"] in CALENDAR:
        validate_calendar(props)
    if props["repeat"] == "hourly":
        hours = props["interval_hours"]
        start, end = (
            value.isoformat() if isinstance(value, datetime) else str(value)
            for value in (props["due"], props["until"])
        )
        validate_local(end, ZoneInfo(str(props["timezone"])))
        if (
            type(hours) is not int
            or not 1 <= hours <= 999
            or "T" not in start
            or "T" not in end
            or not timedelta()
            < datetime.fromisoformat(end) - datetime.fromisoformat(start)
            <= timedelta(days=7)
        ):
            raise ValueError("Invalid hourly series")
    changes = exception_map(props)
    if props["repeat"] == "hourly":
        for key, entry in changes.items():
            for value in (key, entry.get("moved", key)):
                if "T" not in value or not within_series(
                    props, datetime.fromisoformat(value)
                ):
                    raise ValueError("Occurrence outside interval")
    if props["repeat"] == "completion":
        count = props["interval_days"]
        if (
            type(count) is not int
            or not 1 <= count <= 999
            or props.get("missed_policy") != "one"
        ):
            raise ValueError("Invalid completion interval")
        completion_chain(props, changes)
    periods(props)
    pauses(props)


DAY_NAMES = dict(zip(DAYS, ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"), strict=True))


def series_choices(props: dict[str, object]) -> dict[str, str]:
    days = strings(props, "weekdays")
    if props["repeat"] == "hourly":
        return {**POLICIES, **{f"hours{n}": f"Каждые {n} ч" for n in (4, 6, 8, 12, 24)}}
    choices = {**POLICIES, "daily": "Ежедневно"}
    for code, label in DAY_NAMES.items():
        choices[code] = f"Только {label}"
        if days and code not in days:
            choices["+" + code] = f"Добавить {label}"
    return choices


def edit_series(
    props: dict[str, object], action: str, through: date
) -> dict[str, object]:
    days = strings(props, "weekdays")
    changes: dict[str, object] = {}
    if action in POLICIES:
        changes["missed_policy"] = action
    elif action.startswith("hours"):
        changes["interval_hours"] = int(action[5:])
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
        history = []
        for end, policy, rule in periods(props):
            history.append(f"{min(through, end)} {policy} {rule}")
            if end >= through:
                break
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
                and not (
                    props["repeat"] == "hourly"
                    and re.fullmatch(r"hourly [1-9]\d{0,2}", " ".join(days))
                )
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
            f"hourly {props['interval_hours']}"
            if props["repeat"] == "hourly"
            else " ".join(strings(props, "weekdays")) or str(props["repeat"]),
        )
    )
    return result
