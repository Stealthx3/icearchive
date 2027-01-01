"""Discord's own data, turned into the archive's records. The only module that knows its shapes.

Pure functions on the JSON Discord sends, as its public documentation describes it: no connection,
no token, no library. The adapter that talks to Discord calls them for every answer and event.

**Other people's words are left out.** A reply can bring the quoted message along, and a forward
brings a copy of the forwarded one *without saying who wrote it*. Stored with this message, those
words would be sealed with the wrong member's key, and their author could neither find nor erase
them. A reply keeps the ID of what it answers. When a thread is started or renamed, Discord posts a
message with the thread's name, which can quote anybody: the name stays with the thread only.

**Polls, stickers and components (buttons) aren't kept** in the first version.

``Message.left_out`` names what was there, without its words, so that a reader doesn't take a
forward or a poll for an empty or a withheld message.

**Errors name IDs, field names and numbers, never a value.**
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

from icearchive.capture.source import (
    AttachmentLinkExpiredError,
    ChannelDeleted,
    ChannelGoneError,
    ChannelList,
    ChannelUnreadableError,
    Event,
    Malformed,
    MessageCreated,
    MessageEdited,
    MessageGoneError,
    MessagesDeleted,
    NotUnderstood,
    RateLimitedError,
    SourceError,
    SourceUnavailableError,
    UnexpectedDataError,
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

UNKNOWN_MESSAGE = 10008  # the only answer that says a message was deleted
UNKNOWN_CHANNEL = 10003  # the only answer that says a channel was deleted
REPLY = 19
FORWARDED = 1  # the type of a message reference
EPHEMERAL = 1 << 6  # only the one who used a command sees it
_CONTENT_FLAGS = 1 << 18 | 1 << 19  # an application's flags: the intent, for large and small bots
_WAIT = 5.0  # seconds, when a rate limit doesn't say how long
_WAIT_LEAST, _WAIT_MOST = 0.5, 3600.0  # asking too early only brings the next limit
_POLL_ENDED = 46
# Discord posts these, and they can quote anybody. Nothing they say is kept: 4 and 18 hold a
# thread's name, 24 what automatic moderation blocked, 46 a poll's question and answer.
_QUOTES_ANYBODY = frozenset({4, 18, 24, _POLL_ENDED})
_POLL_RESULT = "poll_result"  # the type of an embed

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


# Everything Discord documents for a message, kept or not. What isn't here is new, and is reported.
_MESSAGE_FIELDS = frozenset(
    {
        "activity",
        "actor",
        "application",
        "application_id",
        "attachments",
        "author",
        "call",
        "channel_id",
        "channel_type",
        "components",
        "content",
        "edited_timestamp",
        "embeds",
        "flags",
        "guild_id",
        "id",
        "interaction",
        "interaction_metadata",
        "member",
        "mention_channels",
        "mention_everyone",
        "mention_roles",
        "mentions",
        "message_reference",
        "message_snapshots",
        "nonce",
        "pinned",
        "poll",
        "position",
        "reactions",
        "referenced_message",
        "resolved",
        "role_subscription_data",
        "shared_client_theme",
        "sticker_items",
        "stickers",
        "thread",
        "timestamp",
        "tts",
        "type",
        "webhook_id",
    }
)
_FIELD_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _checked[T](what: str, data: Data, read: Callable[[Data], T]) -> T:
    try:
        return read(data)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError) as exc:
        # The error can quote what a member wrote, so only its kind is kept.
        try:
            item_id: int | None = _id(data["id"])
        except (KeyError, TypeError, ValueError):
            item_id = None
        # A KeyError's text is the name of the field we asked for; any other text may be a value.
        problem = f"no {exc.args[0]}" if isinstance(exc, KeyError) else type(exc).__name__
        raise UnexpectedDataError(what, item_id, problem) from None


# ---------- values ----------


def _id(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise TypeError
    number = int(value)
    if not 0 < number < 1 << 63:
        raise ValueError
    return number


def _type(d: Data) -> int:
    """A type sent as text is an error: it would get past every rule for that kind."""
    value = d["type"]
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError
    return value


def _maybe_id(value: Any) -> int | None:
    return None if value is None else _id(value)


def _text(d: Data, field: str) -> str:
    """Null isn't an empty text: taken for one, it would replace what a member wrote."""
    value = d[field]
    if not isinstance(value, str):
        raise KeyError(field)
    return value


def _maybe_text(d: Data, field: str) -> str | None:
    return None if d.get(field) is None else _text(d, field)


# ---------- records ----------


def guild(data: Data) -> Guild:
    return _checked("server", data, lambda d: Guild(_id(d["id"]), _text(d, "name")))


