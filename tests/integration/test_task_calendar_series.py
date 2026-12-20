from datetime import datetime
from pathlib import Path

import pytest

from tests.integration.scenario import Scenario

pytestmark = pytest.mark.usefixtures("database")


def saturday(path: Path) -> Scenario:
    app = Scenario(path)
    app.now = app.sent = datetime.fromisoformat("2026-12-19T08:00+03:00")
    return app


@pytest.mark.parametrize(
    ("text", "first", "count", "last"),
    [
        ("каждый день в 9", "2026-12-19T09:00", 7, "25.12.2026 09:00"),
        ("по будням в 10", "2026-12-21T10:00", 5, "25.12.2026 10:00"),
        ("ежедневно, кроме воскресенья", "2026-12-19", 6, "25.12.2026"),
    ],
    ids=["daily", "weekdays", "except-sunday"],
)
def test_daily_schedules(
    tmp_path: Path, text: str, first: str, count: int, last: str
) -> None:
    app = saturday(tmp_path)
    card = app.message(text + " читать")
    assert "Серия" in card.text
    app.click(card, "Накопить все")
    assert app.read()["due"] == first
    week = app.message("/week").text
    assert week.count("читать") == count and last in week
