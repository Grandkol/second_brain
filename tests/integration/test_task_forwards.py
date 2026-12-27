import asyncio
from collections.abc import Callable
from pathlib import Path
from shutil import copytree
from typing import BinaryIO
from unittest.mock import patch
from uuid import UUID

import pytest

from tests.integration.article_site import process
from tests.integration.scenario import Scenario
from tests.integration.test_task_article_images import PNG
from tests.integration.test_task_article_plans import read
from tests.test_capture import incoming

pytestmark = pytest.mark.usefixtures("database")

HIDDEN = {"type": "hidden_user", "date": 1704067199, "sender_user_name": "HiddenMarker"}


def test_forward_is_a_quote_after_restart_and_redelivery(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    post = incoming(
        forward_origin=HIDDEN,
        text="/task Завтра в 15:00\n🔑 Тема\nЦитата\nprint(7)\nСайт\n- Пункт\n![[Личная]] <img src=x>",
        entities=[
            {"type": "bold", "offset": 24, "length": 4},
            {"type": "blockquote", "offset": 29, "length": 6},
            {"type": "pre", "offset": 36, "length": 8},
            {
                "type": "text_link",
                "offset": 45,
                "length": 4,
                "url": "https://example.test/guide",
            },
        ],
    )
    with (
        patch("aiohttp.ClientSession.get", side_effect=AssertionError),
        patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError),
    ):
        app.feed(post)
        assert "Пересылка принята" in app.messages[-1].text
        app.restart()
        assert asyncio.run(process(app))
        assert "Пересылка сохранена" in app.messages[-1].text
        app.feed(post)
        assert not asyncio.run(process(app))
    (file,) = tmp_path.rglob("*.md")
    assert file.parent == tmp_path / "02 Материалы/Telegram"
    props = app.read()
    assert (
        UUID(str(props["id"])) and props["type"] == "forward" and props["version"] == 1
    )
    assert props["published"] == "2023-12-31T23:59:59+00:00"
    assert (
        props["created"] == "2024-01-01T00:00:00+00:00"
        and props["saved_at"] == app.now.isoformat()
    )
    assert "HiddenMarker" not in file.read_text()
    body = str(props["body"])
    for fragment in (
        "Автор скрыт",
        "Ссылка недоступна",
        "/task Завтра в 15:00",
        "🔑 **Тема**",
        "> Цитата",
        "\x60\x60\x60\nprint(7)\n\x60\x60\x60",
        "[Сайт](https://example.test/guide)",
        "- Пункт",
    ):
        assert fragment in body
    assert "![[Личная" not in body and "<img" not in body
    assert "Нет задач" in app.message("/tasks", 3).text


CHANNEL = {
    "type": "channel",
    "date": 1704067199,
    "chat": {
        "type": "channel",
        "id": -100001,
        "title": "Астрономия",
        "username": "cosmos",
    },
    "message_id": 345,
    "author_signature": "Маша",
}


@pytest.mark.parametrize(
    ("kind", "mime", "payload", "suffix"),
    [
        ("photo", "image/png", PNG, "png"),
        ("document", "application/pdf", b"%PDF-1.6\n%%EOF", "pdf"),
        ("voice", "audio/ogg", b"OggS\x00OpusHead", "ogg"),
        ("audio", "audio/mpeg", b"ID3\x03\x00\x00\x00\x00\x00\x00", "mp3"),
        ("video", "video/mp4", b"\x00\x00\x00\x18ftypisom", "mp4"),
    ],
    ids=["photo", "document", "voice", "audio", "video"],
)
def test_channel_caption_and_attachment_are_readable_offline(
    tmp_path: Path, kind: str, mime: str, payload: bytes, suffix: str
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault)
    media = {
        "file_id": "attachment",
        "file_unique_id": "unique",
        "file_name": "../../marker.cmd",
        "mime_type": mime,
        "width": 1,
        "height": 1,
        "duration": 2,
    }
    app.feed(
        incoming(
            text=None,
            forward_origin=CHANNEL,
            caption="/note Телескоп",
            **{kind: [media] if kind == "photo" else media},
        )
    )
    app.restart()
    with patch.object(app.bot, "download", side_effect=transfer(payload)):
        assert asyncio.run(process(app))
    copy = copytree(vault, tmp_path / "offline")
    (file,) = copy.rglob("*.md")
    doc = read(file)
    assert doc["url"] == "https://t.me/cosmos/345"
    assert doc["author"] == "Маша" and doc["channel"] == "Астрономия"
    assert "2023-12-31" in file.name and "Телескоп" in file.name
    assert "/note Телескоп" in str(doc["body"])
    (asset,) = copy.rglob(f"*.{suffix}")
    assert asset.read_bytes() == payload and "marker" not in asset.name
    link = f"[[{asset.relative_to(copy)}]]"
    assert link in str(doc["body"]) and ("!" + link in str(doc["body"])) == (
        kind == "photo"
    )
    assert not list(tmp_path.rglob("*.cmd"))


def transfer(payload: bytes) -> Callable[..., BinaryIO]:
    def download(file: str, destination: BinaryIO, **kwargs: object) -> BinaryIO:
        assert file == "attachment"
        destination.write(payload)
        destination.seek(0)
        return destination

    return download


@pytest.mark.parametrize("extra", [0, 1])
def test_actual_file_limit(tmp_path: Path, extra: int) -> None:
    app = Scenario(tmp_path)
    app.feed(
        incoming(
            text=None,
            forward_origin=CHANNEL,
            caption="Лимит",
            document={
                "file_id": "attachment",
                "file_unique_id": "unique",
                "mime_type": "application/pdf",
            },
        )
    )
    data = b"%PDF-1.6\n".ljust(20 * 1024**2 + extra, b"0")
    with patch.object(app.bot, "download", side_effect=transfer(data)):
        assert asyncio.run(process(app))
    if extra:
        assert not list(tmp_path.rglob("*.pdf"))
        assert "20 МиБ" in str(app.read()["body"]) and "20 МиБ" in app.messages[-1].text
    else:
        (file,) = tmp_path.rglob("*.pdf")
        assert file.read_bytes() == data


def test_invalid_photo_is_missing_until_confirmed_retry(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    app = Scenario(tmp_path)
    app.feed(
        incoming(
            text=None,
            forward_origin=CHANNEL,
            caption="Маяк",
            photo=[
                {
                    "file_id": "attachment",
                    "file_unique_id": "unique",
                    "height": 20,
                    "width": 20,
                }
            ],
        )
    )
    with patch.object(
        app.bot, "download", side_effect=transfer(b"<svg>secretmarker</svg>")
    ):
        assert asyncio.run(process(app))
    (file,) = tmp_path.rglob("*.md")
    original = file.read_text()
    assert (
        "Пропущено вложение" in original
        and "secretmarker" not in original + caplog.text
    )
    card = app.messages[-1]
    app.click(card, "Повторить вложения", sender=1234)
    app.click(card, "Повторить вложения", group=True)
    assert not asyncio.run(process(app))
    app.click(card, "Повторить вложения")
    app.restart()
    with patch.object(app.bot, "download", side_effect=transfer(PNG)):
        assert asyncio.run(process(app))
    assert file.read_text() == original and not list(tmp_path.rglob("*.png"))
    preview = app.messages[-1]
    app.click(preview, "Добавить вложения")
    assert "Пропущено вложение" not in file.read_text()
    (image,) = tmp_path.rglob("*.png")
    assert image.read_bytes() == PNG and image.name in file.read_text()
    app.click(preview, "Добавить вложения")
    app.click(card, "Повторить вложения")
    app.restart()
    assert not asyncio.run(process(app))
