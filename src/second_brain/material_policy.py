"""Current capture policy. Legacy formats remain readable in existing Vaults."""

# Offline archive tests also exercise the previous capture formats. Neither option
# can be enabled by Telegram, database settings, environment variables or a key.
WEB_IMAGES = False
SOURCE_SUMMARIES = False
RETIRED_AI = {"summary", "verify"}


def text_only(scope: str) -> bool:
    return not WEB_IMAGES or scope == "text"
