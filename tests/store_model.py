"""A made-up Discord, and a small model of what the archive may show of it.

``World`` holds what is true on Discord, and for every message what the archive **was told**. After
every write :meth:`World.look` compares the store with it: nothing may be shown that was replaced,
deleted, or written against its member's wish. :meth:`World.settle` also says what **must** be
shown in the end, so hiding everything isn't a way to pass.

The model knows nothing of the store's tables, and takes nothing from it but what it shows. The
design is in ``docs/design/live-capture.md``, section 10. The first users are the tests of the store
alone; the writer and the reader get their own steps later.
"""

from __future__ import annotations

import random
import time
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from typing import Any, LiteralString

from psycopg import sql

from icearchive.model import Author, Channel, Message
from icearchive.store.archive import Archive, snowflake_at, snowflake_time
from icearchive.store.checks import Checks
from tests.pg import Conn
from tests.synthetic import GUILD, image

FILE = b"x" * 1024


@dataclass
class Member:
    author: Author
    out: bool = False
    erased: bool = False
    last_in: datetime | None = None  # when they last came back


@dataclass
class Version:
    at: datetime
    words: str
    files: frozenset[int]
    while_out: bool  # its member was out when they wrote it


@dataclass
class Post:
    id: int
    channel: int
    member: Member
    versions: list[Version]
    deleted: bool = False
    # What the archive was told, by an event or by reading, whether it could store it or not.
    told: int = -1
    told_deleted: bool = False
    taken: int = -1  # the newest version that no wish kept out when it was written
    marked: datetime | None = None  # told of an edit that its member's wish keeps out
    names: list[tuple[datetime, str]] = field(default_factory=list)  # of a thread started from it
    # When a wish began to hide the stored words, and how many versions were old then.
    hidings: list[tuple[datetime, int]] = field(default_factory=list)
    hiding: bool = False

    @property
    def now(self) -> int:
        return len(self.versions) - 1


@dataclass
class Page:
    """An answer of Discord's that isn't written yet. ``items``: messages, and which version."""

    channel: int
    read_at: datetime
    items: deque[tuple[Post, int]]
    ids: list[int]


