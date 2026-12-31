"""Synthetic Discord data for tests: made-up servers, channels, members, messages. No real data."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from icearchive.model import Attachment, Author, Message

GUILD = 910000000000000001
GENERAL = 910000000000000010
MEDIA = 910000000000000011
UNLISTED = 910000000000000012

ALEX = Author(910000000000000100, username="alex.example", display_name="Alex Example")
SAM = Author(910000000000000101, username="sam.sample", display_name="Sam Sample")
ROBIN = Author(910000000000000102, username="robin.test", display_name="Robin Test")
BOT = Author(910000000000000199, is_bot=True, username="helper-bot", display_name="Helper")

T0 = datetime(2025, 3, 1, 12, 0, tzinfo=UTC)


def message(
    mid: int,
    author: Author = ALEX,
    channel: int = GENERAL,
    content: str | None = None,
    minutes: int = 0,
    attachments: tuple[Attachment, ...] = (),
) -> Message:
    return Message(
        id=mid,
        channel_id=channel,
        author=author,
        created_at=T0 + timedelta(minutes=minutes or mid % 10_000),
        content=content
        if content is not None
        else f"synthetic message {mid} by {author.display_name}",
        attachments=attachments,
    )


def image(aid: int, name: str = "picture.png") -> Attachment:
    return Attachment(
        aid,
        name,
        url=f"https://cdn.example.net/{aid}/{name}",
        content_type="image/png",
        size=1024,
        width=32,
        height=32,
    )
