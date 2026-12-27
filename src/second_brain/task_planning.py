"""Calendar and reminder rules shared by single tasks and batch entries."""

from dataclasses import dataclass
from datetime import datetime

from second_brain.dates import Clarify, has_deadline, keep_interval, parse_schedule
from second_brain.personal_time import PersonalClock
from second_brain.reminder_rules import categories, needs_hour, requested_rules
from second_brain.series import parse_task_schedule
from second_brain.tasks import schedule


@dataclass(frozen=True)
class TaskTiming:
    created: datetime
    zone: str
    now: datetime
    next_week: bool
    clock: PersonalClock
    missed_policy: str | None = None

    def when(self, phrase: str) -> dict[str, object]:
        return parse_schedule(
            phrase,
            self.created,
            self.zone,
            self.now,
            next_week=self.next_week,
            clock=self.clock,
        )

    def plan(self, main: str, correction: str | None = None) -> dict[str, object]:
        properties = parse_task_schedule(
            main,
            self.created,
            self.zone,
            self.now,
            keep_interval(main, correction) if correction else None,
            next_week=self.next_week,
            clock=self.clock,
        )
        if (
            correction
            and "due" in properties
            and "event_end" not in properties
            and has_deadline(main)
        ):
            properties["due_kind"] = "deadline"
        if self.missed_policy and "series_id" in properties:
            properties.setdefault("missed_policy", self.missed_policy)
        return properties

    def apply_reminders(
        self,
        properties: dict[str, object],
        main: str,
        requested: str,
        defaults: dict[str, list[str]],
        category: str = "",
    ) -> tuple[str, ...]:
        """Apply explicit or default signals, returning any unresolved category choice."""
        due = schedule(properties).due
        if requested:
            if not due:
                raise Clarify()
            properties["reminders"] = requested_rules(
                requested,
                due,
                self.created,
                self.zone,
                self.now,
                next_week=self.next_week,
                clock=self.clock,
            )
        elif due and properties.get("repeat") != "until_done":
            matches = (
                ["крайний срок"]
                if properties.get("due_kind") == "deadline"
                else categories(main)
            )
            if len(matches) > 1 and category not in matches:
                return tuple(matches)
            if matches:
                label = matches[0] if len(matches) == 1 else category
                properties["reminders"] = [
                    rule
                    for rule in defaults[label]
                    if isinstance(due, datetime) or not needs_hour(rule)
                ]
        schedule(properties)
        return ()
