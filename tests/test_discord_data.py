"""Discord's shapes, as its public documentation describes them, with made-up IDs and words."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from icearchive.capture import discord_data as discord
from icearchive.capture import source
from icearchive.capture.source import (
    AttachmentLinkExpiredError,
    ChannelDeleted,
    ChannelGoneError,
    ChannelUnreadableError,
    Malformed,
    MessageCreated,
    MessageEdited,
    MessageGoneError,
    MessagesDeleted,
    RateLimitedError,
    SourceUnavailableError,
    UnexpectedDataError,
)
from icearchive.store.archive import snowflake_at
from tests.synthetic import ALEX, GENERAL, GUILD, SAM, T0

MID = snowflake_at(T0) + 1
OTHER = "words of somebody else"
JSON = dict[str, Any]


def user(author: Any = ALEX, **more: Any) -> JSON:
    return {
        "id": str(author.id),
        "username": author.username,
        "discriminator": "0",
        "global_name": author.display_name,
        "avatar": None,
        **more,
    }


def msg(**more: Any) -> JSON:
    return {
        "id": str(MID),
        "channel_id": str(GENERAL),
        "author": user(),
        "content": "made-up words",
        "timestamp": "2025-03-01T12:00:00.000000+00:00",
        "edited_timestamp": None,
        "tts": False,
        "mention_everyone": False,
        "mentions": [],
        "mention_roles": [],
        "attachments": [],
        "embeds": [],
        "pinned": False,
        "type": 0,
        **more,
    }


def file(**more: Any) -> JSON:
    return {
        "id": "910000000000005001",
        "filename": "picture.png",
        "size": 1024,
        "url": "https://cdn.example.net/picture.png?ex=1&is=2&hm=3",
        "proxy_url": "https://media.example.net/picture.png",
        **more,
    }


def of_guild(data: JSON) -> JSON:
    return {**data, "guild_id": str(GUILD)}


# ---------- messages ----------


def test_an_ordinary_message() -> None:
    got = discord.message(
        msg(
            mentions=[user(SAM)],
            attachments=[file(width=4, height=3, content_type="image/png")],
            embeds=[{"type": "link", "url": "https://example.com"}],
            pinned=True,
        )
    )
    assert (got.id, got.channel_id, got.author) == (MID, GENERAL, ALEX)
    assert (got.content, got.kind, got.pinned) == ("made-up words", "default", True)
    assert got.created_at == T0
    assert got.edited_at is None
    assert got.mentions == (SAM.id,)
    assert got.embeds == ({"type": "link", "url": "https://example.com"},)
    (att,) = got.attachments
    assert (att.id, att.size, att.width, att.height) == (910000000000005001, 1024, 4, 3)
    assert att.description is None


def test_an_edited_message_in_any_zone() -> None:
    got = discord.message(msg(edited_timestamp="2025-03-01T14:30:00+02:00"))
    assert got.edited_at == datetime(2025, 3, 1, 12, 30, tzinfo=UTC)


def test_a_reply_keeps_the_id_and_not_the_words() -> None:
    got = discord.message(
        msg(
            type=19,
            message_reference={"type": 0, "message_id": "7", "channel_id": str(GENERAL)},
            referenced_message=msg(id="7", author=user(SAM), content=OTHER),
        )
    )
    assert (got.kind, got.reply_to_id, got.reply_to_author_id) == ("reply", 7, SAM.id)
    assert OTHER not in str(got.payload())
    assert "reply_to_author_id" not in got.payload()  # only asked whether they left


def test_a_forward_keeps_nothing_of_the_other_message() -> None:
    """Discord doesn't say who wrote the forwarded words, so nobody could have them erased."""
    copy = {"type": 0, "content": OTHER, "embeds": [], "attachments": [file(description=OTHER)]}
    got = discord.message(
        msg(
            content="",
            flags=1 << 14,
            message_reference={"type": 1, "message_id": "7", "channel_id": "8"},
            message_snapshots=[{"message": copy}],
        )
    )
    assert got.is_blank
    assert got.payload()["left_out"] == ["forwarded message"]
    assert got.reply_to_id is None
    assert OTHER not in str(got.payload())


POLL = {"question": {"text": OTHER}, "answers": [{"poll_media": {"text": OTHER}}]}


