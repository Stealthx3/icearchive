"""Discord's own data, turned into the archive's records. The only module that knows its shapes.

Pure functions on the JSON Discord sends, as its public documentation describes it: no connection,
no token, no library. The adapter that talks to Discord calls them for every answer and event.

**Other people's words are left out.** A reply can bring the quoted message along, and a forward
brings a copy of the forwarded one *without saying who wrote it*. Stored with this message, those
words would be sealed with the wrong member's key, and their author could neither find nor erase
them. A reply keeps the ID of what it answers.

**Polls, stickers and components (buttons) aren't kept** in the first version.

``Message.left_out`` names what was there, without its words, so that a reader doesn't take a
forward or a poll for an empty or a withheld message.

**Errors name IDs, field names and numbers, never a value.**
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

from icearchive.capture.source import (
    AttachmentLinkExpiredError,
    ChannelDeleted,
    ChannelGoneError,
    ChannelUnreadableError,
    Event,
    MessageCreated,
    MessageEdited,
    MessagesDeleted,
    RateLimitedError,
    SourceError,
    SourceUnavailableError,
)
from icearchive.model import (
    BUTTONS,
    FORWARD,
    POLL,
    STICKER,
    Attachment,
    Author,
    Channel,
    Guild,
    Message,
)
from icearchive.store.archive import snowflake_time

Data = Mapping[str, Any]

UNKNOWN_CHANNEL = 10003  # the only answer that says a channel was deleted
REPLY = 19
FORWARDED = 1  # the type of a message reference
EPHEMERAL = 1 << 6  # only the one who used a command sees it
_CONTENT_FLAGS = 1 << 18 | 1 << 19  # an application's flags: the intent, for large and small bots
_WAIT = 5.0  # seconds, when a rate limit doesn't say how long

# Posts in forum and media channels are threads of type 11.
_CHANNEL_KINDS = {
    0: "text",
    2: "voice_text",
    5: "announcement",
    10: "thread",
    11: "thread",
    12: "thread",
    13: "stage_text",
    15: "forum",
    16: "forum",
}
_PRIVATE = {10: False, 11: False, 12: True}

_MESSAGE_KINDS = {
    0: "default",
    1: "recipient_add",
    2: "recipient_remove",
    3: "call",
    4: "channel_name_change",
    5: "channel_icon_change",
    6: "channel_pinned_message",
    7: "user_join",
    8: "guild_boost",
    9: "guild_boost_tier_1",
    10: "guild_boost_tier_2",
    11: "guild_boost_tier_3",
    12: "channel_follow_add",
    18: "thread_created",
    19: "reply",
    20: "chat_input_command",
    21: "thread_starter_message",
    23: "context_menu_command",
    24: "auto_moderation_action",
    46: "poll_result",
}


class UnexpectedDataError(SourceError):
    """Discord sent something that doesn't have the documented shape. The error underneath can quote
    what a member wrote, so only its kind is kept."""

    def __init__(self, what: str, item_id: int | None, problem: str) -> None:
        super().__init__(f"unexpected {what} {item_id or 'without an ID'}: {problem}")


def _checked[T](what: str, data: Data, read: Callable[[Data], T]) -> T:
    try:
        return read(data)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
        try:
            item_id: int | None = int(data["id"])
        except (KeyError, TypeError, ValueError):
            item_id = None
        # A KeyError's text is the name of the field we asked for; any other text may be a value.
        problem = f"no {exc.args[0]}" if isinstance(exc, KeyError) else type(exc).__name__
        raise UnexpectedDataError(what, item_id, problem) from None


# ---------- records ----------


def guild(data: Data) -> Guild:
    return _checked("server", data, lambda d: Guild(int(d["id"]), d["name"]))


def channel(data: Data, guild_id: int) -> Channel | None:
    """A channel or thread; None for what holds no messages (categories, and kinds that don't exist
    yet) or isn't part of a server."""

    def read(d: Data) -> Channel | None:
        kind = _CHANNEL_KINDS.get(d["type"])
        if kind is None:
            return None
        thread = kind == "thread"
        return Channel(
            id=int(d["id"]),
            guild_id=guild_id,
            name=d["name"],
            kind=kind,
            # Without its channel a thread can't be judged; a channel may be in no category.
            parent_id=int(d["parent_id"]) if thread else _id(d.get("parent_id")),
            private=_PRIVATE.get(d["type"]),
            owner_id=_id(d.get("owner_id")) if thread else None,
        )

    return _checked("channel", data, read)


def message(data: Data) -> Message:
    """A message as Discord shows it now."""

    def read(d: Data) -> Message:
        mid, number = int(d["id"]), d["type"]
        return Message(
            id=mid,
            channel_id=int(d["channel_id"]),
            author=_author(d["author"], webhook=d.get("webhook_id") is not None),
            created_at=snowflake_time(mid),  # as gaps count it, to the millisecond
            content=d["content"],
            kind=_MESSAGE_KINDS.get(number, f"type_{int(number)}"),
            reply_to_id=_id((d.get("message_reference") or {}).get("message_id"))
            if number == REPLY
            else None,
            pinned=bool(d.get("pinned", False)),
            edited_at=_time(d["edited_timestamp"]),
            embeds=tuple(dict(e) for e in d["embeds"]),
            mentions=tuple(int(u["id"]) for u in d["mentions"]),
            attachments=tuple(_attachment(a) for a in d["attachments"]),
            left_out=_left_out(d),
        )

    return _checked("message", data, read)


