import re
from calendar import monthrange
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from second_brain.personal_time import (
    CLOCK,
    DEFAULT_CLOCK,
    MONTHS,
    SPOKEN,
    WEEKDAYS,
    PersonalClock,
    clock_time,
    normalized,
)


class Clarify(ValueError):
    def __init__(
        self,
        day: date | None = None,
        *,
        past: bool = False,
        repeat: bool = False,
        invalid_date: bool = False,
        hour: time | None = None,
        choices: tuple[str, ...] = (),
        reason: str = "",
        prompt: str = "",
    ) -> None:
        self.choices = choices
        self.known = day.isoformat() if day else (f"{hour:%H:%M}" if hour else None)
        if prompt:
            super().__init__(prompt)
            return
        if repeat:
            super().__init__(
                "Уточните повтор в ответе, например «каждый день» или «по понедельникам в 09:00»"
            )
            return
        if past:
            reason = "Срок или напоминание уже прошли. "
        if invalid_date:
            reason = "Такой даты нет. "
            if hour:
                reason += f"Сохраню время {hour:%H:%M}. "
        if choices and not reason:
            reason = "Выберите день. "
        label = f" ({day:%d.%m.%Y})" if day else ""
        super().__init__(f"{reason}Уточните дату или время задачи{label}")


def local_time(value: datetime, zone: ZoneInfo) -> datetime:
    local = value.replace(tzinfo=zone, fold=0)
    if value.tzinfo or local.utcoffset() != local.replace(fold=1).utcoffset():
        # Both gaps and folds have different offsets for the two choices.
        raise Clarify(
            value.date(),
            reason="При переводе часов это время пропущено или встречается дважды. ",
        )
    return local


DAY = r"\b(?:к пятнице|послезавтра|завтра|сегодня|вчера|\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4})\b"
MONTH_NUMBER = {
    alias: number for number, name in enumerate(MONTHS, 1) for alias in (name, name[:3])
}
MONTH_NUMBER.update({"сент": 9, "нояб": 11, "май": 5})
MONTH = "|".join(MONTH_NUMBER)
ORDINAL = r"\d{1,2}(?:-го| числа| число)(?: (?:этого|следующего) месяца)?"
MONTH_DAY = rf"\d{{1,2}}(?:-го)?\s*(?:{MONTH})(?: \d{{4}})?|\d{{1,2}}\.\d{{1,2}}"
SHORT_DAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
WEEKDAY_NUMBER = {
    name: index
    for names in (
        SHORT_DAYS,
        WEEKDAYS,
    )
    for index, name in enumerate(names)
}
WEEKDAY = rf"(?:в |во )?(?:(?:ближайш(?:ий|ую|ее)|следующ(?:ий|ую|ее)|эт(?:у|от|о)) )?(?:{'|'.join(WEEKDAY_NUMBER)})"
WEEK_EDGE = r"в (?:начале|конце) следующей недели"
PERIOD = r"на следующей неделе|в выходные"
NATURAL_DAY = rf"(?:{DAY}|\b(?:{MONTH_DAY}|{ORDINAL}|последний день (?:этого )?месяца|{WEEK_EDGE}|{WEEKDAY}|{PERIOD})\b)"
INTERVAL = r"\bчерез\s+(?:(\d{1,5}|два|две|один|одну)\s+)?(час(?:а|ов)?|минут[уы]?|недел[июь]|пол\s?часа|полтора часа)\b"
VAGUE = r"\b(?:вечером|утром|днём|днем|ночью|позже|через|скоро|на днях|в \d{1,2}(?!:)|\d{1,2}[./]\d{1,2})\b"


def nearest_day(number: int, sent: datetime, hour: time | None) -> date:
    if not 1 <= number <= 31:
        raise Clarify(invalid_date=True)
    month = sent.date().replace(day=1)
    while True:
        length = monthrange(month.year, month.month)[1]
        if number <= length:
            day = month.replace(day=number)
            if (
                day > sent.date()
                or day == sent.date()
                and (hour is None or hour >= sent.time())
            ):
                return day
        month += timedelta(days=length)


