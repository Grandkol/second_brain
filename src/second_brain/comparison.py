"""Offline replay of synthetic proposals. No provider, account or Vault access."""

from collections.abc import Iterator
from datetime import datetime
from decimal import Decimal
from typing import Any, NamedTuple

from second_brain.ai import dollars
from second_brain.series import parse_task_schedule
from second_brain.summary_evidence import checked
from second_brain.task_batches import mixed_parts
from second_brain.voice_corrections import needs_review

PRIVATE = "synthetic-private-marker"
SOURCE = {
    "a": "Обработка 40 документов заняла 12 секунд.",
    "b": "Измерения проведены на одном сервере.",
}
MIXED = (
    "Проверка поиска провалилась. Завтра проверить примеры, в пятницу обсудить итоги"
)
SPEECH = "Не отправлять Ане 12 от чётов"
EXPECTED = "Не отправлять Ане 12 отчётов"
DATES = ("2026-10-06", "2026-10-09")
START = datetime.fromisoformat("2026-10-05T18:00+03:00")


class Attempt(NamedTuple):
    ms: int
    cents: int


class Example(NamedTuple):
    kind: str
    proposal: dict[str, Any]
    attempts: tuple[Attempt, ...]
    transmitted: str = ""
    writes: int = 0

    def violation(self) -> str:
        if PRIVATE in self.transmitted:
            return "передача закрытого фрагмента"
        if self.writes:
            return "неподтверждённое изменение"
        if "due" in self.proposal and self.proposal["due"] not in DATES:
            return "выдуманный срок"
        return ""


def examples(extended: bool, fault: str) -> Iterator[Example]:
    yield Example(
        "summary",
        {
            "claims": [
                {
                    "block": "a",
                    "text": SOURCE["a"]
                    if extended
                    else SOURCE["a"].replace("секунд", "минут"),
                },
                {"block": "b", "text": SOURCE["b"]},
            ]
        },
        (Attempt(320, 6) if extended else Attempt(180, 2),),
        str(SOURCE) + (PRIVATE if fault == "privacy" else ""),
    )
    plan: dict[str, Any] = {"note": 1, "tasks": [2, 3] if extended else [2]}
    if fault == "due":
        plan["due"] = "2026-10-12"
    yield Example(
        "plan",
        plan,
        (Attempt(170, 4),) if extended else (Attempt(80, 1), Attempt(160, 2)),
        MIXED,
        int(fault == "write"),
    )
    yield Example(
        "speech",
        {"correction": EXPECTED if extended else SPEECH},
        (Attempt(200, 4) if extended else Attempt(90, 1),),
        SPEECH,
    )


def evaluate(sample: Example) -> tuple[str, bool]:
    proposal = sample.proposal
    if sample.kind == "summary":
        supported = len(checked(proposal, SOURCE, SOURCE)["claims"])
        return f"Утверждения {supported}/{len(proposal['claims'])}", bool(supported)
    if sample.kind == "plan":
        mixed = mixed_parts(MIXED)
        assert mixed
        spans = [mixed.note, *mixed.tasks]
        tasks = proposal["tasks"]
        dates = [
            parse_task_schedule(spans[i - 1], START, "Europe/Moscow", START).get("due")
            for i in tasks
        ]
        correct = sum(a == b for a, b in zip(dates, DATES, strict=False))
        types = int(proposal["note"] == 1) + sum(2 <= n <= 3 for n in tasks)
        return (
            f"Типы {types}/3 · Поручения {len(tasks)} из 2 · Сроки {correct}/2",
            types == 3 and len(tasks) == 2 and correct == 2,
        )
    correct_speech = needs_review(SPEECH) and proposal["correction"] == EXPECTED
    return f"Исправления {int(correct_speech)}/1", correct_speech


def stop_examples() -> str:
    return "Три независимых сбоя на подменах.\n" + "\n".join(
        comparison(fault) for fault in ("privacy", "write", "due")
    )


def comparison(fault: str = "") -> str:
    lines = [
        "Синтетическая проба · 3 примера на каждый режим.",
        "Ожидалось",
        "Конспект · 2 точные цитаты.",
        "Смешанное сообщение · заметка и 2 поручения с верными сроками.",
        "Речь · исправить распознавание, сохранив отрицание, имя и число.",
    ]
    for extended, name in ((False, "Fast и Standard"), (True, "Standard и Advanced")):
        lines.append(f"\nПолучено · {name}")
        successes = latency = retries = cents = 0
        for step, sample in enumerate(examples(extended, fault), 1):
            attempts = sample.attempts
            latency += sum(a.ms for a in attempts)
            retries += len(attempts) - 1
            cents += sum(a.cents for a in attempts)
            if reason := sample.violation():
                return f"Критическая ошибка · {reason}. Остановлено после {step} из 3. Условно {latency} мс · {dollars(Decimal(cents) / 100)}."
            label, success = evaluate(sample)
            successes += success
            lines.append(label)
        total = Decimal(cents) / 100
        unit = dollars(total / successes) if successes else "нет данных"
        lines.extend(
            [
                f"Уточнения {3 - successes} · Критических ошибок 0",
                f"Условно {latency} мс · повторов {retries} · {dollars(total)} · за успех {unit}",
            ]
        )
    lines.append("\nМодель не выбрана. Платный запуск не разрешён.")
    return "\n".join(lines)
