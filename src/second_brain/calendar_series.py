import re
from calendar import monthrange
from collections.abc import Iterator
from datetime import date, timedelta

from second_brain.dates import (
    MONTH,
    MONTH_NUMBER,
    NATURAL_DAY,
    Clarify,
    option_label,
)
from second_brain.personal_time import CLOCK

CALENDAR = {
    "biweekly": "каждый второй понедельник",
    "monthly": "ежемесячно",
    "quarterly": "каждый квартал",
    "yearly": "ежегодно",
    "month_end": "последний день месяца",
    "first_friday": "первая пятница месяца",
}
RULES = {
    "biweekly": r"каждый второй понедельник",
    "monthly": r"(?:каждое|каждого) (\d{1,2})(?:-е|-го| числ[оа])?",
    "quarterly": r"каждый квартал|ежеквартально",
    "yearly": rf"(?:каждый год|ежегодно)(?: (\d{{1,2}})(?:-го)?\s*({MONTH}))?",
    "month_end": r"(?:в )?последний день (?:каждого )?месяца",
    "first_friday": r"(?:в )?первую пятницу (?:каждого )?месяца",
}
MISSING = {
    "last": "Последний день месяца",
    "skip": "Пропустить",
    "next": "Первое число следующего месяца",
}


def choice_label(value: str) -> str:
    if value.startswith("через "):
        return "Подтвердить срок"
    return MISSING.get(value.partition(" ")[0]) or option_label(value)


def ask_missing(start: str = "") -> Clarify:
    return Clarify(
        prompt="Что делать, если в месяце нет нужного числа? Выберите правило для этой серии.",
        choices=tuple(f"{key} {start}".strip() for key in MISSING),
    )


def ask_start(rule: str, today: date) -> Clarify:
    monday = rule == "biweekly"
    start = today + timedelta(days=(-today.weekday()) % 7) if monday else today
    following = start + timedelta(days=7 if monday else 1)
    return Clarify(
        prompt="Выберите понедельник для начала серии."
        if monday
        else "Выберите начало серии.",
        choices=(start.isoformat(), following.isoformat()),
    )


def short_month_possible(rule: str, due: date) -> bool:
    if rule == "monthly":
        return due.day > 28
    if rule == "yearly":
        return due.month == 2 and due.day == 29
    # A quarterly series needs a February rule only if its cycle includes February.
    return rule == "quarterly" and (
        due.day == 31 or due.month % 3 == 2 and due.day > 28
    )


def validate_calendar(props: dict[str, object]) -> None:
    rule = str(props["repeat"])
    first = date.fromisoformat(str(props["due"])[:10])
    choice = props.get("missing_date")
    if choice is not None and choice not in MISSING:
        raise ValueError("Invalid missing date policy")
    if rule == "biweekly" and first.weekday():
        raise ValueError("Inconsistent Monday")
    if rule in ("monthly", "yearly") and (choice or "month_day" in props):
        number = props.get("month_day")
        if (
            not choice
            or type(number) is not int
            or number not in (29, 30, 31)
            or (rule == "yearly" and number != 29)
        ):
            raise ValueError("Invalid nominal calendar day")
    elif short_month_possible(rule, first) and not choice:
        raise ValueError("Missing calendar choice")


def calendar_dates(
    rule: str, origin: date, since: date, props: dict[str, object]
) -> Iterator[date]:
    if rule == "biweekly":
        for ordinal in range(origin.toordinal(), date.max.toordinal() + 1, 14):
            if ordinal >= since.toordinal():
                yield date.fromordinal(ordinal)
        return
    # Advance the nominal month independently of the resolved occurrence.
    step = {"yearly": 12, "quarterly": 3}.get(rule, 1)
    missing = props.get("missing_date")
    month = 2 if rule == "yearly" and missing else origin.month
    for index in range(origin.year * 12 + month - 1, 10000 * 12, step):
        year, offset = divmod(index, 12)
        weekday, length = monthrange(year, offset + 1)
        number = int(str(props.get("month_day", origin.day)))
        if rule == "first_friday":
            number = 1 + (4 - weekday) % 7
        elif rule == "month_end":
            number = length
        elif number > length:
            if missing == "skip":
                continue
            number = length + (missing == "next")
        resolved = date(year, offset + 1, 1) + timedelta(days=number - 1)
        if resolved >= since:
            yield resolved


def calendar_start(
    phrase: str, today: date, correction: str | None
) -> tuple[dict[str, object], str] | None:
    for rule, pattern in RULES.items():
        match = re.search(rf"\b(?:{pattern})\b", phrase)
        if not match:
            continue
        remaining = phrase[: match.start()] + " " + phrase[match.end() :]
        props: dict[str, object] = {"repeat": rule}
        answer = (correction or "").strip().lower()
        choice, _, start = answer.partition(" ")
        for key, label in MISSING.items():
            if answer == label.lower():
                choice, start = key, ""
        if choice in MISSING:
            props["missing_date"] = choice
            answer = start
        if rule in ("quarterly", "biweekly") or (rule == "yearly" and not match[1]):
            if answer:
                hour = re.search(CLOCK, remaining)
                remaining = answer
                if hour and not re.search(CLOCK, remaining):
                    remaining += " " + hour[0]
            if not re.search(NATURAL_DAY, remaining):
                raise ask_start(rule, today)
            return props, remaining
        if answer and re.search(CLOCK, answer):
            remaining = re.sub(NATURAL_DAY, "", answer)
        origin = today
        if rule in ("monthly", "yearly"):
            number = int(match[1])
            month = MONTH_NUMBER[match[2]] if rule == "yearly" else 1
            if not 1 <= number <= monthrange(2000, month)[1]:
                raise Clarify(invalid_date=True)
            if number > 28 and (rule == "monthly" or month == 2):
                if not props.get("missing_date"):
                    raise ask_missing(remaining.strip() if answer else "")
                props["month_day"] = number
            origin = date(
                today.year, month, min(number, monthrange(today.year, month)[1])
            )
        first = next(calendar_dates(rule, origin, today, props))
        return props, f"{first} {remaining}"
    return None
