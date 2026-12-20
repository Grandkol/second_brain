import re
from collections.abc import Callable
from concurrent.futures import Future
from datetime import datetime
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

from second_brain.dates import DAY, INTERVAL, parse_schedule
from second_brain.personal_time import HOUR
from second_brain.series import POLICIES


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


def recognize(
    fast: Fast,
    text: str,
    created: datetime,
    zone: str,
    now: datetime,
    allowed: Callable[[], bool],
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
                rf"(?:{DAY})(?: {HOUR})?|{INTERVAL}", proposal.when
            ):
                return None, notice
            parse_schedule(proposal.when, created, zone, now)
        return proposal, notice
    except Exception:  # noqa: BLE001 - response and provider errors are confidential
        return None, notice
