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
HOUR = r"\b\d{1,2}:\d{2}(?: (?:утра|дня|вечера|ночи))?\b"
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
    number, *suffix = value.removeprefix("в ").split()
    if ":" in number:
        precise = time.fromisoformat(number.zfill(5))
        if not suffix:
            return precise
        hour, minute = precise.hour, precise.minute
    elif number == "полтретьего":
        hour, minute = 2, 30
    else:
        hour, minute = int(number), 0
    if suffix and suffix[-1] in ("утра", "дня", "вечера", "ночи"):
        if not 1 <= hour <= 12:
            raise ValueError
        hour = hour % 12 + (12 if suffix[-1] in ("дня", "вечера") else 0)
    elif clock.first <= hour <= clock.last and not number.startswith("0"):
        hour += 12
    return time(hour, minute)


MONTHS = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)
WEEKDAYS = (
    "понедельник",
    "вторник",
    "среду",
    "четверг",
    "пятницу",
    "субботу",
    "воскресенье",
)

SPELLING = {
    "завт": "завтра",
    "завтро": "завтра",
    "сегодян": "сегодня",
    "черз": "через",
}


def single_typo(word: str, target: str) -> bool:
    if abs(len(word) - len(target)) > 1:
        return False
    if len(word) != len(target):
        short, long = sorted((word, target), key=len)
        # Exclude suffixes such as the final letter of "завтрак".
        if word.startswith(target):
            return False
        return any(long[:i] + long[i + 1 :] == short for i in range(len(long)))
    differences = [i for i, char in enumerate(word) if char != target[i]]
    if len(differences) == 1:
        return True
    if len(differences) == 2:
        i, j = differences
        return j == i + 1 and word[i] == target[j] and word[j] == target[i]
    return False


def calendar_word(match: re.Match[str]) -> str:
    word = match[0]
    if word in SPELLING:
        return SPELLING[word]
    if not 5 <= len(word) <= 12:
        return word

    before = match.string[max(0, match.start() - 24) : match.start()]
    after = match.string[match.end() : match.end() + 24]
    candidates: tuple[str, ...]
    if re.search(r"\b\d{1,2}(?:-го)? $", before):
        candidates = MONTHS
    elif re.search(r"\bво? (?:(?:следующ|ближайш)(?:ий|ую|ее) )?$", before):
        candidates = WEEKDAYS
    elif re.match(CLOCK, after.lstrip()):
        candidates = ("завтра", "сегодня", "послезавтра")
    else:
        return word
    if word in candidates:
        return word
    options = [
        name for name in candidates if len(name) >= 6 and single_typo(word, name)
    ]
    return options[0] if len(options) == 1 else word


def unquoted(text: str) -> str:
    # A placeholder keeps surrounding tokens apart in the parsing copy.
    return re.sub(
        r"""«[^»]*»|“[^”]*”|„[^“]*“|"[^"]*"|(?<!\w)'[^']*'(?!\w)|`[^`]*`""", "…", text
    )


SPOKEN = [
    "ноль",
    "один",
    "два",
    "три",
    "четыре",
    "пять",
    "шесть",
    "семь",
    "восемь",
    "девять",
    "десять",
    "одиннадцать",
    "двенадцать",
    "тринадцать",
    "четырнадцать",
    "пятнадцать",
    "шестнадцать",
    "семнадцать",
    "восемнадцать",
    "девятнадцать",
    "двадцать",
]
WORD_HOUR = re.compile(
    r"\bв (двадцать (?:"
    + "|".join(SPOKEN[1:10])
    + ")|"
    + "|".join(SPOKEN)
    + r")\b(?! раз[а]?\b)"
)


def spoken_hour(match: re.Match[str]) -> str:
    # A numeral followed by a counted noun, as in "в два банка", is not a clock.
    following = match.string[match.end() :]
    if re.match(r" [а-яё]+", following) and not re.match(
        r" (?:час(?:а|ов)?|утра|дня|вечера|ночи|встреча|звонок|в|завтра|сегодня|"
        r"послезавтра|кажд\w+|ежедневно|[а-яё]+(?:ть|ти)(?:ся)?|тридцать|сорок|пятьдесят|шестьдесят|"
        + "|".join(SPOKEN)
        + r")\b",
        following,
    ):
        return match[0]
    hour = sum(SPOKEN.index(word) for word in match[1].split())
    return f"в {hour}"


def normalized(text: str) -> str:
    words = " ".join(unquoted(text).lower().split())
    words = WORD_HOUR.sub(spoken_hour, words)
    words = re.sub(r"\b(\d{1,2})го\b", r"\1-го", words)
    words = re.sub(
        r"\b(?:в|до|к|не позднее) \d+(?:[,.]\d+)?\s*"
        r"(?:кг|г|мг|л|мл|см|мм|км|шт|руб|(?:кило)?грамм(?:а|ов|ах)?|"
        r"(?:милли)?литр(?:а|ов|ах)?|(?:упаков|пач)(?:ок|к[аиу]|ках)|"
        r"штук(?:[аиу]|ах)?|батаре(?:й|йк[аиу]|ек|йках)|рубл(?:ь|я|ей|ях))\b",
        "…",
        words,
    )
    words = re.sub(r"\bв (\d{1,2})\.(\d{2})\b(?!\.\d)", r"в \1:\2", words)
    return re.sub(r"\b[а-яё]+\b", calendar_word, words)