def channel_list(items: Iterable[Data], guild_id: int, at: datetime) -> ChannelList:
    """Channels and threads: those that hold messages, and those nobody understands."""
    good, malformed, nameless = [], [], False
    for item in items:
        try:
            found = channel(item, guild_id)
        except UnexpectedDataError as exc:
            if exc.item_id is None:
                nameless = True
            else:
                malformed.append(Malformed(exc.item_id, exc.problem))
        else:
            if found is not None:
                good.append(found)
    return ChannelList(tuple(good), at, tuple(malformed), nameless)


def channel(data: Data, guild_id: int) -> Channel | None:
    """A channel or thread; None for what holds no messages (categories, and kinds that don't exist
    yet) or isn't part of a server."""

    def read(d: Data) -> Channel | None:
        kind = _CHANNEL_KINDS.get(_type(d))
        if kind is None:
            return None
        thread = kind == "thread"
        return Channel(
            id=_id(d["id"]),
            guild_id=guild_id,
            name=_text(d, "name"),
            kind=kind,
            # Without its channel a thread can't be judged; a channel may be in no category.
            parent_id=_id(d["parent_id"]) if thread else _maybe_id(d.get("parent_id")),
            private=_PRIVATE.get(d["type"]),
            owner_id=_maybe_id(d.get("owner_id")) if thread else None,
        )

    return _checked("channel", data, read)


def message(data: Data) -> Message:
    """A message as Discord shows it now."""

    def read(d: Data) -> Message:
        mid, number = _id(d["id"]), _type(d)
        found = Message(
            id=mid,
            channel_id=_id(d["channel_id"]),
            author=_author(d["author"], webhook=d.get("webhook_id") is not None),
            created_at=snowflake_time(mid),  # as gaps count it, to the millisecond
            content=_text(d, "content"),
            kind=_MESSAGE_KINDS.get(number, f"type_{number}"),
            reply_to_id=_maybe_id((d.get("message_reference") or {}).get("message_id"))
            if number == REPLY
            else None,
            reply_to_author_id=_maybe_id(
                ((d.get("referenced_message") or {}).get("author") or {}).get("id")
            )
            if number == REPLY
            else None,
            pinned=bool(d.get("pinned", False)),
            edited_at=_time(d["edited_timestamp"]),
            embeds=tuple(dict(e) for e in d["embeds"] if e.get("type") != _POLL_RESULT),
            mentions=tuple(_id(u["id"]) for u in d["mentions"]),
            attachments=tuple(_attachment(a) for a in d["attachments"]),
            left_out=_left_out(d),
            unknown_fields=_unknown_fields(d),
        )
        if number in _QUOTES_ANYBODY:
            return replace(found, content="", embeds=(), mentions=(), attachments=())
        return found

    return _checked("message", data, read)


def _unknown_fields(d: Data) -> tuple[str, ...]:
    """Names only. They are Discord's; a name that doesn't look like one isn't repeated."""
    new = d.keys() - _MESSAGE_FIELDS
    return tuple(sorted({n if _FIELD_NAME.fullmatch(n) else "(not a field name)" for n in new}))


def _has_poll_result(d: Data) -> bool:
    return any(e.get("type") == _POLL_RESULT for e in d["embeds"])


def _left_out(d: Data) -> tuple[str, ...]:
    forwarded = (d.get("message_reference") or {}).get("type") == FORWARDED
    there = (
        (FORWARD, forwarded or d.get("message_snapshots")),
        (POLL, d.get("poll") or d["type"] == _POLL_ENDED or _has_poll_result(d)),
        (STICKER, d.get("sticker_items") or d.get("stickers")),
        (BUTTONS, d.get("components")),
    )
    return tuple(kind for kind, found in there if found)


def _author(d: Data, webhook: bool) -> Author:
    return Author(
        id=_id(d["id"]),
        is_bot=bool(d.get("bot", False)) or bool(d.get("system", False)),
        username=_text(d, "username"),
        display_name=_maybe_text(d, "global_name") or _text(d, "username"),
        avatar=_maybe_text(d, "avatar"),
        webhook=webhook,
    )


def _attachment(d: Data) -> Attachment:
    return Attachment(
        id=_id(d["id"]),
        filename=_text(d, "filename"),
        url=_text(d, "url"),
        description=_maybe_text(d, "description"),
        content_type=_maybe_text(d, "content_type"),
        size=int(d["size"]),
        width=d.get("width"),
        height=d.get("height"),
    )


def _time(value: str | None) -> datetime | None:
    if value is None:
        return None
    when = datetime.fromisoformat(value)
    if when.tzinfo is None:
        raise ValueError
    return when.astimezone(UTC)


