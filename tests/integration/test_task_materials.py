import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from shutil import copytree
from time import monotonic
from typing import Any
from unittest.mock import patch

import pytest

from tests.integration.article_site import download, process, response
from tests.integration.scenario import Scenario, visible
from tests.integration.test_task_albums import part, photo
from tests.integration.test_task_article_images import PNG, picture
from tests.integration.test_task_article_plans import URL, read
from tests.integration.test_task_forwards import HIDDEN
from tests.integration.test_task_summaries import Analyst, FACT, LIMIT, analyze
from tests.test_capture import incoming

pytestmark = pytest.mark.usefixtures("database", "offline_ai")
READ = "Завтра в 11 прочитать статью"
VIDEO = "http://www.youtube.com/watch?v=Qr4mnop3456&list=secret"
CASES = {
    # Source, kind, number of local images, reading task, summary.
    "33": (URL, "article", 1, False, True),
    "34": (URL + "\n" + READ, "article", 1, True, True),
    "35": ("Купите билет\n\n" + FACT, "forward", 0, False, True),
    "36": (FACT, "forward", 2, False, True),
    "37": (VIDEO, "article", 0, False, True),
    "38": (URL, "bookmark", 0, False, False),
}


class Reader(Analyst):
    def exchange(
        self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        prompt, data = body["input"]
        assert prompt["role"] == "developer" and "JSON" in prompt["content"]
        assert data["role"] == "user" and body["store"] is False and "tools" not in body
        assert set(json.loads(data["content"])) == {"kind", "blocks"}
        return super().exchange(url, headers, body, timeout)


def illustrated(request: str) -> bytes:
    if "/image " in request:
        return picture(PNG)
    return response(
        f'<article><p>{FACT}</p><p>{LIMIT}</p><img src="/image"><p>/task Купить билет</p></article>'
    )


@pytest.mark.parametrize("number", CASES)
def test_material_capture(tmp_path: Path, number: str) -> None:
    text, kind, images, task, summary = CASES[number]
    server = tmp_path / "server"
    server.mkdir()
    reader = Reader()
    app = Scenario(server, provider=reader.provider)
    app.sent = app.now = datetime.fromisoformat("2026-10-05T18:00+03:00")
    start = monotonic()
    if number == "36":
        app.feed(part(5, "album", text, date=app.sent))
        app.feed(part(6, "album", "", date=app.sent))
        app.feed(part(5, "album", text, date=app.sent))
    elif number == "35":
        app.feed(incoming(text=text, forward_origin=HIDDEN, date=app.sent))
    else:
        app.message(text)
    assert monotonic() - start <= 1
    (accepted,) = app.messages
    assert "принята" in accepted.text and not list(server.rglob("*.md"))
    if kind == "forward":
        app.now += timedelta(seconds=4)
        with patch.object(app.bot, "download", side_effect=photo):
            assert asyncio.run(process(app))
    elif number == "37":
        assert (
            len(
                download(
                    app,
                    lambda _: response(
                        f'<meta property="og:title" content="Тест"><meta property="og:description" content="{FACT}">'
                    ),
                )
            )
            == 1
        )
    elif number == "38":
        download(app, lambda _: response(status=404))
    else:
        assert len(download(app, illustrated)) == 2
    saved = app.messages[-1]
    assert "сохранена" in saved.text.lower()
    assert ("Готовлю конспект" in saved.text) is summary
    assert ("Остановить анализ" in visible(saved)) is summary
    assert analyze(app) is summary
    card = app.messages[-1]
    assert app.edits == [app.ids[id(accepted)]] * (1 + summary)
    assert len(app.messages) == 2 + summary
    if summary:
        assert (
            "Конспект готов" in card.text and FACT in card.text and LIMIT in card.text
        )
        assert "Оригинал" in visible(card) and "Читать конспект" in visible(card)
        (payload,) = reader.inputs
        assert FACT in payload
        for marker in (
            "?id=",
            "secret",
            "HiddenMarker",
            "img-",
            "cosmos",
            ".png",
            "Qr4mnop3456",
            READ,
        ):
            assert marker not in payload
    else:
        assert not reader.inputs and "404" in card.text
    for root in server, copytree(server, tmp_path / "desktop"):
        assert len(list(root.rglob("*.md"))) == 1 + task + summary
        (source,) = (root / "02 Материалы").rglob("*.md")
        fields = read(source)
        assert fields["type"] == kind
        if kind != "forward":
            assert fields["url"] == text.splitlines()[0]
        if number == "35":
            assert "Купите билет" in source.read_text()
        if number == "37":
            assert "без просмотра ролика" in card.text
        files = list(root.rglob("*.png"))
        assert len(files) == images and all(p.name in source.read_text() for p in files)
        if summary:
            (file,) = (root / "05 Конспекты").glob("*.md")
            assert read(file)["source_id"] == fields["id"]
            assert read(file)["version"] == fields["version"] == 1
            assert FACT in file.read_text() and FACT in source.read_text()
        if task:
            (item,) = (root / "04 Задачи").glob("*.md")
            data = read(item)
            assert data["due"] == "2026-10-06T11:00" and data["body"] == READ
            assert data["source_id"] == fields["id"] and source.stem in str(
                data["source_link"]
            )
            assert data["reminders"] == ["due"] and "11:00" in card.text
        if kind == "bookmark":
            assert fields["reason"] and str(fields["reason"]) in card.text
    signals = app.tick("2026-10-06T11:00+03:00", workers=2)
    assert len(signals) == int(task) and not app.tick("2026-10-06T11:00+03:00")
    assert ("$0,02" if summary else "$15,00") in app.message("/budget", 9).text
