import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from aiogram.types import BotCommandScopeChat, ForceReply, InlineKeyboardMarkup, User

from second_brain.telegram_menu import register_commands
from tests.integration.scenario import Scenario
from tests.test_capture import OWNER, incoming

pytestmark = pytest.mark.usefixtures("database")


def test_owner_menu_drafts_and_navigation(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    me = User(id=app.bot.id, is_bot=True, first_name="Test", username="DemoTasksBot")
    with patch.object(app.bot, "me", AsyncMock(return_value=me)):
        app.feed(incoming(text="/start", chat={"id": OWNER, "type": "group"}))
        assert not app.messages
        menu = app.message("/menu")
        assert isinstance(menu.reply_markup, InlineKeyboardMarkup)
        links = [
            b.url for row in menu.reply_markup.inline_keyboard for b in row if b.url
        ]
        assert len(links) == 2
        for link, cmd in zip(links, ("/task ", "/note "), strict=True):
            url = urlsplit(link)
            assert (url.scheme, url.netloc, url.path) == (
                "https",
                "t.me",
                "/DemoTasksBot",
            )
            assert parse_qs(url.query) == {"text": [cmd]}
        app.click(menu, "Сегодня", sender=OWNER + 1)
        app.click(menu, "Сегодня", group=True)
        assert app.messages == [menu]
        app.click(menu, "Сегодня")
        assert "Нет задач" in app.messages[-1].text
        assert not list((tmp_path / "Inbox").glob("*.md"))
        app.message("/task Завтра в 12:00 Позвонить", 9)
        app.click(menu, "Сегодня")
        listing = app.messages[-1]
        assert "Сегодня" in listing.text and "Выберите дело" in listing.text
        assert "/open_" not in listing.text and "Europe/Moscow" not in listing.text
        assert listing.entities and listing.entities[0].type == "bold"
        app.click(listing, "12:00 · Позвонить", sender=OWNER + 1)
        assert app.messages[-1] == listing
        app.click(listing, "12:00 · Позвонить")
        card = app.messages[-1]
        assert (
            card.text.startswith("📅 Позвонить\n\n")
            and "Europe/Moscow" not in card.text
        )
        app.click(card, "Выполнено")
        app.click(listing, "12:00 · Позвонить")
        assert "не найдена" in app.messages[-1].text


@pytest.mark.parametrize(
    ("cmd", "body", "kind"),
    [("/task", "Идея", "task"), ("/note", "Завтра позвонить", "note")],
    ids=["task", "note"],
)
def test_empty_command_prompts_for_a_scoped_reply(
    tmp_path: Path, cmd: str, body: str, kind: str
) -> None:
    app = Scenario(tmp_path)
    q = app.message(cmd)
    assert isinstance(q.reply_markup, ForceReply)
    assert not list(tmp_path.rglob("*.md"))
    app.restart()
    reply = incoming(
        message_id=101,
        text=q.text,
        **{"from": {"id": app.bot.id, "is_bot": True, "first_name": "Demo"}},
    ).message
    update = incoming(message_id=12, text=body, reply_to_message=reply, date=app.sent)
    app.feed(update)
    app.feed(update)
    assert app.read().get("type", "note") == kind and app.read()["body"] == body


def test_native_commands_are_private_and_draft_does_not_leak(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    with patch.object(app.bot, "set_my_commands", AsyncMock()) as api:
        asyncio.run(register_commands(app.bot, OWNER))
        assert api.await_args is not None
        scope = api.await_args.kwargs["scope"]
        assert isinstance(scope, BotCommandScopeChat) and scope.chat_id == OWNER
        assert {"menu", "today", "task", "note"} <= {
            cmd.command for cmd in api.await_args.args[0]
        }
    prompt = app.message("/task")
    forged = incoming(text=prompt.text, message_id=111).message
    app.feed(incoming(text="Идея для статьи", message_id=10, reply_to_message=forged))
    assert "type" not in app.read()
    assert "08:05 Москва" in app.message("/settings 08:05", 20).text
    app.message("/settings 09:00 Asia/Tokyo", 21)
    assert "08:45 Asia/Tokyo" in app.message("/settings 08:45", 22).text


def test_digest_buttons_follow_task_identity_after_reordering(tmp_path: Path) -> None:
    app = Scenario(tmp_path)
    app.message("/task Завтра в 12:00 Звонок", 10)
    app.message("/task Завтра в 15:00 Встреча", 11)
    (summary,) = app.tick("2026-10-06T07:00Z")
    app.click(summary, "Весь день")
    summary = app.messages[-1]
    assert isinstance(summary.reply_markup, InlineKeyboardMarkup)
    names = [b.text for row in summary.reply_markup.inline_keyboard for b in row]
    assert names[:2] == ["12:00 · Звонок", "15:00 · Встреча"]
    assert "Europe/Moscow" not in summary.text and "/open_" not in summary.text
    app.click(app.open_task(summary, 1), "Выполнено")
    assert "Встреча" in app.open_task(summary, 2).text
    assert "не найдена" in app.open_task(summary, 1).text
