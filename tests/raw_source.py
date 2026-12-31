"""The fixture server, with its pages and its list of channels as Discord's JSON, read by
``discord_data``. What is ``spoiled`` lacks a field that Discord documents as always there."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from icearchive.capture import discord_data as discord
from icearchive.capture.source import MAX_PAGE, ChannelGoneError, ChannelList, Malformed
from icearchive.model import Channel, Guild, Message
from tests.fixture_source import FixtureSource
from tests.synthetic import GUILD


class RawSource(FixtureSource):
    def __init__(self, guild: Guild, channels: Sequence[Channel]) -> None:
        super().__init__(guild, channels)
        self.spoiled: set[int] = set()  # messages and channels
        self.nameless: set[int] = set()  # channels that are listed without their ID
        self.new_field: str | None = None  # in every message
        self.says_gone: set[int] = set()
        self.hide_from_list: set[int] = set()
        self.shown_again_after = 1 << 30  # so many lists later
        self.lists = 0

    async def channels(self) -> ChannelList:
        answer = await super().channels()
        hidden = self.hide_from_list if self.lists < self.shown_again_after else set()
        self.lists += 1
        seen = tuple(c for c in answer.channels if c.id not in hidden)
        if (self.spoiled | self.nameless).isdisjoint(c.id for c in seen):
            return replace(answer, channels=seen)
        raw = [self._raw_channel(c) for c in seen]
        return discord.channel_list(raw, GUILD, answer.at)

    async def history_before(
        self, channel_id: int, before: int | None, limit: int = MAX_PAGE
    ) -> Sequence[Any]:
        if channel_id in self.says_gone:
            raise ChannelGoneError(channel_id)
        page = await super().history_before(channel_id, before, limit)
        return discord.messages([self._raw(m) for m in page])

    async def history_after(
        self, channel_id: int, after: int, limit: int = MAX_PAGE
    ) -> Sequence[Any]:
        page = await super().history_after(channel_id, after, limit)
        return discord.messages([self._raw(m) for m in page])

    async def message(self, channel_id: int, message_id: int) -> Message | Malformed:
        found = await super().message(channel_id, message_id)
        assert isinstance(found, Message)
        return discord.message_or_malformed(self._raw(found))

    def _raw_channel(self, c: Channel) -> dict[str, Any]:
        raw: dict[str, Any] = {"id": str(c.id), "type": 0, "name": c.name, "parent_id": None}
        if c.is_thread:
            raw |= {"type": 12 if c.private else 11, "parent_id": str(c.parent_id)}
            raw["owner_id"] = str(c.owner_id)
        if c.id in self.spoiled:
            del raw["name"]
        if c.id in self.nameless:
            del raw["id"]
        return raw

    def _raw(self, m: Message) -> dict[str, Any]:
        raw: dict[str, Any] = {
            "id": str(m.id),
            "channel_id": str(m.channel_id),
            "author": {"id": str(m.author.id), "username": m.author.username},
            "content": m.content,
            "type": 0,
            "edited_timestamp": None if m.edited_at is None else m.edited_at.isoformat(),
            "mentions": [],
            "attachments": [],
            "embeds": [],
        }
        if m.id in self.spoiled:
            del raw["mentions"]
        if self.new_field is not None:
            raw[self.new_field] = "made-up words"
        return raw