def _left_out(d: Data) -> tuple[str, ...]:
    forwarded = (d.get("message_reference") or {}).get("type") == FORWARDED
    there = (
        (FORWARD, forwarded or d.get("message_snapshots")),
        (POLL, d.get("poll")),
        (STICKER, d.get("sticker_items") or d.get("stickers")),
        (BUTTONS, d.get("components")),
    )
    return tuple(kind for kind, found in there if found)


def _author(d: Data, webhook: bool) -> Author:
    return Author(
        id=int(d["id"]),
        is_bot=bool(d.get("bot", False)) or bool(d.get("system", False)),
        username=d["username"],
        display_name=d.get("global_name") or d["username"],
        avatar=d.get("avatar"),
        webhook=webhook,
    )


def _attachment(d: Data) -> Attachment:
    return Attachment(
        id=int(d["id"]),
        filename=d["filename"],
        url=d["url"],
        description=d.get("description"),
        content_type=d.get("content_type"),
        size=int(d["size"]),
        width=d.get("width"),
        height=d.get("height"),
    )


def _id(value: str | int | None) -> int | None:
    return None if value is None else int(value)


def _time(value: str | None) -> datetime | None:
    if value is None:
        return None
    when = datetime.fromisoformat(value)
    if when.tzinfo is None:
        raise ValueError
    return when.astimezone(UTC)


# ---------- events ----------


def event(name: str, data: Data, guild_id: int) -> Event | None:
    """A gateway event the archive acts on; None for every other one, and for other servers and
    direct messages. A lost connection isn't here: the adapter itself notices that."""
    if name not in _EVENTS or str(data.get("guild_id")) != str(guild_id):
        return None
    return _checked(name.lower().replace("_", " "), data, _EVENTS[name])


def _created(d: Data) -> Event | None:
    return None if _for_one_member(d) else MessageCreated(message(d))


def _edited(d: Data) -> Event | None:
    """Without an edit time the member changed nothing: a link preview was loaded, say."""
    if d.get("edited_timestamp") is None or _for_one_member(d):
        return None
    return MessageEdited(message(d))


def _for_one_member(d: Data) -> bool:
    return bool(d.get("flags", 0) & EPHEMERAL)


_EVENTS: dict[str, Callable[[Data], Event | None]] = {
    "MESSAGE_CREATE": _created,
    "MESSAGE_UPDATE": _edited,
    "MESSAGE_DELETE": lambda d: MessagesDeleted(int(d["channel_id"]), (int(d["id"]),)),
    "MESSAGE_DELETE_BULK": lambda d: MessagesDeleted(
        int(d["channel_id"]), tuple(int(i) for i in d["ids"])
    ),
    "CHANNEL_DELETE": lambda d: ChannelDeleted(int(d["id"])),
    "THREAD_DELETE": lambda d: ChannelDeleted(int(d["id"])),
}


# ---------- answers about the bot and the time ----------


def may_see_content(application: Data) -> bool:
    """From the bot's own application, asked for freshly: whether the message content intent is
    switched on in the Developer Portal."""
    return _checked("application", application, lambda d: bool(d["flags"] & _CONTENT_FLAGS))


def answered_at(headers: Mapping[str, str]) -> datetime:
    """Discord's own time of an answer, from its ``Date`` header. Never this machine's clock."""
    value = next((v for k, v in headers.items() if k.lower() == "date"), None)
    try:
        when = parsedate_to_datetime(value) if value else None
    except (TypeError, ValueError):
        when = None
    if when is None or when.tzinfo is None:
        raise SourceUnavailableError
    return when.astimezone(UTC)


# ---------- refusals ----------


def refusal(status: int, retry_after: float | None = None) -> SourceError | None:
    """What a refused request means whatever it was about; None if that depends on it."""
    if status == 429:
        return RateLimitedError(_WAIT if retry_after is None else max(0.0, float(retry_after)))
    if status >= 500 or status in (401, 408):  # 401: the token; no channel is to blame
        return SourceUnavailableError(status)
    return None


def channel_refusal(
    channel_id: int, status: int, code: int = 0, retry_after: float | None = None
) -> SourceError:
    """A request about a channel was refused. Only "unknown channel" says it was deleted; a missing
    permission, and everything we don't know, says it can't be read."""
    general = refusal(status, retry_after)
    if general is not None:
        return general
    if status == 404 and code == UNKNOWN_CHANNEL:
        return ChannelGoneError(channel_id)
    return ChannelUnreadableError(channel_id)


def file_refusal(attachment_id: int, status: int, retry_after: float | None = None) -> SourceError:
    """A file wasn't given out. The file server doesn't say whether it was deleted or only its
    address has expired, so it is always the second: then the message is read again, and decides."""
    return refusal(status, retry_after) or AttachmentLinkExpiredError(attachment_id)


def messages(page: Sequence[Data]) -> tuple[Message, ...]:
    """A history page, in Discord's order. Nothing is left out: an empty page means the end."""
    return tuple(message(m) for m in page)
