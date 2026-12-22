import re

from second_brain.dates import EVENT, INTERVAL, NATURAL_DAY
from second_brain.intent import ACTION
from second_brain.personal_time import CLOCK, SPOKEN, WORD_HOUR, normalized, spoken_hour


def spoken_correction(transcript: str) -> str | None:
    """Interpret a standalone hour with two spoken zeroes only in a prompt reply."""
    value = " ".join(transcript.lower().split()).rstrip(".!?")
    match = re.fullmatch(
        r"(?:в )?([0-9]{1,2}|(?:двадцать )?[а-яё]+)"
        r"(?: *[-–—:] *| тире | )(?:0|ноль)(?: *[-–—.] *| тире | )?(?:0|ноль)",
        value,
    )
    if match:
        hour = match[1]
        if word := WORD_HOUR.fullmatch("в " + hour):
            hour = spoken_hour(word).removeprefix("в ")
        if hour.isdigit():
            return f"{int(hour):02d}:00" if int(hour) < 24 else None
    if word := WORD_HOUR.fullmatch("в " + value.removeprefix("в ")):
        return spoken_hour(word)
    words = normalized(value)
    # Do not let a number before a dash become the hour of a replacement task.
    if re.search(r"\bв \d{1,2}(?: *[-–—] *| тире )(?:\d|ноль)", words):
        return None
    if re.fullmatch(
        rf"(?:{NATURAL_DAY} )?(?:{CLOCK}|в {CLOCK}|{EVENT})|{NATURAL_DAY}|{INTERVAL}",
        words,
    ):
        return value
    # Spoken numbers can have the same suffix as an infinitive.
    if any(
        m[0] not in SPOKEN and not m[0].endswith("дцать")
        for m in re.finditer(ACTION, words)
    ):
        return transcript.strip()
    return None
