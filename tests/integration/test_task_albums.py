import asyncio
import re
from collections.abc import Iterator
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from shutil import copytree
from typing import BinaryIO
from unittest.mock import patch

import pytest
from aiogram.types import Update
from PIL import Image

from tests.integration.article_site import process
from tests.integration.scenario import Scenario
from tests.integration.test_task_article_plans import read
from tests.integration.test_task_forwards import CHANNEL
from tests.test_capture import OWNER, incoming

pytestmark = pytest.mark.usefixtures("database")


@pytest.fixture(autouse=True)
def offline() -> Iterator[None]:
    with (
        patch("aiohttp.ClientSession.get", side_effect=AssertionError),
        patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=AssertionError),
    ):
        yield


def part(number: int, group: str, caption: str = "Небо", /, **fields: object) -> Update:
    return incoming(
        message_id=number,
        media_group_id=group,
        forward_origin={**CHANNEL, "message_id": number + 300},
        text=None,
        caption=caption,
        photo=[
            {
                "file_id": str(number),
                "file_unique_id": f"img-{number}",
                "width": 1,
                "height": 1,
            }
        ],
        **fields,
    )


def photo(file: str, destination: BinaryIO, **kwargs: object) -> BinaryIO:
    Image.new("L", (1, 1), color=int(file)).save(destination, "PNG")
    destination.seek(0)
    return destination


def test_interleaved_albums_have_independent_durable_deadlines(tmp_path: Path) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault)
    start = app.now
    with patch.object(app.bot, "download", side_effect=photo) as telegram:
        app.feed(part(12, "first"))
        app.feed(part(22, "second", "Утро. Небо"))
        app.now = start + timedelta(seconds=1)
        app.restart()
        app.feed(part(11, "first"))
        app.now = start + timedelta(seconds=2)
        app.feed(part(21, "second", "Утро. Небо"))
        app.now = start + timedelta(milliseconds=3999)
        app.feed(part(12, "first"))
        app.restart()
        assert not asyncio.run(process(app))
        assert not list(vault.rglob("*.md"))
        telegram.assert_not_called()
        app.now = start + timedelta(seconds=4)
        assert asyncio.run(process(app)) and not asyncio.run(process(app))
        assert app.read()["url"] == "https://t.me/cosmos/311"
        app.now = start + timedelta(milliseconds=4999)
        assert not asyncio.run(process(app))
        app.now = start + timedelta(seconds=5)
        assert asyncio.run(process(app))
        app.restart()
        app.feed(part(21, "second", "Утро. Небо"))
        assert not asyncio.run(process(app))
    for root in (vault, copytree(vault, tmp_path / "desktop")):
        files = list(root.rglob("*.md"))
        assert len(files) == 2 and len(list(root.rglob("*.png"))) == 4
        albums = {str(read(path)["url"]): str(read(path)["body"]) for path in files}
        for post, expected in ((311, [11, 12]), (321, [21, 22])):
            body = albums[f"https://t.me/cosmos/{post}"]
            links = re.findall(r"Небо\s+!\[\[(.*?)\]\]", body)
            assert [
                Image.open(BytesIO((root / p).read_bytes())).getpixel((0, 0))
                for p in links
            ] == expected