def calendar_day(value: str, today: date, *, next_week: bool) -> date | None:
    offsets = {"вчера": -1, "сегодня": 0, "завтра": 1, "послезавтра": 2}
    if value in offsets:
        return today + timedelta(days=offsets[value])
    if re.fullmatch(WEEK_EDGE, value):
        monday = today + timedelta(days=7 - today.weekday())
        return monday + timedelta(days=4 if "конце" in value else 0)
    if re.fullmatch(WEEKDAY, value):
        distance = WEEKDAY_NUMBER[value.split()[-1]] - today.weekday()
        if "следующ" in value:
            distance = (distance if next_week else distance % 7) + 7
        elif not re.search(r"\bэт", value):
            distance %= 7
        return today + timedelta(days=distance)
    if value == "к пятнице":
        return today + timedelta(days=(4 - today.weekday()) % 7)
    if value.startswith("последний день "):
        return today.replace(day=monthrange(today.year, today.month)[1])
    if re.fullmatch(ORDINAL, value):
        if "месяца" not in value:
            return None
        if "следующего" in value:
            today = today.replace(day=1) + timedelta(days=31)
        return today.replace(day=int(value.split()[0].removesuffix("-го")))
    if match := re.fullmatch(rf"(\d{{1,2}})(?:-го)?\s*({MONTH})(?: (\d{{4}}))?", value):
        return date(int(match[3] or today.year), MONTH_NUMBER[match[2]], int(match[1]))
    if "." in value:
        if value.count(".") == 1:
            value = f"{value}.{today.year}"
        return datetime.strptime(value, "%d.%m.%Y").date()
    return date.fromisoformat(value)


def day_option(day: date, hour: time | None) -> str:
    return day.isoformat() + (f" {hour:%H:%M}" if hour else "")


def option_label(value: str) -> str:
    day = date.fromisoformat(value[:10])
    label = f"{SHORT_DAYS[day.weekday()].capitalize()} {day:%d.%m}"
    return label + (" · " + value[11:] if len(value) > 10 else "")


def period_options(value: str, today: date, hour: time | None) -> tuple[str, ...]:
    monday = today + timedelta(days=7 - today.weekday())
    if value == "в выходные":
        start = today if today.weekday() == 6 else monday - timedelta(days=2)
        count = (monday - start).days
    else:
        start, count = monday, 7
    return tuple(
        day_option(start + timedelta(days=offset), hour) for offset in range(count)
    )


def with_known_part(text: str, known: str | None) -> str:
    value = normalized(text)
    if not known:
        return text
    has_day = re.search(NATURAL_DAY, value) or re.search(
        rf"{WITHIN}|{DEADLINE_DAY}|до конца месяца", value
    )
    has_time = re.search(EVENT, value) or re.search(
        CLOCK, re.sub(NATURAL_DAY, "", value)
    )
    if len(known) == 5:
        if has_day and not has_time:
            return f"{text} {known}"
    elif has_time and not has_day:
        return f"{known[:10]} {text}"
    return text