@pytest.mark.parametrize(
    ("more", "said", "blank"),
    [
        # Stickers come without the intent too, so a text beside them may be missing.
        ({"sticker_items": [{"id": "1", "name": OTHER}]}, "sticker", True),
        # Without the intent these two aren't there at all.
        ({"poll": POLL}, "poll", False),
        ({"components": [{"type": 1, "label": OTHER}]}, "buttons", False),
    ],
)
def test_what_is_not_kept_is_named_without_its_words(more: JSON, said: str, blank: bool) -> None:
    got = discord.message(msg(content="", **more))
    assert got.payload()["left_out"] == [said]
    assert OTHER not in str(got.payload())
    assert got.is_blank is blank


def test_an_ordinary_payload_names_nothing() -> None:
    assert "left_out" not in discord.message(msg()).payload()


@pytest.mark.parametrize(
    ("kind", "blank"),
    [
        (0, True),
        (19, True),
        (99, True),
        (4, False),
        (6, False),
        (7, False),
        (18, False),
        (21, False),
    ],
)
def test_blank_by_nature(kind: int, blank: bool) -> None:
    """Discord wrote "joined the server" itself: a blank one hides no member's words."""
    assert discord.message(msg(type=kind, content="")).is_blank is blank


@pytest.mark.parametrize("kind", [4, 18])
def test_a_threads_name_is_no_message_text(kind: int) -> None:
    """Discord posts it in the name of whoever started or renamed the thread, and the name can quote
    somebody else. It is kept with the thread, where every rule about names holds."""
    got = discord.message(msg(type=kind, content=OTHER, mentions=[user(SAM)]))
    assert OTHER not in str(got.payload())
    assert got.mentions == ()
    assert not got.is_blank


def test_a_polls_result_quotes_the_poll() -> None:
    fields = [
        {"name": "poll_question_text", "value": OTHER},
        {"name": "victor_answer_text", "value": OTHER},
    ]
    link = {"type": "link", "url": "https://example.com"}
    result = {"type": "poll_result", "fields": fields}
    anywhere = discord.message(msg(embeds=[result, link]))
    assert anywhere.embeds == (link,)
    assert anywhere.left_out == ("poll",)
    more = {"mentions": [user(SAM)], "attachments": [file(description=OTHER)]}
    for embeds in ([result, link], []):  # without the intent there are none
        got = discord.message(msg(type=46, content=OTHER, embeds=embeds, **more))
        assert got.payload() == {**NOTHING, "left_out": ["poll"]}
        assert got.attachments == ()
        assert not got.is_blank


NOTHING = {"content": "", "embeds": [], "mentions": []}


def test_what_auto_moderation_blocked_is_not_kept() -> None:
    alert = {"type": "auto_moderation_message", "description": OTHER}
    more = {"mentions": [user(SAM)], "attachments": [file(description=OTHER)]}
    got = discord.message(msg(type=24, content=OTHER, embeds=[alert], **more))
    assert got.payload() == NOTHING
    assert got.attachments == ()
    assert not got.is_blank  # nothing of it is kept, so nothing can be missing


@pytest.mark.parametrize("kind", ["18", 18.0, True, None])
def test_a_type_is_a_whole_number(kind: object) -> None:
    """Anything else would get past the rules for its kind, and a channel would seem to be gone."""
    with pytest.raises(UnexpectedDataError):
        discord.message(msg(type=kind, content=OTHER))
    with pytest.raises(UnexpectedDataError):
        discord.channel({**raw_channel(0), "type": kind}, GUILD)


def test_new_fields_are_named_and_never_quoted() -> None:
    got = discord.message(msg(hologram={"text": OTHER}, **{f"{OTHER} <@5>": 1}))
    assert got.unknown_fields == ("(not a field name)", "hologram")
    assert OTHER not in repr(got)
    assert "hologram" not in str(got.payload())
    everything = msg(poll=POLL, components=[], thread={}, reactions=[], guild_id="1", member={})
    assert discord.message(everything).unknown_fields == ()


def test_who_wrote_it() -> None:
    assert discord.message(msg(author=user(bot=True))).author.is_bot
    assert discord.message(msg(author=user(system=True))).author.is_bot
    hook = discord.message(msg(author={"id": "5", "username": "x"}, webhook_id="5")).author
    assert hook.webhook
    assert not discord.message(msg()).author.webhook
    assert discord.message(msg(author=user(global_name=None))).author.display_name == "alex.example"


