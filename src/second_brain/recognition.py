import re
from collections.abc import Callable
from concurrent.futures import Future
from datetime import date, datetime
from difflib import get_close_matches
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

from second_brain.dates import INTERVAL, NATURAL_DAY, Clarify, parse_schedule
from second_brain.personal_time import (
    CLOCK,
    MONTHS,
    WEEKDAYS,
    PersonalClock,
    clock_time,
    normalized,
)
from second_brain.series import POLICIES, parse_task_schedule


class Fast(Protocol):
    def used_percent(self) -> int: ...

    def submit(self, text: str, created: datetime, zone: str) -> Future[object]: ...


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["note", "task", "unclear"]
    when: str | None = None
    policy: Literal["one", "skip", "all"] | None = None

    def suggestion(self) -> str:
        if not self.policy:
            return ""
        effect = {
            "one": "останется самый ранний долг, пока вы его не закроете",
            "skip": "пропуски не переносятся, расписание продолжается",
            "all": "каждый пропуск останется отдельным долгом",
        }[self.policy]
        return f"AI предлагает «{POLICIES[self.policy]}» — {effect}. Выберите режим кнопкой.\n"


def time_candidate(main: str) -> str | None:
    """Find possible spelling repairs for comparison only, never for publication."""
    words = normalized(main)

    def candidate(match: re.Match[str]) -> str:
        word = match[0]
        before = words[max(0, match.start() - 25) : match.start()]
        targets = ["сегодня", "завтра", "послезавтра", "утром", "вечером", "через"]
        if re.search(r"\b\d{1,2}(?:-го)? $", before):
            targets.extend(MONTHS)
        if re.search(r"\bво? (?:(?:следующ|ближайш)(?:ий|ую|ее) )?$", before):
            targets.extend(WEEKDAYS)
        if word in targets or word == "вечера" or word.startswith("завтрак"):
            return word
        similar = get_close_matches(
            word, [t for t in targets if t[0] == word[0]], n=2, cutoff=0.75
        )
        return similar[0] if len(similar) == 1 else word

    repaired = re.sub(r"\b[а-яё]{4,14}\b", candidate, words)
    return repaired if repaired != words else None


def confirm_time(
    main: str,
    candidate: str,
    proposal: Proposal | None,
    created: datetime,
    zone: str,
    now: datetime,
    next_week: bool,
    clock: PersonalClock,
) -> Clarify:
    # Only the original can supply a repeat rule, interval or reminder list.
    checked = parse_task_schedule(
        candidate, created, zone, now, next_week=next_week, clock=clock
    )
    choices: tuple[str, ...] = ()
    prompt = ""
    if (
        proposal
        and proposal.when
        and proposal.when != "unclear"
        and (not proposal.policy or "series_id" in checked)
    ):
        proposed = parse_schedule(
            proposal.when, created, zone, now, next_week=next_week, clock=clock
        )
        if "due" in checked and proposed.get("due") == checked["due"]:
            due = str(checked["due"])
            label = datetime.fromisoformat(due).strftime("%d.%m.%Y")
            if "T" in due:
                label += " " + due.split("T")[1]
            # Replaying the interval retains the original send time down to the second.
            interval = re.search(INTERVAL, candidate)
            choices = (interval[0] if interval else due.replace("T", " "),)
            prompt = f"Предложение AI · {label}. Подтвердите срок или уточните его."

    # A correction may supply just the missing half of the original deadline.
    words = normalized(main)
    times = re.findall(CLOCK, re.sub(NATURAL_DAY, "", words))
    if len(times) == 1 and not re.search(NATURAL_DAY, words):
        if times != re.findall(CLOCK, re.sub(NATURAL_DAY, "", candidate)):
            return Clarify(reason="Проверьте, где число месяца и где час. ")
        hour = clock_time(times[0], clock)
        return Clarify(
            hour=hour,
            choices=choices,
            prompt=prompt or f"Уточните дату. Сохраню время {hour:%H:%M}.",
        )
    if not times and re.search(NATURAL_DAY, words) and "due" in checked:
        day = date.fromisoformat(str(checked["due"])[:10])
        return Clarify(
            day, choices=choices, prompt=prompt or f"Уточните время на {day:%d.%m.%Y}."
        )
    return Clarify(choices=choices, prompt=prompt)


def needs_recognition(text: str, kind: str | None, candidate: str | None) -> bool:
    words = normalized(text)
    if kind == "task":
        if candidate:
            return True
        # The owner can request a suggested missed-occurrence policy.
        return bool(
            re.search(r"\b(?:кажд\w+|еже\w+|по будням|по понедельникам)\b", words)
        )
    return not re.match(r"(?:идея|мысль|заметка)\b", words)


def recognize(
    fast: Fast,
    text: str,
    created: datetime,
    zone: str,
    now: datetime,
    allowed: Callable[[], bool],
    next_week: bool,
    clock: PersonalClock,
) -> tuple[Proposal | None, str]:
    notice = ""

    def permitted(*, background: bool = False) -> bool:
        nonlocal notice
        used = fast.used_percent()
        if type(used) is not int or used < 0:
            return False
        if used >= 80:
            notice = f"Использовано {used}% лимита AI. "
            if used >= 100:
                notice += "Распознавание только локальное. "
            elif used >= 90:
                notice += "Фоновый анализ приостановлен. "
        return used < (90 if background else 100) and allowed()

    try:
        if not permitted():
            return None, notice
        for retry in (False, True):
            if not permitted(background=retry):
                return None, notice
            try:
                raw = fast.submit(text, created, zone).result(timeout=1)
                break
            except ConnectionError:
                if retry:
                    return None, notice
        proposal = Proposal.model_validate(raw)
        if proposal.policy and proposal.kind != "task":
            return None, notice
        if proposal.when == "unclear" and proposal.kind != "task":
            return None, notice
        if proposal.when not in (None, "unclear"):
            if proposal.kind != "task" or not re.fullmatch(
                rf"(?:{NATURAL_DAY})(?: (?:в )?{CLOCK})?|{CLOCK}|{INTERVAL}",
                normalized(proposal.when),
            ):
                return None, notice
            parse_schedule(
                proposal.when, created, zone, now, next_week=next_week, clock=clock
            )
        return proposal, notice
    except Exception:  # noqa: BLE001 - response and provider errors are confidential
        return None, notice