def parse_when(
    text: str,
    created: datetime,
    tz: ZoneInfo,
    default_day: date | None = None,
    *,
    next_week: bool = False,
    clock: PersonalClock = DEFAULT_CLOCK,
) -> date | None:
    today = created.astimezone(tz).date()
    text = normalized(text)
    if re.search(r"\b\d+\.\d+\.(?!\d{4}\b)\d+\b|\b\d{3,}(?:-го| числ[ао])\b", text):
        raise Clarify(invalid_date=True)
    if re.search(r"\bв полночь с[о]? ", text):
        names = (
            "понедельника",
            "вторника",
            "среды",
            "четверга",
            "пятницы",
            "субботы",
            "воскресенья",
        )
        match = re.search(r"\bв полночь со? (" + "|".join(names) + r")\b", text)
        if not match:
            raise Clarify(reason="Неясно, какие сутки имеются в виду. ")
        start = today + timedelta(days=(names.index(match[1]) - today.weekday()) % 7)
        end = start + timedelta(days=1)
        midnight = clock_time("в полночь", clock)
        raise Clarify(
            reason=f"Полночь в начале {start:%d.%m.%Y} или {end:%d.%m.%Y}? ",
            choices=(day_option(start, midnight), day_option(end, midnight)),
        )
    days = re.findall(NATURAL_DAY, text)
    without_dates = re.sub(NATURAL_DAY, "", text)
    without_dates = re.sub(
        rf"({CLOCK}) или (\d{{1,2}})\b(?!:)", r"\1 или в \2", without_dates
    )
    times = re.findall(CLOCK, without_dates)
    intervals = re.findall(INTERVAL, text)
    if len(days) + len(intervals) > 1:
        raise Clarify()
    if intervals:
        if times or re.search(
            r"\b\d+ (?:час\w*|минут\w*|недел\w*)\b", re.sub(INTERVAL, "", text)
        ):
            raise Clarify()
        n, unit = intervals[0]
        count = int(n) if n.isdigit() else 2 if n in ("два", "две") else 1
        if unit.startswith("недел"):
            return today + timedelta(weeks=count)
        if unit.startswith("пол"):
            if n:
                raise Clarify()
            count = 90 if unit == "полтора часа" else 30
        elif unit.startswith("час"):
            count *= 60
        delta = timedelta(minutes=count)
        moment = (created.astimezone(UTC) + delta).astimezone(tz)
        return local_time(moment.replace(tzinfo=None), tz)
    day = default_day
    hour = None
    if len(times) == 1:
        try:
            hour = clock_time(times[0], clock)
        except ValueError:
            pass
    period = days and re.fullmatch(PERIOD, days[0])
    if days and not period:
        try:
            day = calendar_day(days[0], today, next_week=next_week)
            if day is None:
                day = nearest_day(
                    int(re.findall(r"\d+", days[0])[0]), created.astimezone(tz), hour
                )
        except (ValueError, OverflowError):
            raise Clarify(invalid_date=True, hour=hour) from None
    if re.search(
        r"\bв \d{1,2} (?:час(?:а|ов)? )?(?:\d{1,2}|тридцать|сорок|пятьдесят|шестьдесят|"
        + "|".join(SPOKEN)
        + r")\b",
        without_dates,
    ):
        raise Clarify(day, reason="Проверьте часы и минуты. ")
    remaining = re.sub(CLOCK, "", without_dates)
    if len(times) > 1:
        options = []
        if not period and len(times) == 2 and "или" in remaining:
            sent = created.astimezone(tz)
            for value in times:
                try:
                    candidate = clock_time(value, clock)
                    target = day or today + timedelta(days=candidate <= sent.time())
                    moment = local_time(datetime.combine(target, candidate), tz)
                except ValueError:
                    continue
                option = day_option(target, candidate)
                if moment >= sent and option not in options:
                    options.append(option)
        raise Clarify(
            day, reason="Указано несколько вариантов времени. ", choices=tuple(options)
        )
    if re.search(VAGUE, remaining) or re.search(
        r"\d:|\b(?:в|до|к) \d{3,}\b", remaining
    ):
        raise Clarify(day)
    if times and hour is None:
        raise Clarify(day, reason="Такого времени нет. ")
    if hour and day is None and not days:
        day = today + timedelta(days=hour <= created.astimezone(tz).time())
    if period:
        raise Clarify(choices=period_options(days[0], today, hour))
    if day and hour:
        return local_time(datetime.combine(day, hour), tz)
    return day


ENDPOINT = r"\d{1,2}(?::\d{2})?(?: (?:утра|дня|вечера|ночи))?"
EVENT = rf"\b(?:с ({ENDPOINT}) (?:до|по) ({ENDPOINT})|(\d{{1,2}}:\d{{2}})\s*[–—-]\s*(\d{{1,2}}:\d{{2}}))\b(?!:)"

WITHIN = r"\bв течение (?:\d{1,4}|одного|двух|тр[её]х) (?:дня|дней)\b"
DEADLINE_DAYS = {
    form: day
    for day, forms in zip(
        WEEKDAYS,
        (
            ("понедельника", "понедельнику"),
            ("вторника", "вторнику"),
            ("среды", "среде"),
            ("четверга", "четвергу"),
            ("пятницы", "пятнице"),
            ("субботы", "субботе"),
            ("воскресенья", "воскресенью"),
        ),
        strict=True,
    )
    for form in forms
}
DEADLINE_DAY = rf"\b(?:до|к|не позднее) ({'|'.join(DEADLINE_DAYS)})\b"
BOUNDARY = rf"\b(?:до|к|не позднее) (?:{NATURAL_DAY}|{CLOCK}|конца месяца|концу дня|обеда|\d{{1,2}}\b)"


def has_deadline(text: str) -> bool:
    return bool(
        re.search(
            rf"{WITHIN}|{BOUNDARY}|{DEADLINE_DAY}", re.sub(EVENT, "", normalized(text))
        )
    )


