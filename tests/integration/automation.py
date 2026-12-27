"""Aggregate only captures verified against their full Telegram and Vault oracles."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Result:
    first_ms: int
    final_ms: int | None
    actions: int
    cents: int


def automatic(results: dict[int, Result]) -> int:
    return sum(r.final_ms is not None and r.actions == 0 for r in results.values())


def accepted(results: dict[int, Result]) -> bool:
    return (
        results.keys() == set(range(1, 41))
        and all(r.first_ms <= 1000 and r.final_ms is not None for r in results.values())
        and results[39].actions == results[40].actions == 1
        and automatic(results) >= 38
    )


results: dict[int, Result] = {}


def report(sample: dict[int, Result]) -> str:
    from dataclasses import replace

    # Leave only the initial acknowledgement for the article with a reading task.
    control = sample | {34: replace(sample[34], final_ms=None)}
    assert automatic(control) == 37 and not accepted(control)
    lines = [
        f"Automatic: {automatic(sample)}/40, rejected control: {automatic(control)}/40",
        "Group accepted completed cancelled pending actions first_ms final_ms cents",
    ]
    first = 1
    for name, last in (
        ("notes", 6),
        ("tasks", 16),
        ("lists", 20),
        ("mixed", 26),
        ("voice", 32),
        ("materials", 38),
        ("questions", 40),
    ):
        group = [sample[i] for i in range(first, last + 1)]
        starts = [r.first_ms for r in group]
        ends = [r.final_ms for r in group if r.final_ms is not None]
        # No cancellation is allowed in the successful sample.
        lines.append(
            f"{name} {len(group)} {len(ends)} 0 {len(group) - len(ends)} "
            f"{sum(r.actions for r in group)} {min(starts)}-{max(starts)} "
            f"{min(ends)}-{max(ends)} {sum(r.cents for r in group)}"
        )
        first = last + 1
    return "\n".join(lines)
