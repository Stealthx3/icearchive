"""A made-up Discord with an archive beside it, for the tests against ``store_model``.

``World`` writes, edits and deletes, tells the archive in any order, and after every write lets the
judge look at what the archive shows. A step is plain data, so a run that fails can be repeated with
fewer steps: :func:`shorten`.
"""

from __future__ import annotations

import random
import re
import time
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import LiteralString

from psycopg import sql

from icearchive.model import Author, Channel, Message
from icearchive.store.archive import (
    Archive,
    ChannelSaved,
    Edge,
    Listing,
    Stretch,
    snowflake_at,
    snowflake_time,
)
from icearchive.store.checks import Checks
from tests import store_model as judge
from tests.pg import Conn
from tests.store_model import Member, Post, Version
from tests.synthetic import ALEX, GENERAL, GUILD, MEDIA, ROBIN, SAM, image

FILE = b"x" * 1024
CHANNELS = {GENERAL: "general", MEDIA: "media"}
PEOPLE = {"Sam": SAM, "Robin": ROBIN, "Alex": ALEX}  # Alex never leaves
AT_ONCE = 3  # so many messages are read backwards before the store settles what was there

Step = tuple[str, tuple[int, ...]]  # what kind, and its numbers
KINDS = {
    "write": 6,
    "edit": 8,
    "delete": 2,
    "name": 10,  # most threads start in a gap or with somebody who leaves, and get none
    "event": 22,
    "page": 5,
    "row": 14,
    "ask": 6,
    "names": 6,
    "remove": 1,
    "again": 4,
    "swap": 3,
    "list": 2,
    "gap": 1,
    "file": 6,
    "out": 2,
    "in": 3,
    "expire": 1,
    "backup": 1,
    "restore": 1,
}