def deadline_phrase(text: str, today: date) -> str:
    def after_days(match: re.Match[str]) -> str:
        value = match[0].split()[2].replace("ё", "е")
        count = (
            int(value)
            if value.isdigit()
            else {"одного": 1, "двух": 2, "трех": 3}[value]
        )
        return (today + timedelta(days=count)).isoformat()

    text = re.sub(DEADLINE_DAY, lambda m: DEADLINE_DAYS[m[1]], text)
    text = re.sub(WITHIN, after_days, text)
    text = text.replace("до конца месяца", "последний день месяца")
    return re.sub(
        r"\b(?:до|к|не позднее) (\d{1,2})\b(?![.:]|-го| (?:числ[ао]|" + MONTH + r")\b)",
        r"в \1",
        text,
    )


def keep_interval(original: str, correction: str) -> str:
    """Retain the event boundaries while choosing a calendar day."""
    intervals = re.findall(EVENT, normalized(original))
    value = normalized(correction)
    if (
        len(intervals) != 1
        or re.search(EVENT, value)
        or not re.search(NATURAL_DAY, value)
    ):
        return correction
    start, end = [part for part in intervals[0] if part]
    if selected := re.fullmatch(r"(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2})", value):
        return f"{selected[1]} с {selected[2]} до {end}"
    if not re.search(CLOCK, value):
        return f"{correction} с {start} до {end}"
    return correction


def parse_schedule(
    text: str,
    created: datetime,
    zone: str,
    now: datetime,
    *,
    next_week: bool = False,
    clock: PersonalClock = DEFAULT_CLOCK,
) -> dict[str, object]:
    tz = ZoneInfo(zone)
    main, *extra = re.split(
        r"\bнапомни(?:ть)?\b", normalized(text).removeprefix("напомни ")
    )
    try:
        event = re.search(EVENT, main)
        if event:
            if re.search(EVENT, main[event.end() :]):
                known_day = parse_when(
                    re.sub(EVENT, "", main),
                    created,
                    tz,
                    next_week=next_week,
                    clock=clock,
                )
                raise Clarify(known_day, reason="Указано несколько интервалов. ")
            start, end = event.groups()[:2] if event[1] else event.groups()[2:]
            main = main[: event.start()] + "в " + start + main[event.end() :]
        deadline = has_deadline(main)
        if deadline:
            main = deadline_phrase(main, created.astimezone(tz).date())
        due = parse_when(main, created, tz, next_week=next_week, clock=clock)
        if due is None:
            if extra or deadline:
                raise Clarify()
            return {}
        day = due.date() if isinstance(due, datetime) else due
        local_now = now.astimezone(tz)
        if day < local_now.date():
            hour = due.time() if isinstance(due, datetime) else None
            suggestion = nearest_day(day.day, local_now, hour)
            today = local_now.date()
            choices: tuple[str, ...] = (day_option(suggestion, hour),)
            if suggestion != today:
                choices += (
                    day_option(
                        today, hour if hour and hour >= local_now.time() else None
                    ),
                )
            raise Clarify(day, past=True, choices=choices)
        exact = isinstance(due, datetime)
        rules = ["due"] if exact else []
        if isinstance(due, datetime):
            if due.astimezone(UTC) < now.astimezone(UTC):
                raise Clarify(day, past=True)
            plain = due.replace(tzinfo=None)
            value = plain.isoformat(timespec="seconds" if plain.second else "minutes")
        else:
            value = due.isoformat()
            if deadline:
                rules.extend(("prior_digest", "digest"))
        for item in extra:
            reminder = parse_when(
                item, created, tz, day, next_week=next_week, clock=clock
            )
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
    if event:
        if deadline or not isinstance(due, datetime):
            raise Clarify(day)
        try:
            finish = local_time(
                datetime.combine(
                    day, clock_time(end if ":" in end else "в " + end, clock)
                ),
                tz,
            )
        except ValueError:
            raise Clarify(day, reason="Проверьте время окончания события. ") from None
        if finish <= due:
            raise Clarify(day, reason="Окончание должно быть позже начала. ")
        result["event_end"] = finish.replace(tzinfo=None).isoformat(timespec="minutes")
    if deadline:
        result["due_kind"] = "deadline"
    if rules:
        result["reminders"] = rules
    return result