def test_privacy_applies_to_whole_album_without_consuming_next_flag(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    app.message("/save_private", 1)
    app.feed(
        part(2, "one", **{"from": {"id": 12, "is_bot": False, "first_name": "Demo"}})
    )
    app.feed(part(2, "one", chat={"id": OWNER, "type": "group"}))
    assert len(app.messages) == 1
    app.feed(part(2, "one", "Маркер"))
    assert "🔒" in app.messages[-1].text
    app.message("/save_private", 3)
    app.feed(part(2, "one", "Маркер"))
    app.feed(part(4, "one", "Маркер"))
    app.feed(part(5, "two", "Маркер"))
    assert "🔒" in app.messages[-1].text
    app.feed(part(6, "three", "Маркер"))
    app.message("/private_on", 7)
    app.feed(part(8, "three", "Маркер"))
    app.message("/private_off", 9)
    app.feed(part(10, "three", "Маркер"))
    app.restart()
    app.now += timedelta(seconds=3)
    with patch.object(app.bot, "download", side_effect=photo):
        for _ in range(3):
            assert asyncio.run(process(app))
        assert not asyncio.run(process(app))
    files = list(tmp_path.rglob("*.md"))
    assert len(files) == 3 and all(read(path)["private"] is True for path in files)
    assert len(list(tmp_path.rglob("*.png"))) == 6
    assert len(list(tmp_path.rglob(".private"))) == 3
    assert all("Маркер" not in p.name for p in tmp_path.rglob("*"))
    assert all("Маркер" not in reply.text for reply in app.messages)
    assert "🔒" not in app.message("/note Общее", 11).text


def test_private_late_part_is_held_separately_across_restarts(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/save_private", 1)
    app.feed(part(3, "one"))
    app.feed(part(2, "one"))
    app.now += timedelta(seconds=3)
    with patch.object(app.bot, "download", side_effect=photo):
        assert asyncio.run(process(app))
    (file,) = tmp_path.rglob("*.md")
    original = file.read_bytes()
    app.restart()
    app.message("/save_private", 4)
    app.feed(part(5, "one", "ПозднийМаркер"))
    status = app.messages[-1].text
    assert "🔒" in status and "дополнени" in status.lower()
    assert "ПозднийМаркер" not in status
    before_restart = len(app.messages)
    app.restart()
    app.feed(part(5, "one", "ПозднийМаркер"))
    app.feed(part(2, "one"))
    app.now += timedelta(minutes=1)
    with patch.object(app.bot, "download", side_effect=AssertionError):
        assert not asyncio.run(process(app))
    assert len(app.messages) == before_restart
    assert list(tmp_path.rglob("*.md")) == [file] and file.read_bytes() == original
    assert len(list(tmp_path.rglob("*.png"))) == 2
    assert "🔒" in app.message("/note Личное", 6).text


def test_partial_retry_keeps_order_and_offers_only_remaining_files(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    for number, caption in [(3, "Три"), (2, "Два"), (1, "Один")]:
        app.feed(part(number, "album", caption))
    app.now += timedelta(seconds=3)
    requested: list[str] = []
    available = {"2"}

    def fetch(file: str, destination: BinaryIO, **kwargs: object) -> BinaryIO:
        requested.append(file)
        if file not in available:
            raise OSError
        return photo(file, destination)

    with patch.object(app.bot, "download", side_effect=fetch):
        assert asyncio.run(process(app))
        (file,) = tmp_path.rglob("*.md")
        initial = file.read_text()
        assert "Один\n\nПропущено вложение №1" in initial
        assert "Два\n\n![[" in initial and "Три\n\nПропущено вложение №3" in initial
        assert "недоступен" in app.messages[-1].text
        available.add("1")
        requested.clear()
        app.click(app.messages[-1], "Повторить вложения")
        app.restart()
        assert asyncio.run(process(app))
        assert requested == ["1", "3"] and file.read_text() == initial
        first = app.messages[-1]
        app.click(first, "Добавить вложения")
        retry = app.messages[-1]
        partial = file.read_text()
        assert "Один\n\n![[" in partial and "Три\n\nПропущено вложение №3" in partial
        available.add("3")
        requested.clear()
        app.click(retry, "Повторить вложения")
        assert asyncio.run(process(app))
        assert requested == ["3"] and file.read_text() == partial
        current = app.messages[-1]
        app.click(first, "Добавить вложения")
        assert file.read_text() == partial
        edited = partial + "\nМоя правка\n"
        file.write_text(edited)
        app.click(current, "Добавить вложения")
        assert file.read_text() == edited and len(list(tmp_path.rglob("*.png"))) == 2


@pytest.mark.parametrize("extra", [0, 1])
def test_album_limits_actual_bytes_and_file_count(tmp_path: Path, extra: int) -> None:
    app = Scenario(tmp_path)
    mib = 1024**2
    sizes = [20 * mib, 20 * mib, 10 * mib - 17 * 1024] + [1024] * 16 + [1024 + extra, 1]
    for number in range(1, 22):
        app.feed(
            incoming(
                message_id=number,
                media_group_id="documents",
                forward_origin=CHANNEL,
                text=None,
                caption=f"Лист {number}",
                document={
                    "file_id": str(number),
                    "file_unique_id": f"doc-{number}",
                    "mime_type": "application/pdf",
                },
            )
        )
    app.now += timedelta(seconds=3)

    def transfer(file: str, destination: BinaryIO, **kwargs: object) -> BinaryIO:
        assert int(file) <= 20
        destination.write(b"%PDF-1.6\n".ljust(sizes[int(file) - 1], b"0"))
        destination.seek(0)
        return destination

    with patch.object(app.bot, "download", side_effect=transfer):
        assert asyncio.run(process(app))
    files = list(tmp_path.rglob("*.pdf"))
    assert len(files) == 20 - extra
    assert sum(p.stat().st_size for p in files) == 50 * mib - extra * 1024
    body = str(app.read()["body"])
    assert "Лист 21\n\nПропущено вложение №21" in body
    for text in (body, app.messages[-1].text):
        assert "больше 20 файлов" in text
        assert ("превышает 50 МиБ" in text) == bool(extra)


def test_repeated_delivery_key_cannot_start_another_album(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.feed(part(4, "one"))
    app.feed(part(5, "one"))
    app.message("/save_private", 6)
    app.feed(part(5, "new", "Изменённая подпись"))
    app.now += timedelta(seconds=3)
    with patch.object(app.bot, "download", side_effect=photo):
        assert asyncio.run(process(app))
        assert not asyncio.run(process(app))
    assert "Изменённая" not in str(app.read()["body"])
    assert "🔒" in app.message("/note Личное", 7).text


def test_closing_parent_between_transfers_stops_album_downloads(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.feed(part(8, "one", "Маркер"))
    app.feed(part(9, "one", "Маркер"))
    app.now += timedelta(seconds=3)

    def close_parent(file: str, destination: BinaryIO, **kwargs: object) -> BinaryIO:
        assert file == "8"
        parent = tmp_path / "02 Материалы"
        parent.mkdir()
        (parent / ".private").touch()
        return photo(file, destination)

    with patch.object(app.bot, "download", side_effect=close_parent):
        assert asyncio.run(process(app))
    (file,) = tmp_path.rglob("*.md")
    (asset,) = tmp_path.rglob("*.png")
    assert read(file)["private"] is True and (asset.parent / ".private").exists()
    card = app.messages[-1]
    assert "🔒" in card.text and "Изменился доступ" in card.text
    app.click(card, "Повторить вложения")
    assert not asyncio.run(process(app))
    assert "Маркер" not in file.name and all(
        "Маркер" not in reply.text for reply in app.messages
    )


@pytest.mark.parametrize(
    "target", ["1.png", "2023-12-31 Небо.md"], ids=["file", "note"]
)
def test_restart_finishes_one_album_without_new_downloads(
    tmp_path: Path, target: str
) -> None:
    from tests.integration.test_task_article_recovery import stop_after

    app = Scenario(tmp_path)
    app.feed(part(1, "album"))
    app.feed(part(2, "album"))
    app.now += timedelta(seconds=3)
    with patch.object(app.bot, "download", side_effect=photo), stop_after(target):
        asyncio.run(process(app))
    persisted = {
        path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()
    }
    assert persisted and all("сохранена" not in msg.text for msg in app.messages)
    app.restart()
    app.feed(part(2, "album"))
    with patch.object(app.bot, "download", side_effect=AssertionError):
        assert asyncio.run(process(app))
        assert not asyncio.run(process(app))
    assert "Пересылка сохранена" in app.messages[-1].text
    assert len(list(tmp_path.rglob("*.png"))) == 2
    assert str(app.read()["body"]).count("Небо") == 2
    assert all(path.read_bytes() == content for path, content in persisted.items())
