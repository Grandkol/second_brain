import re
from datetime import time
from typing import NamedTuple

PARTS = {
    "рано утром": "07:00",
    "утром": "09:00",
    "до обеда": "11:00",
    "в полдень": "12:00",
    "в обед": "13:00",
    "после обеда": "14:00",
    "днём": "15:00",
    "после работы": "19:00",
    "вечером": "20:00",
    "к концу дня": "21:00",
    "поздно вечером": "22:00",
    "перед сном": "23:00",
    "в полночь": "00:00",
}
HOUR = r"\b\d{1,2}:\d{2}\b"
SHORT = r"в (?:\d{1,2}|полтретьего)(?: час(?:а|ов)?)?(?: (?:утра|дня|вечера|ночи))?"
CLOCK = rf"(?:{HOUR}|\b(?:{SHORT}|{'|'.join(PARTS)}|днем)\b(?!:))"


class PersonalClock(NamedTuple):
    first: int = 1
    last: int = 7
    parts: dict[str, str] | None = None

    def part(self, name: str) -> str:
        return (self.parts or {}).get(name, PARTS[name])

    def change(self, name: str, value: str) -> "PersonalClock":
        if name == "часы":
            match = re.fullmatch(r"(\d{1,2})[-–](\d{1,2})", value)
            if not match or not 1 <= int(match[1]) <= int(match[2]) <= 11:
                raise ValueError
            return self._replace(first=int(match[1]), last=int(match[2]))
        if name not in PARTS or not re.fullmatch(r"\d{2}:\d{2}", value):
            raise ValueError
        time.fromisoformat(value)
        return self._replace(parts={**(self.parts or {}), name: value})

    def describe(self) -> str:
        lines = [
            f"К часам {self.first}–{self.last} без части суток прибавляю 12 часов.",
            "Изменить диапазон · /settings часы 1-7",
            "",
            *(f"{name.capitalize()} · {self.part(name)}" for name in PARTS),
            "Изменить время · /settings вечером 21:00",
        ]
        return "\n".join(lines)


DEFAULT_CLOCK = PersonalClock()


def clock_time(value: str, clock: PersonalClock) -> time:
    if value == "днем":
        value = "днём"
    if value in PARTS:
        return time.fromisoformat(clock.part(value))
    if ":" in value:
        return time.fromisoformat(value.zfill(5))
    _, number, *suffix = value.split()
    half = number == "полтретьего"
    hour = 2 if half else int(number)
    if suffix and suffix[-1] in ("утра", "дня", "вечера", "ночи"):
        if not 1 <= hour <= 12:
            raise ValueError
        hour = hour % 12 + (12 if suffix[-1] in ("дня", "вечера") else 0)
    elif clock.first <= hour <= clock.last and not number.startswith("0"):
        hour += 12
    return time(hour, 30 if half else 0)


SPELLING = {
    "завтро": "завтра",
    "сегодян": "сегодня",
    "понеделник": "понедельник",
    "декобря": "декабря",
    "черз": "через",
}


def normalized(text: str) -> str:
    words = " ".join(text.lower().split())
    return re.sub(r"\b[а-яё]+\b", lambda m: SPELLING.get(m[0], m[0]), words)
