import asyncio
from collections.abc import Callable
from pathlib import Path
from shutil import copytree
from typing import BinaryIO
from unittest.mock import patch
from uuid import UUID

import psycopg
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


def test_forward_reminder_survives_restart_and_returns_to_source(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    app.feed(incoming(text="Часы на башне", forward_origin=CHANNEL))
    assert asyncio.run(process(app))
    (source,) = tmp_path.rglob("*.md")
    original = source.read_bytes()
    receipt = app.messages[-1]
    app.click(receipt, "Открыть материал")
    assert "Часы на башне" in app.messages[-1].text
    app.click(receipt, "Напомнить")
    options = app.messages[-1]
    app.click(options, "Завтра в 10:00")
    app.restart()
    app.click(options, "Завтра в 10:00")
    (task,) = (tmp_path / "04 Задачи").glob("*.md")
    assert read(task)["source_id"] == read(source)["id"] != read(task)["id"]
    app.tick("2026-10-07T06:59Z")
    (alarm,) = [
        a for a in app.tick("2026-10-07T07:00Z", workers=2) if "Сейчас" in a.text
    ]
    app.click(alarm, "Открыть задачу")
    assert "https://t.me/cosmos/345" in app.messages[-1].text
    app.click(app.messages[-1], "Читать материал")
    assert "Часы на башне" in app.messages[-1].text
    app.click(app.messages[-1], "К задаче")
    app.click(app.messages[-1], "Выполнено")
    assert read(task)["status"] == "completed" and source.read_bytes() == original
    assert not app.tick("2026-10-07T07:01Z")


def test_project_choices_recheck_paths_and_visibility(tmp_path: Path) -> None:
    from tests.integration.scenario import visible

    app = Scenario(tmp_path)
    app.feed(incoming(text="Снимки", forward_origin=CHANNEL))
    assert asyncio.run(process(app))
    (source,) = tmp_path.rglob("*.md")
    card = app.messages[-1]
    ids = [f"00000000-0000-4000-8000-00000000000{i}" for i in range(3)]
    for index, name in enumerate(("Весна", "Зима", "Секрет")):
        folder = tmp_path / "03 Проекты" / name
        folder.mkdir(parents=True)
        (folder / "Фото.md").write_text(f"---\nid: {ids[index]}\n---\n# Фото")
        if index == 2:
            (folder / ".private").touch()
    app.click(card, "Связать с проектом")
    choices = app.messages[-1]
    assert "Секрет" not in visible(choices)
    marker = tmp_path / "03 Проекты/Зима/.private"
    marker.touch()
    app.click(choices, "Зима/Фото")
    assert "Зима" not in source.read_text()
    marker.unlink()
    for season in ("Весна", "Зима"):
        app.click(card, "Связать с проектом")
        choices = app.messages[-1]
        app.restart()
        app.click(choices, season + "/Фото")
        app.click(choices, season + "/Фото")
    document = read(source)
    assert document["projects"] == [
        "[[03 Проекты/Весна/Фото|Фото]]",
        "[[03 Проекты/Зима/Фото|Фото]]",
    ]
    assert document["project_ids"] == ids[:2]
    assert "Снимки" in str(document["body"])


@pytest.mark.parametrize("separate", [True, False])
def test_my_thought_is_separate_from_original_quote(
    tmp_path: Path, separate: bool
) -> None:
    vault = tmp_path / "server"
    vault.mkdir()
    app = Scenario(vault)
    app.feed(incoming(text="Текст автора", forward_origin=CHANNEL))
    assert asyncio.run(process(app))
    (source,) = vault.rglob("*.md")
    original = source.read_bytes()
    app.click(app.messages[-1], "Добавить мысль")
    app.click(app.messages[-1], "Отдельная заметка" if separate else "Комментарий")
    question = incoming(
        message_id=100 + len(app.messages),
        text=app.messages[-1].text,
        **{"from": {"id": app.bot.id, "is_bot": True, "first_name": "Demo"}},
    ).message
    answer = incoming(
        text="Моя мысль на завтра",
        date=app.now,
        message_id=151,
        reply_to_message=question,
    )
    app.restart()
    app.feed(answer)
    app.feed(answer)
    desktop = copytree(vault, tmp_path / "desktop")
    post = desktop / source.relative_to(vault)
    assert "Текст автора" in post.read_text()
    if separate:
        (note,) = (desktop / "01 Заметки").glob("*.md")
        assert read(note)["source_id"] == read(post)["id"] != read(note)["id"]
        assert read(note)["body"] == "Моя мысль на завтра"
        assert post.read_bytes() == original
    else:
        assert post.read_text().count("## Мой комментарий\n\nМоя мысль на завтра") == 1
        assert post.read_bytes().startswith(original)
        app.restart()
        result = app.message("/search мысль", 152)
        assert "↪️ Текст автора" in result.text
        assert [
            line for line in result.text.splitlines() if line.startswith("💬 ")
        ] == ["💬 Моя мысль на завтра"]
    assert not list((desktop / "04 Задачи").glob("*.md"))


def test_closing_materials_before_download_stops_telegram_and_hides_name(
    tmp_path: Path,
) -> None:
    app = Scenario(tmp_path)
    post = incoming(
        text=None,
        forward_origin=CHANNEL,
        caption="ЛичныйМаркер",
        photo=[
            {
                "file_id": "attachment",
                "file_unique_id": "unique",
                "height": 20,
                "width": 20,
            }
        ],
    )
    app.feed(post)
    folder = tmp_path / "02 Материалы"
    folder.mkdir()
    (folder / ".private").touch()
    with patch.object(app.bot, "download", side_effect=AssertionError) as telegram:
        assert asyncio.run(process(app))
        telegram.assert_not_called()
    (file,) = tmp_path.rglob("*.md")
    card = app.messages[-1]
    assert "🔒" in card.text and "ЛичныйМаркер" not in file.name + card.text
    assert read(file)["private"] is True
    app.feed(post)
    app.click(card, "Открыть материал")
    app.click(card, "Напомнить")
    assert all("ЛичныйМаркер" not in reply.text for reply in app.messages)
    app.message("/private_on", 5)
    app.click(card, "Открыть материал")
    assert "ЛичныйМаркер" in app.messages[-1].text


def test_restricted_source_after_interrupted_file_is_published_privately(
    tmp_path: Path,
) -> None:
    from tests.integration.test_task_article_recovery import stop_after

    app = Scenario(tmp_path)
    post = incoming(
        text=None,
        forward_origin=CHANNEL,
        caption="ЛичныйМаркер",
        photo=[
            {
                "file_id": "attachment",
                "file_unique_id": "unique",
                "height": 20,
                "width": 20,
            }
        ],
    )
    app.feed(post)
    with (
        patch.object(app.bot, "download", side_effect=transfer(PNG)),
        stop_after("2.png"),
    ):
        asyncio.run(process(app))
    assert not list(tmp_path.rglob("*.md"))
    (image,) = tmp_path.rglob("*.png")
    folder = tmp_path / "02 Материалы"
    folder.mkdir(exist_ok=True)
    (folder / ".private").touch()
    app.restart()
    with patch.object(app.bot, "download", side_effect=AssertionError) as telegram:
        assert asyncio.run(process(app))
        telegram.assert_not_called()
    (file,) = tmp_path.rglob("*.md")
    assert read(file)["private"] is True and "ЛичныйМаркер" not in file.name
    assert (image.parent / ".private").exists() and image.read_bytes() == PNG
    assert image.name in file.read_text()
    assert "Пересылка сохранена" in app.messages[-1].text


def test_database_outage_strangers_and_repeats_keep_private_marker(
    tmp_path: Path,
    database: psycopg.Connection[tuple[object, ...]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    from second_brain.bot import RegistrationError
    from tests.test_capture import OWNER, TOKEN

    app = Scenario(tmp_path)
    app.message("/save_private", 1)
    post = incoming(text="PrivateMarker", forward_origin=CHANNEL)
    app.feed(
        incoming(
            text="PrivateMarker",
            forward_origin=CHANNEL,
            chat={"id": OWNER, "type": "group"},
        )
    )
    app.feed(
        incoming(
            text="PrivateMarker",
            forward_origin=CHANNEL,
            **{"from": {"id": 12, "is_bot": False, "first_name": "Demo"}},
        )
    )
    assert len(app.messages) == 1 and not asyncio.run(process(app))
    database.execute("ALTER DATABASE recovery ALLOW_CONNECTIONS false")
    try:
        with pytest.raises(RegistrationError):
            app.feed(post)
    finally:
        database.execute("ALTER DATABASE recovery ALLOW_CONNECTIONS true")
    assert "баз" in app.messages[-1].text and "принята" not in app.messages[-1].text
    assert not list(tmp_path.rglob("*.md"))
    app.feed(post)
    assert asyncio.run(process(app)) and app.read()["private"] is True
    app.message("/save_private", 3)
    app.feed(post)
    assert "🔒" in app.messages[-1].text and "сохранена" in app.messages[-1].text
    assert not asyncio.run(process(app))
    assert "🔒" in app.message("/note Вторая", 4).text
    assert "🔒" not in app.message("/note Третья", 5).text
    assert len(list(tmp_path.rglob("*.md"))) == 3
    for marker in (TOKEN, "PrivateMarker"):
        assert marker not in caplog.text and all(
            marker not in str(file) for file in tmp_path.rglob("*")
        )


def test_retry_confirmation_hides_newly_private_title_and_query(tmp_path: Path) -> None:
    from datetime import timedelta

    app = Scenario(tmp_path)
    post = incoming(
        text="Точка https://example.test/guide?token=SecretMarker",
        forward_origin=CHANNEL,
    )
    app.feed(post)
    with (
        patch.object(app, "exchange", side_effect=asyncio.CancelledError),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(process(app))
    (file,) = tmp_path.rglob("*.md")
    (file.parent / ".private").touch()
    app.now += timedelta(minutes=2)
    assert asyncio.run(process(app))
    assert "Точка" not in app.messages[-1].text and "🔒" in app.messages[-1].text
    assert "SecretMarker" in file.read_text() and "Secret" not in file.name