# ---------- events ----------


def event(name: str, data: Data, guild_id: int) -> Event | None:
    """A gateway event the archive acts on; None for every other one, and for other servers. A lost
    connection isn't here: the adapter itself notices that.

    Naming the server is optional for Discord. A deletion that doesn't is taken as ours: its IDs
    exist only once, so one from elsewhere removes nothing. A message that doesn't isn't understood.

    Never an error: that would end the stream, and what changed would be forgotten."""
    if name not in _EVENTS:
        return None

    def read(d: Data) -> Event | None:
        where = _maybe_id(d.get("guild_id"))
        if where is not None and where != guild_id:
            return None
        found = _EVENTS[name](d)
        if where is None and isinstance(found, MessageCreated | MessageEdited):
            raise KeyError("guild_id")
        return found

    try:
        return _checked(name.lower().replace("_", " "), data, read)
    except UnexpectedDataError as exc:
        return _not_understood(name, data, exc.problem)


def _not_understood(name: str, data: Data, problem: str) -> NotUnderstood:
    ids: list[int] = []
    if name.startswith("MESSAGE_"):
        many = _get(data, "ids") if name == "MESSAGE_DELETE_BULK" else [_get(data, "id")]
        ids, _ = _usable_ids(many if isinstance(many, list) else [])
    channel, _ = _usable_ids([_get(data, "channel_id")])
    return NotUnderstood(channel[0] if channel else None, tuple(ids), "DELETE" in name, problem)


def _get(data: Any, field: str) -> Any:
    return data.get(field) if isinstance(data, dict) else None


def _usable_ids(values: list[Any]) -> tuple[list[int], bool]:
    """The IDs among them, and whether that was all."""
    found = []
    for value in values:
        try:
            found.append(_id(value))
        except (TypeError, ValueError):
            continue
    return found, len(found) == len(values)


def _bulk_deleted(d: Data) -> Event:
    if not isinstance(d["ids"], list):
        raise TypeError
    ids, complete = _usable_ids(d["ids"])
    return MessagesDeleted(_id(d["channel_id"]), tuple(ids), incomplete=not complete)


def _created(d: Data) -> Event | None:
    return None if _for_one_member(d) else MessageCreated(message(d))


def _edited(d: Data) -> Event | None:
    """If the edit time is null the member changed nothing: a link preview was loaded, say. If the
    field is missing, nobody knows whether they did."""
    if _for_one_member(d) or d["edited_timestamp"] is None:
        return None
    return MessageEdited(message(d))


def _for_one_member(d: Data) -> bool:
    return bool(d.get("flags", 0) & EPHEMERAL)


_EVENTS: dict[str, Callable[[Data], Event | None]] = {
    "MESSAGE_CREATE": _created,
    "MESSAGE_UPDATE": _edited,
    "MESSAGE_DELETE": lambda d: MessagesDeleted(_id(d["channel_id"]), (_id(d["id"]),)),
    "MESSAGE_DELETE_BULK": _bulk_deleted,
    "CHANNEL_DELETE": lambda d: ChannelDeleted(_id(d["id"])),
    "THREAD_DELETE": lambda d: ChannelDeleted(_id(d["id"])),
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
        wait = _WAIT if retry_after is None or math.isnan(retry_after) else float(retry_after)
        return RateLimitedError(min(max(wait, _WAIT_LEAST), _WAIT_MOST))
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


def message_refusal(
    channel_id: int, message_id: int, status: int, code: int = 0, retry_after: float | None = None
) -> SourceError:
    """A request for one message was refused. Only "unknown message" says that it was deleted."""
    if status == 404 and code == UNKNOWN_MESSAGE:
        return MessageGoneError(message_id)
    return channel_refusal(channel_id, status, code, retry_after)


def file_refusal(attachment_id: int, status: int, retry_after: float | None = None) -> SourceError:
    """A file wasn't given out. The file server doesn't say whether it was deleted or only its
    address has expired, so it is always the second: then the message is read again, and decides."""
    return refusal(status, retry_after) or AttachmentLinkExpiredError(attachment_id)


def message_or_malformed(data: Data) -> Message | Malformed:
    """One message that is certainly there. Without a usable ID nobody could say which one."""
    try:
        return message(data)
    except UnexpectedDataError as exc:
        if exc.item_id is None:
            raise
        return Malformed(exc.item_id, exc.problem)


def messages(page: Sequence[Data]) -> tuple[Message | Malformed, ...]:
    """A history page, in Discord's order. Nothing is left out: an empty page means the end. A
    message without a usable ID spoils the page: nobody could say which one is missing."""
    return tuple(message_or_malformed(m) for m in page)