def test_a_kind_nobody_knew_yet() -> None:
    assert discord.message(msg(type=99)).kind == "type_99"


def test_a_page_keeps_its_order_and_length() -> None:
    page = [msg(id="9"), msg(id="8", type=7, content=""), msg(id="7")]
    assert [m.id for m in discord.messages(page)] == [9, 8, 7]
    assert discord.messages([]) == ()


# ---------- channels ----------


def raw_channel(kind: int, **more: Any) -> JSON:
    return {"id": "5", "type": kind, "name": "a name", "parent_id": None, **more}


@pytest.mark.parametrize(
    ("kind", "ours"),
    [
        (0, "text"),
        (2, "voice_text"),
        (5, "announcement"),
        (13, "stage_text"),
        (15, "forum"),
        (16, "forum"),
    ],
)
def test_channels(kind: int, ours: str) -> None:
    got = discord.channel(raw_channel(kind, parent_id="4", owner_id="3"), GUILD)
    assert got is not None
    assert (got.id, got.guild_id, got.kind, got.parent_id) == (5, GUILD, ours, 4)
    assert (got.private, got.owner_id) == (None, None)


@pytest.mark.parametrize(("kind", "private"), [(10, False), (11, False), (12, True)])
def test_threads(kind: int, private: bool) -> None:
    got = discord.channel(raw_channel(kind, parent_id="4", owner_id=str(SAM.id)), GUILD)
    assert got is not None
    assert (got.kind, got.private, got.owner_id, got.parent_id) == ("thread", private, SAM.id, 4)


@pytest.mark.parametrize("kind", [1, 3, 4, 14, 99])
def test_what_is_no_channel_to_archive(kind: int) -> None:
    assert discord.channel(raw_channel(kind), GUILD) is None


def test_a_channel_without_a_name_is_refused() -> None:
    with pytest.raises(UnexpectedDataError):
        discord.channel(raw_channel(0, name=None), GUILD)


def test_a_thread_without_its_channel_is_refused() -> None:
    with pytest.raises(UnexpectedDataError):
        discord.channel(raw_channel(11), GUILD)


# ---------- events ----------


def test_events() -> None:
    created = discord.event("MESSAGE_CREATE", of_guild(msg()), GUILD)
    assert isinstance(created, MessageCreated)
    when = "2025-03-01T13:00:00+00:00"
    edited = discord.event("MESSAGE_UPDATE", of_guild(msg(edited_timestamp=when)), GUILD)
    assert isinstance(edited, MessageEdited)
    one = of_guild({"id": "7", "channel_id": "5"})
    assert discord.event("MESSAGE_DELETE", one, GUILD) == MessagesDeleted(5, (7,))
    many = of_guild({"ids": ["7", "8"], "channel_id": "5"})
    assert discord.event("MESSAGE_DELETE_BULK", many, GUILD) == MessagesDeleted(5, (7, 8))
    assert discord.event("CHANNEL_DELETE", of_guild(raw_channel(0)), GUILD) == ChannelDeleted(5)
    thread = of_guild({"id": "6", "parent_id": "5", "type": 11})  # no name in this one
    assert discord.event("THREAD_DELETE", thread, GUILD) == ChannelDeleted(6)


def test_events_that_change_nothing() -> None:
    preview = of_guild(msg(embeds=[{"type": "link"}]))  # loaded later; no edit time
    assert discord.event("MESSAGE_UPDATE", preview, GUILD) is None
    for flags in (1 << 6, 1 << 6 | 1 << 7):  # only one member sees it
        assert discord.event("MESSAGE_CREATE", of_guild(msg(flags=flags)), GUILD) is None
    assert discord.event("TYPING_START", of_guild({}), GUILD) is None


def test_an_edit_that_does_not_say_when() -> None:
    """Null means that the member changed nothing. A missing field means nobody knows."""
    raw = of_guild(msg())
    del raw["edited_timestamp"]
    found = discord.event("MESSAGE_UPDATE", raw, GUILD)
    assert found == source.NotUnderstood(GENERAL, (MID,), False, "no edited_timestamp")
    assert discord.event("MESSAGE_UPDATE", raw | {"flags": 1 << 6}, GUILD) is None


