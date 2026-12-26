from datetime import UTC, datetime, timedelta

from second_brain.task_lists import deadline_label, local_due
from second_brain.tasks import Task, duration, task_title


def reminder_text(task: Task, local: datetime, *, repeat: bool = False) -> str:
    local = local.replace(second=0, microsecond=0)
    due = local_due(task, local)
    if isinstance(due, datetime):
        label = due.strftime(
            "%H:%M" if due.date() == local.date() else "%d.%m.%Y %H:%M"
        )
        delta = due.replace(second=0, microsecond=0).astimezone(UTC) - local.astimezone(
            UTC
        )
        if task.schedule.event_end:
            label = task.schedule.event_label(local.tzinfo)
        if task.schedule.deadline:
            label = deadline_label(task, local, label)
        elif delta > timedelta(0):
            minutes = delta.seconds // 60
            if delta < timedelta(hours=1):
                unit = "минут"
                if minutes // 10 != 1:
                    if minutes % 10 == 1:
                        unit = "минуту"
                    elif minutes % 10 in (2, 3, 4):
                        unit = "минуты"
                remaining = f"{minutes} {unit}"
            else:
                remaining = duration(delta)
            label = f"Через {remaining} · {label}"
        elif not delta:
            label = f"Сейчас · {label}"
        else:
            label = f"Срок · {label}"
    elif due:
        label = (
            deadline_label(task, local, f"{due:%d.%m.%Y}")
            if task.schedule.deadline
            else f"Срок · {due:%d.%m.%Y}"
        )
    else:
        label = "Напоминание"
    if repeat:
        label = "Повтор · " + label.lower()
    private = "\n\n🔒 Приватная задача" if task.properties.get("private") else ""
    title = task_title(task)
    encoded = title.encode("utf-16-le")
    if len(encoded) > 7000:
        title = encoded[:6998].decode("utf-16-le", errors="ignore") + "…"
    return f"🔔 {label}\n\n{title}{private}"


def snooze_feedback(task: Task, local: datetime) -> str:
    repeat = task.schedule.snoozed_until
    assert repeat
    repeat = repeat.astimezone(local.tzinfo)
    when = repeat.strftime(
        "в %H:%M" if repeat.date() == local.date() else "%d.%m.%Y в %H:%M"
    )
    due = local_due(task, local)
    if not due:
        return f"Напомню {when}. Задача без срока."
    if isinstance(due, datetime):
        label = due.strftime(
            "%H:%M" if due.date() == local.date() else "%d.%m.%Y %H:%M"
        )
    else:
        label = due.strftime("%d.%m.%Y")
    return f"Напомню {when}. Срок остался прежним — {label}."