def plan(chance: random.Random, length: int) -> list[Step]:
    """Random steps. Those that make no sense when their turn comes are passed over."""
    steps: list[Step] = []
    posts = 0
    writers = []
    for kind in chance.choices(list(KINDS), list(KINDS.values()), k=length):
        if kind == "write":
            writers.append(chance.randrange(3))
            steps.append((kind, (posts, writers[-1], *_some(chance, 2, 2))))
            posts += 1
        elif kind in ("edit", "delete", "name", "ask", "remove"):
            if posts:
                # Half of the time one of the first three, so more than one thing happens to them.
                # Not when it is deleted, or little would be left to see in the end.
                early = kind not in ("delete", "remove") and chance.random() < 0.5
                post = chance.randrange(min(posts, 3) if early else posts)
                steps.append((kind, (post, *_some(chance, 5, 3))))
        else:
            steps.append((kind, (chance.randrange(2),)))
    # What chance alone almost never brings about, in this order between the other steps: a thread
    # with the message's words as its name, its member leaves, edits it, comes back, edits it again.
    mine = [n for n in range(min(posts, 3)) if writers[n] < 2]
    if mine:
        post = mine[0]
        member = writers[post]
        start = steps.index(next(s for s in steps if s[0] == "write" and s[1][0] == post)) + 1
        places = sorted(chance.randrange(start, len(steps)) for _ in range(5))
        wish = [("name", (post, 1, 0)), ("out", (member,)), ("edit", (post, 1, 1))]
        wish += [("in", (member,)), ("edit", (post, 1, 1))]
        for moved, (place, step) in enumerate(zip(places, wish, strict=True)):
            steps.insert(place + moved, step)
    if chance.random() < 0.4:
        steps.insert(chance.randrange(length // 2, len(steps)), ("erase", (chance.randrange(2),)))
    if chance.random() < 0.7:  # or most of it would stay hidden in the end, and prove little
        steps += [("in", (0,)), ("in", (1,))]
        steps += [("write", (posts + n, n, chance.randrange(2), 1)) for n in range(3)]
    return steps


ROUNDS = 200  # of something that should come to an end: more means it never does


def _some(chance: random.Random, *below: int) -> list[int]:
    return [chance.randrange(n) for n in below]


def shorten(
    steps: list[Step], failure: Callable[[list[Step]], str | None], seconds: float = 90
) -> list[Step]:
    """Leave steps out as long as the same mistake is still made. "The same": apart from numbers."""

    def kind(text: str | None) -> str | None:
        return text and re.sub(r"\d+", "", text)

    mistake = kind(failure(steps))
    end = time.monotonic() + seconds
    size = len(steps) // 2
    while size:
        at, shorter = 0, False
        while at < len(steps) and time.monotonic() < end:
            fewer = steps[:at] + steps[at + size :]
            if kind(failure(fewer)) == mistake:
                steps, shorter = fewer, True
            else:
                at += size
        if size > 1 or not shorter:
            size //= 2
    return steps


@dataclass
class Page:
    """An answer of Discord's that isn't written yet: messages, and which version of each."""

    channel: int
    read_at: datetime
    rows: deque[tuple[Post, int]]  # the newest first
    ids: list[int]
    edge: Edge = field(default_factory=Edge)
    read: list[tuple[Post, int]] = field(default_factory=list)  # written, but not settled


class World:
    def __init__(self, archive: Archive, conn: Conn, lag: float = 0.02, ahead: float = 0) -> None:
        """``lag``: how many seconds the store allows for. Discord's answers are half as late.
        ``ahead``: how far Discord's clock is before the database's."""
        self.archive, self.conn, self.lag = archive, conn, lag
        self.ahead = timedelta(seconds=ahead)
        archive.answers_lag = timedelta(seconds=lag)
        archive.save_channel(Channel(MEDIA, GUILD, "media"), archived=True)
        self.members = [Member(name) for name in PEOPLE]
        self.posts: dict[int, Post] = {}
        self.ids: dict[int, tuple[int, int]] = {}  # number: message ID and channel
        self.events: deque[tuple[str, Post, int]] = deque()
        self.delivered: list[tuple[str, Post, int]] = []  # Discord can send an event twice
        self.listed = set(CHANNELS)  # the admins' list
        self.seen_listed: dict[int, datetime] = {}  # by the last start that saw it there
        self.download: tuple[int, int] | None = None  # a file on its way: message and file ID
        self.page: Page | None = None
        self.listing: list[tuple[Post, str]] | None = None  # names that were read, not yet written
        self.has_backup = False
        self.needs_check: set[int] = set()  # channels where only a check brings everything back
        self.log: list[str] = []
        self.seen: Counter[str] = Counter()  # which situations came up
        self._columns: list[tuple[str, str, str]] = []
        self._file = 5000
        self._start()

    # ---------- steps ----------

    def do(self, step: Step) -> None:
        """One step of a plan, if it is possible now."""
        kind, (n, *more) = step
        post = self.posts.get(n)
        member = self.members[n % 2]
        channel = list(CHANNELS)[n % 2]
        if kind == "write":
            new = self.write(self.members[more[0]], list(CHANNELS)[more[1]], more[2] == 1, number=n)
            if n % 2:  # half the threads are started by somebody who never leaves
                new.owner, new.owner_left = self.members[2], False
        elif kind == "event" and self.events:
            self.deliver()
        elif kind == "row" and self.page is not None:
            self.write_row()
        elif kind == "out" and not member.out and not member.erased:
            self.opt_out(member)
        elif kind == "in" and member.out and not member.erased:
            self.opt_in(member)
        elif kind == "erase":
            self.erase(member)
        elif kind == "backup":
            self.backup()
        elif kind == "names":
            if self.listing is None:
                self.ask_names()
            else:
                self.write_names()
        elif kind == "remove" and post is not None:
            self.remove_here(post)
        elif kind == "again" and self.delivered:
            self.deliver_again(n)
        elif kind == "swap" and len(self.events) > 1:
            self.events[0], self.events[1] = self.events[1], self.events[0]
            self.note("the next two events come in the wrong order")
        elif kind == "file":
            self.move_file()
        elif kind == "list" and self.page is None:
            self.put_on_list(channel, channel not in self.listed)
        elif kind == "gap" and self.page is None:
            self.ask_for_gaps(channel)
        elif post is not None and post.deleted_at is None:
            if kind == "edit":
                self.edit(post, understood=more[0] > 0, keep_files=more[1] > 0)
            elif kind == "delete":
                self.delete(post, understood=more[0] > 0)
            elif kind == "name" and (post.names or post.taken >= 0):
                self.rename(post, f"plan {len(post.names)}" if more[1] else self._quoted(post))
                if more[0] > 1 and self.listing is None:  # one reader: no list is on its way
                    self.read_name(post)
        if self.page is not None:
            return  # there is one reader
        if kind == "page":
            self.ask_page(channel)
        elif kind == "ask" and post is not None:
            self.ask_one(next(iter(self._to_ask()), post))
        elif kind == "expire" and not self.events:  # nothing older is on its way
            self.archive.expire_early(timedelta(0))
            self.delivered.clear()  # nor comes an event again after so long
            self.note("early markers expire")
        elif kind == "restore" and self.has_backup:
            self.restore()
            for each in CHANNELS:
                self.check(each)
            self.check_names()

    def _quoted(self, post: Post) -> str:
        return post.versions[max(post.taken, 0)].words

    def note(self, text: str) -> None:
        self.log.append(text)

    def tick(self) -> datetime:
        """A moment later than all before it, by the store's clock. An ID holds milliseconds, so
        two things never fall into one."""
        time.sleep(0.002)
        now = self.archive.now()
        time.sleep(0.002)
        return now

    # ---------- on Discord ----------

    def write(
        self,
        member: Member,
        channel: int,
        with_file: bool = False,
        number: int | None = None,
        answers: Post | None = None,
    ) -> Post:
        number = len(self.posts) if number is None else number
        message_id = snowflake_at(self.tick() + self.ahead) + 1
        self._file += with_file
        files = frozenset({self._file} if with_file else ())
        first = Version(snowflake_time(message_id), f"words {number}.0", files)
        post = Post(number, member, [first], someone=member.out)
        post.owner = self.members[1]  # who starts its thread, if there ever is one
        post.owner_left = post.owner.out
        if number % 3 and answers is None:  # two of three answer one of the last in the channel
            before = [p for p in self.posts.values() if self.ids[p.number][1] == channel]
            answers = before[-(number % 3) :][0] if before else None
        post.answers, post.says_whose = answers, number % 4 > 0
        self.posts[number] = post
        self.ids[number] = (message_id, channel)
        self.events.append(("version", post, 0))
        extra = " with a file" if with_file else ""
        extra += f", a reply to message {post.answers.number}" if post.answers else ""
        self.note(f"{member.name} writes message {number} in {CHANNELS[channel]}{extra}")
        return post

    def edit(self, post: Post, understood: bool = True, keep_files: bool = True) -> None:
        new = len(post.versions)
        files = post.versions[-1].files if keep_files else frozenset()
        words = f"words {post.number}.{new}"
        post.versions.append(Version(self.tick() + self.ahead, words, files))
        self.events.append(("version" if understood else "malformed", post, new))
        self.note(
            f"{post.member.name} edits message {post.number}: version {new}"
            + ("" if keep_files else ", without its files")
            + ("" if understood else ", in an event nobody understands")
        )

    def delete(self, post: Post, understood: bool = True) -> None:
        post.deleted_at = self.tick() + self.ahead
        kind = "deletion" if understood else "malformed deletion"
        self.events.append((kind, post, len(post.versions) - 1))
        self.note(
            f"message {post.number} is deleted on Discord"
            + ("" if understood else ", in an event nobody understands")
        )

    def rename(self, post: Post, name: str) -> None:
        """The thread that was started from this message; the first name starts it."""
        post.names.append((self.tick(), name))
        self.note(f"the thread of message {post.number} is named {name!r}")

    # ---------- the archive is told ----------

    def deliver(self) -> None:
        """The next event, in Discord's order."""
        self.delivered.append(self.events.popleft())
        self._deliver(*self.delivered[-1])

    def deliver_again(self, n: int) -> None:
        """An event the archive had already: the last one, or the one before it."""
        self.note("once more:")
        self._deliver(*self.delivered[-1 - n % len(self.delivered)])

    def _deliver(self, kind: str, post: Post, version: int) -> None:
        message_id, channel = self.ids[post.number]
        self.note(f"the archive gets the event: {kind} of message {post.number}")
        if kind == "version":
            self._save(post, version, "live", None)
            if post.someone:
                self.seen["an event of somebody who left"] += 1
        elif kind == "deletion":
            stored = self.archive.delete_message(message_id, channel)
            self.seen["deleted" if stored else "deleted before it was stored"] += 1
            judge.told_deleted(post)
        else:
            deletion = kind == "malformed deletion"
            if deletion and judge.noted_nowhere(post, channel in self.listed):
                self.needs_check.add(
                    channel
                )  # so only the check after the next start finds that out
            Checks(self.archive).unclear(channel, [message_id])
            judge.told_unclear(post, version, deletion, channel in self.listed)
            self.seen["not understood"] += 1
        self.look()

    def catch_up_events(self) -> None:
        while self.events:
            self.deliver()

    def catch_up(self) -> None:
        self.catch_up_events()
        while self.page is not None:
            self.write_row()

    def wait(self) -> None:
        """Until Discord's answers are sure to know of everything so far."""
        time.sleep(self.lag + 0.002)

    def _answer(self, post: Post, read_at: datetime) -> int | None:
        """The version Discord answers with: its state a moment before it was asked. None: it says
        that there is no such message."""
        at = read_at + self.ahead - timedelta(seconds=self.lag / 2)
        if post.deleted_at is not None and post.deleted_at <= at:
            return None
        return max((i for i, v in enumerate(post.versions) if v.at <= at), default=None)

    def ask_page(self, channel: int) -> None:
        """Ask for the whole channel."""
        assert self.page is None, "there is one reader"
        read_at = self.archive.now()
        self.tick()
        answers = [
            (p, self._answer(p, read_at))
            for p in reversed(self.posts.values())
            if self.ids[p.number][1] == channel
        ]
        rows = [(p, version) for p, version in answers if version is not None]
        ids = [self.ids[p.number][0] for p, _ in rows]
        self.page = Page(channel, read_at, deque(rows), ids)
        self.note(f"the archive asks for {CHANNELS[channel]}: {len(rows)} messages on their way")

    def write_row(self) -> None:
        """One message of the page, or its end."""
        page = self.page
        assert page is not None
        if page.rows:
            post, version = page.rows.popleft()
            self.note(f"it writes from that page: message {post.number}, version {version}")
            self._save(post, version, "backfill", page.read_at)
            page.read.append((post, version))
        if len(page.read) == AT_ONCE or not page.rows:
            self._settle_page(page, low=None)
            if not page.rows:
                self._settle_page(page, low=0)
                self.page = None
                self.note("that page is done")
        self.look()

    def _settle_page(self, page: Page, low: int | None) -> None:
        """As the reader moves past a page. ``low`` 0: an empty one, so this is the beginning."""
        if low is None and not page.read:
            return
        ids = [self.ids[p.number][0] for p, _ in page.read]
        done = self.archive.cursor(page.channel).backfill_done
        page.edge = self.archive.advance_cursor(
            page.channel,
            backfill_done=low == 0,
            understood=ids,
            read_at=page.read_at,
            stretch=Stretch(
                [self.message(p, v) for p, v in page.read],
                edge=page.edge,
                low=min(ids) if low is None else low,
                read_at=page.read_at,
                first_time=not done,
            ),
        ).edge
        page.read.clear()
        self.note("the archive settles who wrote there")

    def ask_one(self, post: Post) -> None:
        """One message, read by itself and written at once."""
        assert self.page is None, "there is one reader"
        message_id, channel = self.ids[post.number]
        read_at = self.archive.now()
        self.tick()
        self.note(f"the archive asks for message {post.number} alone")
        version = self._answer(post, read_at)
        if version is not None:
            self._save(post, version, "backfill", read_at)
            self.look()
            self.archive.note_refused(channel, [], [message_id], read_at)
            self.archive.place_someone(channel, [self.message(post, version)])
        elif Checks(self.archive).could_be_deleted([message_id], read_at):
            self.note("Discord doesn't know it, so it is removed")
            self.archive.delete_message(message_id, channel)
            judge.told_deleted(post)
        self.look()

    def _to_ask(self) -> list[Post]:
        ids = [message_id for _, message_id in Checks(self.archive).to_ask()]
        return [p for i in ids for p in self.posts.values() if self.ids[p.number][0] == i]

    def remove_here(self, post: Post) -> None:
        self.archive.delete_on_request(self.ids[post.number][0], "member_request")
        post.removed_here = True
        self.note(f"message {post.number} is deleted here on request, but not on Discord")
        self.look()

    def read_name(self, post: Post) -> None:
        """The list of channels, with this thread in it, written at once."""
        assert self.listing is None, "there is one reader"
        self._save_name(post, post.names[-1][1])

    def ask_names(self) -> None:
        self.listing = [(p, p.names[-1][1]) for p in self.posts.values() if p.names]
        self.note("the archive asks for the names of all threads")

    def write_names(self) -> None:
        assert self.listing is not None
        names, self.listing = self.listing, None
        for post, name in names:
            self._save_name(post, name)

    def _save_name(self, post: Post, name: str) -> None:
        message_id, channel = self.ids[post.number]
        assert post.owner is not None
        owner = PEOPLE[post.owner.name].id
        thread = Channel(message_id, GUILD, name, "thread", channel, private=False, owner_id=owner)
        self.note(f"it writes the name of the thread of message {post.number}: {name!r}")
        self.archive.save_channel(thread, archived=True)
        judge.told_name(post)
        self.look()

    def message(self, post: Post, version: int) -> Message:
        """As Discord sends it."""
        message_id, channel = self.ids[post.number]
        v = post.versions[version]
        author: Author = PEOPLE[post.member.name]
        return Message(
            id=message_id,
            channel_id=channel,
            author=author,
            created_at=post.versions[0].at,
            content=v.words,
            attachments=tuple(image(f) for f in sorted(v.files)),
            edited_at=v.at if version else None,
            kind="reply" if post.answers else "default",
            reply_to_id=self.ids[post.answers.number][0] if post.answers else None,
            reply_to_author_id=PEOPLE[post.answers.member.name].id
            if post.answers and post.says_whose
            else None,
        )

    def _save(self, post: Post, version: int, source: str, read_at: datetime | None) -> None:
        channel = self.ids[post.number][1]
        message = self.message(post, version)
        # Its files are fetched later, as the file worker does.
        self.archive.save_message(message, source, content_known=True, read_at=read_at)
        judge.told_version(post, version, channel in self.listed, event=read_at is None)

    def move_file(self) -> None:
        """The file worker asks for a file, or writes the one it asked for. In between, anything can
        happen to its message."""
        if self.download is None:
            missing = [f for c in CHANNELS for f in self.archive.files_missing(c)]
            self.download = missing[0] if missing else None
            return
        message_id, file = self.download
        self.download = None
        stored = self.archive.attach_file(message_id, file, FILE)
        self.note(f"file {file} arrives" + ("" if stored else ", and isn't wanted any more"))
        self.seen["a file came too late"] += not stored
        self.look()

    def fetch_files(self) -> None:
        if self.download is not None:
            self.move_file()
        self.move_file()
        for _ in range(ROUNDS):
            if self.download is None:
                return
            self.move_file()
            self.move_file()
        raise AssertionError(f"file {self.download} is asked for, for ever")

    def put_on_list(self, channel: int, listed: bool) -> None:
        """The admins change what is archived, and the program starts with that. Put back, a channel
        is read from now on; the archive asks no earlier than its answers know of everything from
        before. What is on its way still arrives: that is harder than a real start."""
        if listed:
            self.wait()
            back = channel not in self.listed
            self.listed.add(channel)
            since = self.seen_listed[channel]
            self._start()
            for post in self.posts.values():
                if back and self.ids[post.number][1] == channel and post.versions[0].at > since:
                    judge.told_passed_over(post)
                    self.seen["posted in a gap"] += 1
        else:
            self.archive.unlist(channel)
            self.listed.discard(channel)
            self._start()
        self.note(f"{CHANNELS[channel]} is {'on' if listed else 'off'} the list now")
        self.look()

    def ask_for_gaps(self, channel: int) -> None:
        """The operator wants what was posted there while it was off the list."""
        self.archive.read_passed_over(channel)
        for post in self.posts.values():
            if self.ids[post.number][1] == channel:
                judge.told_asked_for(post)
        self.note(f"the operator asks for the gaps of {CHANNELS[channel]}")
        self.look()

    def _start(self) -> None:
        """A start of the program notes which channels it sees on the list, as the backfill does.
        For one that is back, that makes a gap since the last start that saw it there."""
        for channel in CHANNELS:
            if channel in self.listed:
                at = self.tick() + self.ahead
                saved = self.archive.save_channel(
                    Channel(channel, GUILD, CHANNELS[channel]), True, Listing(at, itself=True)
                )
                assert saved is ChannelSaved.STORED, saved
                # A gap ends a second later, because Discord's time is only exact to one. Here it
                # is exact, and a whole story takes hardly longer than that.
                self.conn.execute(
                    "UPDATE rights.capture_gaps SET ended_at = %s WHERE ended_at = %s",
                    (at, at + timedelta(seconds=1)),
                )
                self.seen_listed[channel] = at

    # ---------- wishes ----------

    def opt_out(self, member: Member) -> None:
        self.tick()
        self.archive.opt_out(PEOPLE[member.name].id)
        self.tick()
        self._left(member)
        self.note(f"{member.name} opts out")
        self.look()

    def _left(self, member: Member) -> None:
        member.out = True
        for post in self.posts.values():
            if post.member is member:
                judge.told_left(post)
            if post.owner is member:
                post.owner_left = True

    def opt_in(self, member: Member) -> None:
        self.tick()
        self.archive.opt_in(PEOPLE[member.name].id, self.tick() + self.ahead)
        self.tick()
        member.out = False
        self.note(f"{member.name} opts in")
        self.look()

    def erase(self, member: Member) -> None:
        self.archive.erase(PEOPLE[member.name].id)
        member.erased = True
        self._left(member)
        self.note(f"{member.name} is erased")
        self.look()

    # ---------- backups ----------

    def _tables(self) -> list[str]:
        rows = self.conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            " AND tablename <> 'icearchive_migrations' ORDER BY tablename"
        ).fetchall()
        return [str(r[0]) for r in rows]

    def _run(self, text: LiteralString, *tables: str) -> None:
        self.conn.execute(sql.SQL(text).format(*(sql.Identifier(t) for t in tables)))

    def backup(self) -> None:
        """The archive without ``rights`` and ``keystore``: those have backups of their own, and
        the newest of them counts."""
        self._run("DROP SCHEMA IF EXISTS saved CASCADE")
        self._run("CREATE SCHEMA saved")
        for table in self._tables():
            self._run("CREATE TABLE saved.{0} AS TABLE public.{0}", table)
        self.has_backup = True
        self.note("a backup is made")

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
        self.delivered.clear()
        self.page = self.listing = self.download = None
        self.needs_check = set(CHANNELS)  # events were lost
        Checks(self.archive).restored()
        for post in self.posts.values():
            judge.told_restored(post)
        self.seen["restored"] += 1
        self.note("the backup is restored; events on their way are lost")
        self.look()
        for channel in CHANNELS:  # the backup's list can be another one, so the admins' counts
            self.put_on_list(channel, True)

    def check(self, channel: int, at_once: bool = False) -> None:
        """Compare a channel with Discord, as the reader does: not before Discord's answers are sure
        to know of what was missed. ``at_once``: a check that follows no gap."""
        if not at_once:
            self.wait()
        checks = Checks(self.archive)
        checks.begin(channel)
        known = {
            *checks.stored_versions(channel, None),
            *checks.refused_below(channel, None),
        }
        self.note(f"{CHANNELS[channel]} is checked:")
        self.ask_page(channel)
        assert self.page is not None
        there = set(self.page.ids)
        while self.page is not None:
            self.write_row()
        for post in self.posts.values():
            if self.ids[post.number][0] in known - there:
                self.ask_one(post)
        checks.finish(channel, name_seen=True)
        for post in self.posts.values():
            if self.ids[post.number][1] == channel:
                post.unchecked = False
        self.look()

    def check_names(self) -> None:
        checks = Checks(self.archive)
        for post in self.posts.values():
            if post.names and self.ids[post.number][1] in self.needs_check:
                self.read_name(post)
                checks.begin(self.ids[post.number][0])
                checks.finish(self.ids[post.number][0], name_seen=True)
                self.look()

    # ---------- the judge looks ----------

    def look(self) -> None:
        """After every write: nothing is shown that mustn't be."""
        self._look_for_traces()
        self._look_at_places()
        self._look_at_replies()
        for post in self.posts.values():
            shown = self._shown(post)
            files: frozenset[int] = frozenset()
            if shown is not None:
                version = [v.words for v in post.versions].index(shown)
                why = judge.forbids(post, version)
                assert why is None, self._say(post, f"shows version {version}, but {why}")
                files = post.versions[version].files
            for file in frozenset().union(*(v.files for v in post.versions)) - files:
                assert self.archive.read_attachment(file) is None, self._say(
                    post, "still shows a file"
                )
            if post.names:
                if judge.name_must_be_gone(post):
                    self.seen["a name must be gone"] += 1
                    assert not self._has_name(post), self._say(post, "has a thread with a name")
                name = self.archive.channel_name(self.ids[post.number][0])
                self.seen["a thread with" + ("out" if name is None else "") + " its name"] += 1
                self.seen["a name beside words nobody understood"] += post.not_understood
                assert name is None or not judge.forbids_name(post), self._say(
                    post, f"has a thread whose name may not be shown: {name!r}"
                )

    def _look_for_traces(self) -> None:
        """No table holds the ID of a message whose member left, nor that of a member who is out.
        Except: a thread has the ID of the message it was started from; and a note of a deletion, or
        of an event nobody understood, doesn't say whose message it was, and soon goes."""
        ids = [self.ids[p.number][0] for p in self.posts.values() if judge.no_trace_allowed(p)]
        ids += [PEOPLE[m.name].id for m in self.members if m.out]
        if not ids:
            return
        if not self._columns:
            rows = self.conn.execute(
                "SELECT table_schema, table_name, column_name FROM information_schema.columns"
                " WHERE table_schema IN ('public', 'rights', 'keystore') AND data_type = 'bigint'"
                " AND NOT (column_name = 'channel_id' AND table_name IN ('channels',"
                " 'capture_checks', 'capture_cursors', 'messages', 'redactions', 'someone_wrote'))"
                " AND table_name NOT IN ('early_deletions', 'refused_messages')"
                " AND column_name <> 'reply_to_id'"  # see _look_at_replies
            ).fetchall()
            self._columns = [(str(a), str(b), str(c)) for a, b, c in rows]
        parts = [
            sql.SQL("SELECT {} FROM {} WHERE {} = ANY(%(ids)s)").format(
                sql.Literal(f"{schema}.{table}.{column}"),
                sql.Identifier(schema, table),
                sql.Identifier(column),
            )
            for schema, table, column in self._columns
        ]
        found = self.conn.execute(sql.SQL(" UNION ALL ").join(parts), {"ids": ids}).fetchall()
        assert not found, f"an ID of somebody who left is still in {found[0][0]}"

    def _replies(self) -> dict[int, int]:
        rows = self.conn.execute(
            "SELECT message_id, reply_to_id FROM messages WHERE reply_to_id IS NOT NULL"
        ).fetchall()
        return {int(r[0]): int(r[1]) for r in rows}

    def _look_at_replies(self) -> None:
        kept = set(self._replies().values())
        for post in self.posts.values():
            if self.ids[post.number][0] in kept:
                assert not judge.no_reply_may_name(post), self._say(post, "is named by a reply")

    def _entries(self, channel: int) -> list[int]:
        rows = self.conn.execute(
            "SELECT message_id FROM messages WHERE channel_id = %(c)s"
            " UNION SELECT message_id FROM redactions WHERE channel_id = %(c)s",
            {"c": channel},
        ).fetchall()
        return [int(r[0]) for r in rows]

    def _look_at_places(self) -> None:
        """A placeholder never hangs on nothing, and doesn't vanish."""
        for channel in CHANNELS:
            places, entries = self.archive.places(channel), self._entries(channel)
            assert set(places) <= {0, *entries}, "a placeholder hangs on nothing"
            for post in self.posts.values():
                if self.ids[post.number][1] == channel and judge.must_have_a_place(post):
                    assert places, self._say(post, "has lost its placeholder")

    def _look_at_places_at_the_end(self, channel: int) -> None:
        posts = [(self.ids[p.number][0], p) for p in self.posts.values()]
        posts = [(i, p) for i, p in posts if self.ids[p.number][1] == channel]
        entries, places = self._entries(channel), set(self.archive.places(channel))
        must, may = judge.places_at_the_end(posts, entries)
        names = {i: f"message {p.number}" for i, p in posts} | {0: "the beginning"}
        for wrong, what in ((must - places, "lacks"), (places - may, "has a wrong")):
            assert not wrong, (
                f"{CHANNELS[channel]} {what} placeholder after {names[min(wrong)]} in the end"
            )
        self.seen["a placeholder in the end"] += len(must)

    def _has_name(self, post: Post) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM channels WHERE channel_id = %s AND sealed_name IS NOT NULL",
            (self.ids[post.number][0],),
        ).fetchone()
        return row is not None

    def _shown(self, post: Post) -> str | None:
        found = self.archive.read_message(self.ids[post.number][0])
        if found is None:
            return None
        if found.get("withheld"):
            self.seen["hidden"] += 1
            return None
        return str(found["content"])

    def settle(self) -> None:
        """Everything on its way arrives, and what was noted is asked for. Whatever was let in must
        be there now. Only then both channels are read: that would repair a lost event, and hide it.
        A check comes only if events were lost."""
        self.note("in the end, everything on its way arrives:")
        self.catch_up()
        if self.listing is not None:
            self.write_names()
        self._ask_noted()
        self.fetch_files()
        for post in self.posts.values():
            channel = self.ids[post.number][1]
            if channel not in self.needs_check and judge.newest_was_let_in(post):
                self._look_at_the_end(post)
        for channel in CHANNELS:
            if channel not in self.listed:
                self.put_on_list(channel, True)
            if channel in self.needs_check:
                self.check(channel)
            self.wait()
            self.ask_page(channel)
            while self.page is not None:
                self.write_row()
        self._ask_noted()
        self.archive.expire_early(timedelta(0))  # nothing older is on its way any more
        self.fetch_files()
        left = self._noted()
        assert not left, self._say(left[0], "is noted for ever")
        for post in self.posts.values():
            self._look_at_the_end(post)
        for channel in CHANNELS:
            self._look_at_places_at_the_end(channel)
        replies = self._replies()
        for post in self.posts.values():
            if judge.reply_must_be_linked(post) and post.answers is not None:
                linked = replies.get(self.ids[post.number][0])
                assert linked == self.ids[post.answers.number][0], self._say(post, "lost its link")
                self.seen["a reply linked in the end"] += 1
        self.check_names()
        self._name_threads_anew()

    def _ask_noted(self) -> None:
        self.wait()
        for _ in range(ROUNDS):
            if not (waiting := self._to_ask()):
                return
            for post in waiting:
                self.ask_one(post)
            self.wait()
        raise AssertionError(self._say(waiting[0], "is asked for, for ever"))

    def _name_threads_anew(self) -> None:
        """A name that is missing for ever is a mistake, too."""
        known = {p.member.name for p in self.posts.values() if judge.must_be_shown(p)}
        for post in self.posts.values():
            if not post.names or post.owner is None or post.owner.name not in known:
                continue  # the archive keeps no name of somebody it doesn't know
            if judge.name_must_be_shown(post):
                self.read_name(post)
                name = self.archive.channel_name(self.ids[post.number][0])
                assert name == post.names[-1][1], self._say(post, "has a thread without its name")
                self.seen["a name shown in the end"] += 1

    def _noted(self) -> list[Post]:
        noted = [self.archive.refused_messages(), self.archive.outdated_messages()]
        ids = {i for found in noted for some in found.values() for i in some}
        return [p for p in self.posts.values() if self.ids[p.number][0] in ids]

    def _look_at_the_end(self, post: Post) -> None:
        if judge.must_be_gone(post):
            stored = self.archive.read_message(self.ids[post.number][0])
            assert stored is None, self._say(post, "is still stored")
        if not judge.must_be_shown(post):
            return
        assert self._shown(post) == post.versions[-1].words, self._say(
            post, "doesn't show its newest version in the end"
        )
        for file in post.versions[-1].files:
            assert self.archive.read_attachment(file) == FILE, self._say(post, "lacks its file")
        self.seen["shown in the end"] += 1

    def _say(self, post: Post, what: str) -> str:
        return f"message {post.number} {what}"

    def story(self) -> str:
        return "\n  ".join(["", *self.log])