@pytest.mark.parametrize("name", ["MESSAGE_CREATE", "MESSAGE_DELETE", "CHANNEL_DELETE"])
def test_other_servers(name: str) -> None:
    assert discord.event(name, msg(guild_id="5"), GUILD) is None


@pytest.mark.parametrize("more", [{}, {"guild_id": None}])
def test_an_event_that_does_not_name_its_server(more: JSON) -> None:
    """The field is optional. A deletion must not get lost over that: its IDs exist only once, so
    one from elsewhere removes nothing. Anything else is not understood, and never silence."""
    one = {"id": "7", "channel_id": "5", **more}
    assert discord.event("MESSAGE_DELETE", one, GUILD) == MessagesDeleted(5, (7,))
    many = {"ids": ["7", "8"], "channel_id": "5", **more}
    assert discord.event("MESSAGE_DELETE_BULK", many, GUILD) == MessagesDeleted(5, (7, 8))
    assert discord.event("CHANNEL_DELETE", {"id": "5", **more}, GUILD) == ChannelDeleted(5)
    assert discord.event("THREAD_DELETE", {"id": "6", **more}, GUILD) == ChannelDeleted(6)
    when = "2025-03-01T13:00:00+00:00"
    for name in ("MESSAGE_CREATE", "MESSAGE_UPDATE"):
        found = discord.event(name, msg(edited_timestamp=when, **more), GUILD)
        assert found == source.NotUnderstood(GENERAL, (MID,), False, "no guild_id")
        # What only one member sees never names a server.
        assert discord.event(name, msg(flags=1 << 6, **more), GUILD) is None


# ---------- what isn't as documented ----------


@pytest.mark.parametrize(
    "broken",
    [
        {k: v for k, v in msg(content=OTHER).items() if k != "mentions"},
        msg(content=OTHER, edited_timestamp=OTHER),
        msg(content=OTHER, edited_timestamp="2025-03-01T12:00:00"),  # no zone
        msg(content=OTHER, attachments=[file(size=OTHER)]),
        msg(content=OTHER, author=None),
        msg(content=OTHER, id=OTHER),
        msg(content=OTHER, embeds=[OTHER]),
        msg(content=OTHER, embeds=OTHER),
        msg(content=OTHER, mentions=[OTHER]),
        msg(content=OTHER, mentions=[{"id": OTHER}]),
        msg(content=OTHER, id="9" * 27),
        msg(content=None),
        msg(content=[OTHER]),
        msg(content=OTHER, author={"id": "5", "username": None}),
        msg(content=OTHER, attachments=[file(filename=None)]),
        msg(content=OTHER, attachments=[file(description=[OTHER])]),
    ],
)
def test_errors_quote_nobody(broken: JSON) -> None:
    with pytest.raises(UnexpectedDataError) as caught:
        discord.message(broken)
    assert OTHER not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__
    found = discord.event("MESSAGE_CREATE", of_guild(broken), GUILD)
    assert isinstance(found, source.NotUnderstood)
    assert found.channel_id == GENERAL
    assert OTHER not in repr(found)


@pytest.mark.parametrize(
    ("name", "data", "channel_id", "ids", "deleted"),
    [
        ("MESSAGE_UPDATE", {"id": "7", "channel_id": "5", "edited_timestamp": "x"}, 5, (7,), False),
        ("MESSAGE_CREATE", {"id": OTHER, "channel_id": "5"}, 5, (), False),
        ("MESSAGE_CREATE", {"id": "7"}, None, (7,), False),
        ("MESSAGE_DELETE", {"id": OTHER, "channel_id": "5"}, 5, (), True),
        ("MESSAGE_DELETE", {"id": "7", "channel_id": None}, None, (7,), True),
        ("MESSAGE_DELETE_BULK", {"channel_id": "5"}, 5, (), True),
        ("MESSAGE_DELETE_BULK", {"ids": "78", "channel_id": "5"}, 5, (), True),
        ("MESSAGE_DELETE_BULK", {"ids": ["7", OTHER]}, None, (7,), True),
        ("CHANNEL_DELETE", {"id": OTHER}, None, (), True),
        ("THREAD_DELETE", {}, None, (), True),
    ],
)
def test_an_event_nobody_understands_says_what_it_can(
    name: str, data: JSON, channel_id: int | None, ids: tuple[int, ...], deleted: bool
) -> None:
    """An error would only stop the stream. This tells whose check is owed."""
    found = discord.event(name, of_guild(data), GUILD)
    assert isinstance(found, source.NotUnderstood)
    assert (found.channel_id, found.message_ids, found.deleted) == (channel_id, ids, deleted)
    assert OTHER not in repr(found)


