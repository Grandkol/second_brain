import re

from second_brain.dates import EVENT, INTERVAL, NATURAL_DAY, has_deadline
from second_brain.personal_time import CLOCK, normalized
from second_brain.series import AFTER_COMPLETION, HOURLY
from second_brain.vault import DocumentKind

ACTION = r"\b(?:[а-яё]{2,}(?:ать|ять|еть|ить|ыть|уть|зти)|[а-яё]*(?:нести|вести|расти|плести|грести|обрести))(?:ся)?\b"
WHEN = rf"(?:{NATURAL_DAY}|{INTERVAL}|{CLOCK}|\b(?:по будням|ежедневно)\b|\bкажд(?:ый|ую|ое|ые)\b)"


def local_intent(text: str) -> DocumentKind | None:
    words = normalized(text)
    if re.match(r"(?:идея|мысль|заметка)\b", words):
        return "note"
    if re.search(r"https?://", words) and re.search(ACTION, words):
        return None
    if words.endswith("?") or re.match(
        r"(?:может|возможно|стоит|хорошо бы|неплохо бы)\b", words
    ):
        return None
    if re.match(r"(?:нужно|надо|напомни|напоминай|задача)\b", words) or re.match(
        ACTION, words
    ):
        return "task"
    if (
        has_deadline(words)
        or re.search(EVENT, words)
        or re.search(HOURLY, words)
        or re.search(AFTER_COMPLETION, words)
        or (re.search(WHEN, words) and re.search(r"\bвстреча\b", words))
    ):
        return "task"
    if re.search(WHEN, words):
        if re.search(ACTION, words) or re.search(r"\bнапомни\b", words):
            return "task"
        # A past-tense observation can mention a date without setting a due date.
        if not re.search(r"\b[а-яё]{3,}л(?:[аио]сь|ся)\b", words):
            return None
    return "note"
