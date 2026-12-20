import re
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from second_brain.dates import Clarify, parse_when
from second_brain.personal_time import DEFAULT_CLOCK, PersonalClock, unquoted


def split_reminders(text: str) -> tuple[str, str]:
    text = unquoted(text)
    match = re.search(r"\bнапомни(?:ть)?\b", text, re.IGNORECASE)
    if not match or not text[: match.start()].strip():
        return text, ""
    return text[: match.start()], text[match.end() :].lower().strip()


def relative_rule(part: str) -> str | None:
    labels = {"в срок": "due", "накануне": "prior_digest", "в день срока": "digest"}
    if part in labels:
        return labels[part]
    if re.fullmatch(r"в день срока в (?:[01]\d|2[0-3]):[0-5]\d", part):
        return "on_day " + part[-5:]
    if days := re.fullmatch(r"за ([1-9]\d{0,3}|два|три) (?:день|дня|дней)", part):
        n = {"два": "2", "три": "3"}.get(days[1], days[1])
        return "prior_digest" if n == "1" else f"days_before {n}"
    advance = re.fullmatch(
        r"за\s+(?:(\d{1,5}|два|две|три|один|одну)\s+)?(час(?:а|ов)?|минут[уы]?|сутки)",
        part,
    )
    if not advance:
        return None
    number, unit = advance.groups()
    count = (
        int(number)
        if number and number.isdigit()
        else {"два": 2, "две": 2, "три": 3}.get(number, 1)
    )
    if not count:
        raise ValueError("Invalid advance")
    minutes = count * (1440 if unit == "сутки" else 60 if unit.startswith("час") else 1)
    return f"before {minutes}"


def parts(text: str) -> list[str]:
    return [
        item.removeprefix("напомни ").strip().rstrip(".")
        for item in re.split(r"\s+и\s+|,\s*|\s+напомни(?:ть)?\s+", text.lower())
    ]


def is_relative_rule(rule: str) -> bool:
    return rule in ("due", "prior_digest", "digest") or bool(
        re.fullmatch(
            r"on_day (?:[01]\d|2[0-3]):[0-5]\d|days_before [1-9]\d{0,3}|before [1-9]\d{0,8}",
            rule,
        )
    )


def needs_hour(rule: str) -> bool:
    return rule == "due" or rule.startswith("before ")


class ReminderQuestion(Clarify):
    def __init__(
        self, items: list[str], index: int, choices: tuple[str, ...] = ()
    ) -> None:
        self.items = items
        self.index = index
        super().__init__(
            prompt=f"Уточните напоминание №{index + 1}. Срок задачи сохраню.",
            choices=choices,
        )


def correct_reminder(items: list[str], index: int, answer: str) -> str:
    main, replacement = split_reminders(answer)
    items[index] = replacement or main
    return ", ".join(items)


def requested_rules(
    text: str,
    due: date,
    created: datetime,
    zone: str,
    now: datetime,
    *,
    next_week: bool = False,
    clock: PersonalClock = DEFAULT_CLOCK,
) -> list[str]:
    day = due.date() if isinstance(due, datetime) else due
    rules = []
    items = parts(text)
    for index, part in enumerate(items):
        try:
            rule = relative_rule(part)
            if rule is None:
                moment = parse_when(
                    part, created, ZoneInfo(zone), day, next_week=next_week, clock=clock
                )
                if not isinstance(moment, datetime) or moment.astimezone(UTC) < now:
                    raise ValueError
                rule = moment.astimezone(UTC).isoformat()
        except Clarify as error:
            raise ReminderQuestion(items, index, error.choices) from None
        except (ValueError, OverflowError):
            raise ReminderQuestion(items, index) from None
        if needs_hour(rule) and not isinstance(due, datetime):
            raise Clarify(day)
        rules.append(rule)
    return list(dict.fromkeys(rules))


CATEGORIES = {
    "встреча": r"встреч[аиуе]|встретиться",
    "врач": r"врач[уа]?|стоматолог[уа]?|при[её]м у доктора",
    "поездка": r"поездк[аиуе]|поезд|поехать",
    "перелёт": r"перел[её]т|рейс|вылет|улететь",
    "оплата": r"(?:оплатить|оплат[ау]|заплатить за)\s+сч[её]т[аов]*",
    "день рождения": r"д(?:ень|ня|ню) рождения",
    "звонок": r"звонок|созвон|(?:по|пере)?звонить",
    "покупка": r"покупк[аиуе]|купить",
}

MEETING = ["before 1440", "before 60", "due"]
TRAVEL = ["before 1440", "before 180"]
DEFAULTS = {
    "крайний срок": ["prior_digest", "digest", "due"],
    "встреча": MEETING,
    "врач": MEETING,
    "поездка": TRAVEL,
    "перелёт": TRAVEL,
    "оплата": ["prior_digest", "digest"],
    "день рождения": ["prior_digest", "on_day 09:00"],
    "звонок": ["due"],
    "покупка": ["due"],
}


def categories(text: str) -> list[str]:
    return [
        label
        for label, pattern in CATEGORIES.items()
        if re.search(rf"\b(?:{pattern})\b", text, re.IGNORECASE)
    ]