class World:
    def __init__(self, archive: Archive, conn: Conn, channels: list[int], members: list[Author]):
        self.archive, self.conn, self.channels = archive, conn, channels
        self.members = [Member(a) for a in members]
        self.posts: list[Post] = []
        self.events: deque[tuple[str, Post, int]] = deque()
        self.page: Page | None = None
        self.unchecked: set[int] = set()  # restored, and not compared with Discord since
        self.has_backup = False
        self.needs_check = False  # events were lost, so only a check brings everything back
        self.log: list[str] = []
        self.seen: Counter[str] = Counter()  # which situations came up
        self._file = 5000

    # ---------- time ----------

    def tick(self) -> datetime:
        """A moment later than all before it, by the store's clock. An ID holds milliseconds, so
        two things never fall into one."""
        time.sleep(0.002)
        now = self.archive.now()
        time.sleep(0.002)
        return now

    def note(self, text: str) -> None:
        self.log.append(text)

    # ---------- on Discord ----------

    def write(self, member: Member, channel: int, with_file: bool = False) -> Post:
        message_id = snowflake_at(self.tick()) + 1
        files: frozenset[int] = frozenset()
        if with_file:
            self._file += 1
            files = frozenset({self._file})
        number = len(self.posts)
        first = Version(snowflake_time(message_id), f"post {number} version 0", files, member.out)
        post = Post(message_id, channel, member, [first])
        self.posts.append(post)
        self.events.append(("version", post, 0))
        self.note(f"{number} written by {self._who(member)}")
        return post

    def edit(self, post: Post, understood: bool = True, keep_files: bool = True) -> None:
        words = f"post {self._number(post)} version {len(post.versions)}"
        files = post.versions[-1].files if keep_files else frozenset()
        post.versions.append(Version(self.tick(), words, files, post.member.out))
        self.events.append(("version" if understood else "malformed", post, post.now))
        self.note(f"{self._number(post)} edited{'' if understood else ', not understood'}")

    def delete(self, post: Post, understood: bool = True) -> None:
        post.deleted = True
        self.events.append(("deleted" if understood else "malformed deletion", post, post.now))
        self.note(f"{self._number(post)} deleted")

    def rename(self, post: Post, name: str) -> None:
        """The thread that was started from this message; the first name starts it."""
        post.names.append((self.tick(), name))
        self.note(f"thread of {self._number(post)} is named {name!r}")

    # ---------- the archive is told ----------

    def deliver(self) -> None:
        """The next event, in Discord's order."""
        kind, post, version = self.events.popleft()
        self.note(f"event: {kind} {self._number(post)}/{version}")
        if kind == "version":
            self._save(post, version, "live", None)
            return
        if kind == "deleted":
            stored = self.archive.delete_message(post.id, post.channel)
            self.seen["deleted" if stored else "deleted before it was stored"] += 1
            post.told_deleted = True
        else:
            deletion = kind == "malformed deletion"
            Checks(self.archive).unclear(post.channel, [post.id], deletion)
            post.told_deleted = post.told_deleted or deletion
            post.told = max(post.told, version)
            self.seen["not understood"] += 1
        self.look()

    def ask_page(self, channel: int, stale: Callable[[Post], int] | None = None) -> None:
        """Ask for the whole channel. ``stale``: the version of each that Discord
        still answers with."""
        assert self.page is None, "there is one reader"
        read_at = self.archive.now()
        self.tick()
        items = [
            (p, stale(p) if stale else p.now)
            for p in reversed(self.posts)
            if p.channel == channel and not p.deleted
        ]
        self.page = Page(channel, read_at, deque(items), [p.id for p, _ in items])
        self.note(f"page asked for in {self.channels.index(channel)}")

    def write_page(self) -> None:
        """One message of the page, or its end."""
        page = self.page
        assert page is not None
        if page.items:
            post, version = page.items.popleft()
            self.note(f"page: {self._number(post)}/{version}")
            self._save(post, version, "backfill", page.read_at)
            return
        self.note("page: done")
        self.archive.note_refused(page.channel, [], page.ids, page.read_at)
        self.page = None
        self.look()

    def ask_one(self, post: Post) -> None:
        """One message, read by itself and written at once."""
        assert self.page is None, "there is one reader"
        read_at = self.archive.now()
        self.tick()
        self.note(f"asked for {self._number(post)}")
        if post.deleted:
            self.archive.delete_message(post.id, post.channel)
            post.told_deleted = True
            self.look()
            return
        self._save(post, post.now, "backfill", read_at)
        self.archive.note_refused(post.channel, [], [post.id], read_at)
        self.look()

    def read_name(self, post: Post, name: str | None = None) -> None:
        """The list of channels, with this thread in it. ``name``: what it said, if that is not
        what it would say now."""
        thread = Channel(
            post.id,
            GUILD,
            name or post.names[-1][1],
            "thread",
            post.channel,
            private=False,
            owner_id=self.members[-1].author.id,
        )
        self.note(f"list: thread of {self._number(post)} is {thread.name!r}")
        self.archive.save_channel(thread, archived=True)
        self.look()

    def _save(self, post: Post, version: int, source: str, read_at: datetime | None) -> None:
        v = post.versions[version]
        message = Message(
            id=post.id,
            channel_id=post.channel,
            author=post.member.author,
            created_at=post.versions[0].at,
            content=v.words,
            attachments=tuple(image(f) for f in sorted(v.files)),
            edited_at=v.at if version else None,
        )
        files = dict.fromkeys(v.files, FILE)
        self.archive.save_message(message, source, files, content_known=True, read_at=read_at)
        newer = version > post.told
        post.told = max(post.told, version)
        if not (post.member.out or v.while_out):
            post.taken = max(post.taken, version)
            post.hiding = post.hiding and version < post.told
        elif not post.member.erased and version > max(post.taken, 0):
            if not newer and post.marked is not None:
                self.look()
                return
            post.marked = self.archive.now()
            # Of a message that isn't stored nothing is remembered yet (step 1 of the design).
            if post.taken >= 0 and not post.hiding:
                post.hidings.append((post.marked, version))
                post.hiding = True
            self.seen["an edit against a wish"] += 1
        self.look()

    # ---------- wishes ----------

    def opt_out(self, member: Member) -> None:
        self.tick()
        self.archive.opt_out(member.author.id)
        self.tick()
        member.out = True
        self.note(f"{self._who(member)} opts out")
        self.look()

    def opt_in(self, member: Member) -> None:
        self.tick()
        self.archive.opt_in(member.author.id)
        member.last_in = self.tick()
        member.out = False
        self.note(f"{self._who(member)} opts in")
        self.look()

    def erase(self, member: Member) -> None:
        self.archive.erase(member.author.id)
        member.erased = True
        self.note(f"{self._who(member)} is erased")
        self.look()

    # ---------- backups ----------

    def _tables(self) -> list[str]:
        rows = self.conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            " AND tablename <> 'icearchive_migrations' ORDER BY tablename"
        ).fetchall()
        return [str(r[0]) for r in rows]

    def backup(self) -> None:
        """The archive without ``rights`` and ``keystore``: those have backups of their own, and
        the newest of them counts."""
        self._run("DROP SCHEMA IF EXISTS saved CASCADE")
        self._run("CREATE SCHEMA saved")
        for table in self._tables():
            self._run("CREATE TABLE saved.{0} AS TABLE public.{0}", table)
        self.has_backup = True
        self.note("backup")

    def restore(self) -> None:
        """With what the restore command has to do. The program starts anew, so whatever it had
        waiting is lost."""
        with self.conn.transaction():
            self._run("SET LOCAL session_replication_role = replica")  # no triggers, as pg_restore
            for table in self._tables():
                self._run("DELETE FROM public.{0}", table)
                self._run(
                    "INSERT INTO public.{0} OVERRIDING SYSTEM VALUE SELECT * FROM saved.{0}", table
                )
        self.archive.forget_cached_keys()
        self.events.clear()
        self.page = None
        self.needs_check = True
        self.note("restore")
        Checks(self.archive).restored()
        self.unchecked = {p.channel for p in self.posts}
        for post in self.posts:
            post.taken = -1  # what the backup holds of it is older, or nothing
        self.seen["restored"] += 1
        self.look()
        for member in self.members:
            if member.erased:
                self.erase(member)

    def _run(self, text: LiteralString, *tables: str) -> None:
        self.conn.execute(sql.SQL(text).format(*(sql.Identifier(t) for t in tables)))

    def check(self, channel: int) -> None:
        """Compare a channel with Discord, as the reader does."""
        assert self.page is None, "there is one reader"
        checks = Checks(self.archive)
        checks.begin(channel)
        stored = checks.stored_versions(channel, None)
        known = {*stored, *checks.refused_below(channel, None)}
        self.note("check")
        self.ask_page(channel)
        assert self.page is not None
        there = set(self.page.ids)
        while self.page is not None:
            self.write_page()
        for post in self.posts:
            if post.id in known - there:
                self.archive.delete_message(post.id, post.channel)
                post.told_deleted = True
                self.look()
        checks.finish(channel, name_seen=True)
        self.unchecked.discard(channel)
        self.look()

    # ---------- what may be shown, and what must ----------

    def look(self) -> None:
        """After every write: nothing is shown that mustn't be."""
        for post in self.posts:
            shown = self._shown(post)
            if shown is None:
                self._no_files(post, frozenset())
                continue
            version = next((i for i, v in enumerate(post.versions) if v.words == shown), None)
            assert version is not None, self._why(post, f"shows {shown!r}, which nobody wrote")
            wrong = self._forbidden(post, version)
            assert wrong is None, self._why(post, f"shows version {version}, but {wrong}")
            self._no_files(post, post.versions[version].files)
        for post in self.posts:
            if post.names:
                self._look_at_name(post)

    def _shown(self, post: Post) -> str | None:
        found = self.archive.read_message(post.id)
        if found is None or found.get("withheld"):
            if found is not None:
                self.seen["hidden"] += 1
            return None
        return str(found["content"])

    def _forbidden(self, post: Post, version: int) -> str | None:
        if post.told_deleted:
            return "it was deleted"
        if post.member.erased:
            return "its member was erased"
        if version < post.told:
            return f"the archive was told of version {post.told}"
        if post.versions[version].while_out or post.versions[0].while_out:
            return "its member was out when they wrote it"
        if post.channel in self.unchecked:
            return "its channel wasn't checked since the restore"
        return None

    def _no_files(self, post: Post, allowed: frozenset[int]) -> None:
        for file in frozenset().union(*(v.files for v in post.versions)) - allowed:
            assert self.archive.read_attachment(file) is None, self._why(post, "still shows a file")

    def _look_at_name(self, post: Post) -> None:
        """A name that quotes words which its message's member replaced while they were out. If
        somebody gives the thread that name after the mark, that is their doing."""
        shown = self.archive.channel_name(post.id)
        if shown is None:
            self.seen["a thread without its name"] += 1
            return
        self.seen["a thread with its name"] += 1
        given = max((at for at, name in post.names if name == shown), default=None)
        for since, version in post.hidings:
            old = {v.words for v in post.versions[:version]}
            assert shown not in old or (given is not None and given > since), self._why(
                post, "its thread's name still says the old words"
            )

    def settle(self) -> None:
        """Everything on its way arrives, and what was noted is asked for. Without a check, unless
        events were lost: it would repair a mistake, and hide it."""
        while self.events:
            self.deliver()
        while self.page is not None:
            self.write_page()
        for channel in self.channels:
            if self.needs_check:
                self.check(channel)
            self.ask_page(channel)
            while self.page is not None:
                self.write_page()
        by_id = {p.id: p for p in self.posts}
        noted = [self.archive.refused_messages(), self.archive.outdated_messages()]
        for message_id in sorted({i for found in noted for ids in found.values() for i in ids}):
            self.ask_one(by_id[message_id])
        left = [self.archive.refused_messages(), self.archive.outdated_messages()]
        assert left == [{}, {}], f"noted for ever: {left}{self._history()}"
        for post in self.posts:
            self._must(post)

    def _must(self, post: Post) -> None:
        if post.deleted or post.member.erased:
            assert self.archive.read_message(post.id) is None, self._why(post, "is still stored")
            return
        last = post.versions[-1]
        if post.member.out or post.versions[0].while_out or last.while_out:
            return
        # Kept out once by a wish: only an edit from after they came back brings it back.
        back = post.member.last_in
        if post.marked is not None and (back is None or last.at <= back):
            return
        shown = self._shown(post)
        assert shown == last.words, self._why(post, f"must show {last.words!r}, not {shown!r}")
        self.seen["shown in the end"] += 1
        for file in last.files:
            assert self.archive.read_attachment(file) == FILE, self._why(post, "lacks its file")

    # ---------- chance ----------

    def step(self, chance: random.Random) -> None:
        """One random step, of those that are possible now."""
        alive = [p for p in self.posts if not p.deleted]
        present = [m for m in self.members if not m.erased]
        steps: list[tuple[int, Callable[[], Any]]] = [
            (6, lambda: self.write(self._any(chance), self._where(chance), chance.random() < 0.4)),
        ]
        if alive:
            steps += [
                (7, lambda: self._edit_any(chance, alive)),
                (2, lambda: self.delete(chance.choice(alive))),
            ]
            named = [p for p in alive if p.names or (p.taken >= 0 and not p.hidings)]
            if named:
                steps.append((4, lambda: self._name_any(chance, named)))
        if self.events:
            steps.append((14, self.deliver))
        if self.page is not None:
            steps.append((12, self.write_page))
        else:
            steps += [
                (4, lambda: self.ask_page(self._where(chance))),
                # Between two pages, so no older page is on its way.
                (1, lambda: self.archive.expire_early(timedelta(0))),
            ]
            if self.posts:
                steps.append((2, lambda: self.ask_one(chance.choice(self.posts))))
        for member in present:
            if not member.out:
                steps.append((1, partial(self.opt_out, member)))
            elif self._may_opt_in(member):
                steps.append((2, partial(self.opt_in, member)))
        if len(present) == len(self.members) and chance.random() < 0.1:
            steps.append((3, lambda: self.erase(chance.choice(present))))
        steps.append((1, self.backup))
        if self.has_backup and chance.random() < 0.5:
            steps.append((4, self._restore_and_check))
        weights, calls = zip(*steps, strict=True)
        chance.choices(calls, weights)[0]()

    # Until the store remembers an edit it refused for a wish (step 1 of the design), older words
    # that are on their way must be written first: ``test_an_edit_while_out_and_a_page_on_its_way``
    # and ``test_an_edit_while_out_that_is_read_before_the_first_event``.
    opt_in_at_any_time = False

    def _may_opt_in(self, member: Member) -> bool:
        waiting = any(post.member is member for _, post, _ in self.events)
        return self.opt_in_at_any_time or (self.page is None and not waiting)

    def _restore_and_check(self) -> None:
        self.restore()
        for channel in self.channels:
            self.check(channel)
        checks = Checks(self.archive)
        for post in self.posts:
            if post.names and not post.deleted:
                self.read_name(post)
                checks.begin(post.id)
                checks.finish(post.id, name_seen=True)
                self.look()

    def _name_any(self, chance: random.Random, posts: list[Post]) -> None:
        """Rename and read at once: a rename that isn't noticed is a case of its own, in
        ``test_a_rename_the_archive_had_not_noticed``."""
        post = chance.choice(posts)
        words = post.versions[max(post.taken, 0)].words
        self.rename(post, chance.choice([words, words, f"plan {len(post.names)}"]))
        self.read_name(post)

    def _edit_any(self, chance: random.Random, alive: list[Post]) -> None:
        self.edit(chance.choice(alive), chance.random() > 0.2, chance.random() > 0.3)

    def _any(self, chance: random.Random) -> Member:
        return chance.choice(self.members)

    def _where(self, chance: random.Random) -> int:
        return chance.choice(self.channels)

    # ---------- for a failure ----------

    def _number(self, post: Post) -> int:
        return self.posts.index(post)

    def _who(self, member: Member) -> str:
        return str(member.author.username)

    def _why(self, post: Post, what: str) -> str:
        return f"message {self._number(post)} {what}{self._history()}"

    def _history(self) -> str:
        return "\n  " + "\n  ".join(self.log)
