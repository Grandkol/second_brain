"""Translate Telegram entities to inert Obsidian Markdown."""

import re
from html import escape

from aiogram.types import (
    Message,
    MessageEntity,
    MessageOriginChannel,
    MessageOriginChat,
    MessageOriginUser,
)
from aiogram.utils.text_decorations import MarkdownDecoration

from second_brain.article_content import link
from second_brain.link_collections import extract_links


class PostMarkdown(MarkdownDecoration):
    def quote(self, value: str) -> str:
        return re.sub(r"([\\`*_{}\[\]#!|~$%])", r"\\\1", escape(value, quote=False))

    def apply_entity(self, entity: MessageEntity, text: str) -> str:
        kind = entity.type
        marker = {"bold": "**", "italic": "*", "strikethrough": "~~"}.get(kind)
        if marker:
            return f"{marker}{text}{marker}"
        if kind in ("blockquote", "expandable_blockquote"):
            return "> " + text.replace("\n", "\n> ")
        if kind in ("code", "pre"):
            literal = entity.extract_from(self.original)
            width = max(map(len, re.findall(r"`+", literal)), default=0) + 1
            if kind == "code":
                fence = "`" * width
                return f"{fence} {literal} {fence}"
            fence = "`" * max(3, width)
            return f"{fence}\n{literal}\n{fence}"
        if kind in ("url", "text_link"):
            address = link(entity.url or entity.extract_from(self.original))
            if address:
                return f"[{text}]({address})"
        return text

    def render(self, text: str, entities: list[MessageEntity] | None) -> str:
        self.original = text
        try:
            return self.unparse(text, entities)
        except (ValueError, RecursionError):
            return self.quote(text)


def forwarded_post(message: Message) -> dict[str, str]:
    origin = message.forward_origin
    date = origin.date if origin else message.forward_date
    author = ""
    url = ""
    fields = {}
    if isinstance(origin, MessageOriginChannel):
        author = origin.author_signature or origin.chat.title or ""
        fields = {
            "channel_id": str(origin.chat.id),
            "post_id": str(origin.message_id),
            "channel": origin.chat.title or "",
        }
        username = origin.chat.username
        if username and re.fullmatch(r"[a-zA-Z0-9_]+", username):
            url = f"https://t.me/{username}/{origin.message_id}"
    elif isinstance(origin, MessageOriginUser):
        author = origin.sender_user.full_name
    elif isinstance(origin, MessageOriginChat):
        author = origin.author_signature or origin.sender_chat.title or ""
    text = message.text or message.caption or ""
    entities = message.entities or message.caption_entities
    return {
        **fields,
        "author": author,
        "url": url,
        "published": date.isoformat() if date else "",
        "created": message.date.isoformat(),
        "text": text,
        "links": "\n".join(extract_links(text, entities).urls),
        "markdown": PostMarkdown().render(text, entities),
    }