def test_one_odd_id_in_a_bulk_deletion() -> None:
    """The others are deleted at once. That something was missing isn't forgotten."""
    odd = of_guild({"ids": ["7", OTHER, "8"], "channel_id": "5"})
    found = discord.event("MESSAGE_DELETE_BULK", odd, GUILD)
    assert found == source.MessagesDeleted(5, (7, 8), incomplete=True)


# ---------- the intent, the time, and refusals ----------


@pytest.mark.parametrize(
    ("flags", "may"),
    [(0, False), (1 << 18, True), (1 << 19, True), (1 << 15, False), (1 << 23, False)],
)
def test_the_message_content_intent(flags: int, may: bool) -> None:
    assert discord.may_see_content({"id": "1", "flags": flags}) is may


def test_the_intent_when_discord_does_not_say() -> None:
    with pytest.raises(UnexpectedDataError):
        discord.may_see_content({"id": "1"})


def test_discords_time() -> None:
    noon = "Sat, 01 Mar 2025 12:00:00 GMT"
    assert discord.answered_at({"date": noon}) == T0
    assert discord.answered_at({"Date": noon}) == T0
    for headers in ({}, {"Date": "noon"}, {"Date": "Sat, 01 Mar 2025 12:00:00 -0000"}):
        with pytest.raises(SourceUnavailableError):
            discord.answered_at(headers)


def test_no_access_is_not_deleted() -> None:
    """The two answers look alike, and only one of them removes a channel's messages."""
    assert isinstance(discord.channel_refusal(5, 403, 50001), ChannelUnreadableError)
    assert isinstance(discord.channel_refusal(5, 404, 10003), ChannelGoneError)


def test_only_an_unknown_channel_is_a_deleted_one() -> None:
    assert isinstance(discord.channel_refusal(5, 404, 10003), ChannelGoneError)
    for status, code in ((404, 0), (404, 10008), (403, 50001), (403, 50013), (403, 10003)):
        assert isinstance(discord.channel_refusal(5, status, code), ChannelUnreadableError)
    for status in (401, 500, 502, 503):
        assert isinstance(discord.channel_refusal(5, status, 10003), SourceUnavailableError)


def test_only_an_unknown_message_is_a_deleted_one() -> None:
    gone = discord.message_refusal(5, 7, 404, 10008)
    assert isinstance(gone, MessageGoneError)
    assert gone.message_id == 7
    for status, code in ((404, 0), (403, 10008), (403, 50001), (403, 50013), (400, 10008)):
        assert isinstance(discord.message_refusal(5, 7, status, code), ChannelUnreadableError)
    assert isinstance(discord.message_refusal(5, 7, 404, 10003), ChannelGoneError)
    assert isinstance(discord.message_refusal(5, 7, 503, 10008), SourceUnavailableError)
    assert isinstance(discord.message_refusal(5, 7, 429, 10008), RateLimitedError)


def test_one_message_keeps_its_id_when_it_makes_no_sense() -> None:
    assert discord.message_or_malformed({"id": "7"}) == Malformed(7, "no type")
    with pytest.raises(UnexpectedDataError):
        discord.message_or_malformed({"type": 0})


def test_rate_limits() -> None:
    limit = discord.channel_refusal(5, 429, 0, 1.5)
    assert isinstance(limit, RateLimitedError)
    assert limit.retry_after == 1.5
    unsaid = discord.file_refusal(5, 429)
    assert isinstance(unsaid, RateLimitedError)
    assert unsaid.retry_after > 0


@pytest.mark.parametrize("wait", [0.0, -1.0, 1e9, float("inf"), float("nan")])
def test_a_wait_is_neither_none_nor_endless(wait: float) -> None:
    limit = discord.refusal(429, wait)
    assert isinstance(limit, RateLimitedError)
    assert 0.1 <= limit.retry_after <= 3600


@pytest.mark.parametrize("status", [403, 404, 410])
def test_a_refused_file_never_counts_as_deleted(status: int) -> None:
    assert isinstance(discord.file_refusal(5, status), AttachmentLinkExpiredError)
