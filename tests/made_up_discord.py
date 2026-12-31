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
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import LiteralString

from psycopg import sql

from icearchive.model import Author, Channel, Message
from icearchive.store.archive import Archive, snowflake_at, snowflake_time
from icearchive.store.checks import Checks
from tests import store_model as judge
from tests.pg import Conn
from tests.store_model import Member, Post, Version
from tests.synthetic import GENERAL, GUILD, MEDIA, ROBIN, SAM, image

FILE = b"x" * 1024
CHANNELS = {GENERAL: "general", MEDIA: "media"}
PEOPLE = {"Sam": SAM, "Robin": ROBIN}

Step = tuple[str, tuple[int, ...]]  # what kind, and its numbers
KINDS = {
    "write": 6,
    "edit": 8,
    "delete": 2,
    "name": 6,
    "event": 22,
    "page": 5,
    "row": 14,
    "ask": 6,
    "names": 6,
    "remove": 1,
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
            writers.append(chance.randrange(2))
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
    # with the message's words as its name, an edit while its member is out, and one after that.
    post = chance.randrange(min(posts, 3))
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
        steps += [("in", (0,)), ("in", (1,)), ("edit", (post, 1, 1))]
    return steps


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
    rows: deque[tuple[Post, int]]
    ids: list[int]


class World:
    def __init__(self, archive: Archive, conn: Conn, lag: float = 0.02) -> None:
        """``lag``: how many seconds the store allows for. Discord's answers are half as late."""
        self.archive, self.conn, self.lag = archive, conn, lag
        archive.answers_lag = timedelta(seconds=lag)
        archive.save_channel(Channel(MEDIA, GUILD, "media"), archived=True)
        self.members = [Member(name) for name in PEOPLE]
        self.posts: dict[int, Post] = {}
        self.ids: dict[int, tuple[int, int]] = {}  # number: message ID and channel
        self.events: deque[tuple[str, Post, int]] = deque()
        self.page: Page | None = None
        # A list of channels that isn't written yet: the count of hidings before, and the names.
        self.listing: tuple[dict[int, int], list[tuple[Post, str]]] | None = None
        self.has_backup = False
        self.needs_check = False  # events were lost, so only a check brings everything back
        self.log: list[str] = []
        self.seen: Counter[str] = Counter()  # which situations came up
        self._file = 5000

    # ---------- steps ----------

    def do(self, step: Step) -> None:
        """One step of a plan, if it is possible now."""
        kind, (n, *more) = step
        post = self.posts.get(n)
        member = self.members[n % 2]
        channel = list(CHANNELS)[n % 2]
        if kind == "write":
            self.write(self.members[more[0]], list(CHANNELS)[more[1]], more[2] == 1, number=n)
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
        elif post is not None and post.deleted_at is None:
            if kind == "edit":
                self.edit(post, understood=more[0] > 0, keep_files=more[1] > 0)
            elif kind == "delete":
                self.delete(post)
            elif kind == "name" and (post.names or (post.taken >= 0 and not post.hidings)):
                self.rename(post, f"plan {len(post.names)}" if more[1] else self._quoted(post))
                if len(post.names) == 1:  # first saved after a mark is gone: an accepted limit
                    self.read_name(post)
        if self.page is not None:
            return  # there is one reader
        if kind == "page":
            self.ask_page(channel)
        elif kind == "ask" and post is not None:
            self.ask_one(next(iter(self._to_ask()), post))
        elif kind == "expire" and not self.events:  # nothing older is on its way
            self.archive.expire_early(timedelta(0))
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
        self, member: Member, channel: int, with_file: bool = False, number: int | None = None
    ) -> Post:
        number = len(self.posts) if number is None else number
        message_id = snowflake_at(self.tick()) + 1
        self._file += with_file
        files = frozenset({self._file} if with_file else ())
        first = Version(snowflake_time(message_id), f"words {number}.0", files, member.out)
        post = Post(number, member, [first])
        self.posts[number] = post
        self.ids[number] = (message_id, channel)
        self.events.append(("version", post, 0))
        extra = " with a file" if with_file else ""
        self.note(f"{member.name} writes message {number} in {CHANNELS[channel]}{extra}")
        return post

    def edit(self, post: Post, understood: bool = True, keep_files: bool = True) -> None:
        new = len(post.versions)
        files = post.versions[-1].files if keep_files else frozenset()
        words = f"words {post.number}.{new}"
        post.versions.append(Version(self.tick(), words, files, post.member.out))
        self.events.append(("version" if understood else "malformed", post, new))
        self.note(
            f"{post.member.name} edits message {post.number}: version {new}"
            + ("" if keep_files else ", without its files")
            + ("" if understood else ", in an event nobody understands")
        )

    def delete(self, post: Post, understood: bool = True) -> None:
        post.deleted_at = self.tick()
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
        kind, post, version = self.events.popleft()
        message_id, channel = self.ids[post.number]
        self.note(f"the archive gets the event: {kind} of message {post.number}")
        if kind == "version":
            self._save(post, version, "live", None)
        elif kind == "deletion":
            stored = self.archive.delete_message(message_id, channel)
            self.seen["deleted" if stored else "deleted before it was stored"] += 1
            post.told_deleted = True
        else:
            Checks(self.archive).unclear(channel, [message_id])
            post.told_deleted = post.told_deleted or kind == "malformed deletion"
            post.told = max(post.told, version)
            self.seen["not understood"] += 1
        self.look()

    def catch_up(self) -> None:
        while self.events:
            self.deliver()
        while self.page is not None:
            self.write_row()

    def wait(self) -> None:
        """Until Discord's answers are sure to know of everything so far."""
        time.sleep(self.lag + 0.002)

    def _answer(self, post: Post, read_at: datetime) -> int | None:
        """The version Discord answers with: its state a moment before it was asked. None: it says
        that there is no such message."""
        at = read_at - timedelta(seconds=self.lag / 2)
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
        else:
            self.page = None
            self.archive.note_refused(page.channel, [], page.ids, page.read_at)
            self.note("that page is done")
        self.look()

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
        elif Checks(self.archive).could_be_deleted([message_id], read_at):
            self.note("Discord doesn't know it, so it is removed")
            self.archive.delete_message(message_id, channel)
            post.told_deleted = True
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
        self._save_name(post, post.names[-1][1], self.archive.name_hidings())

    def ask_names(self) -> None:
        hidings = self.archive.name_hidings()
        names = [(p, p.names[-1][1]) for p in self.posts.values() if p.names]
        self.listing = hidings, names
        self.note("the archive asks for the names of all threads")

    def write_names(self) -> None:
        assert self.listing is not None
        hidings, names = self.listing
        self.listing = None
        for post, name in names:
            self._save_name(post, name, hidings)

    def _save_name(self, post: Post, name: str, hidings: dict[int, int]) -> None:
        message_id, channel = self.ids[post.number]
        owner = PEOPLE["Robin"].id
        thread = Channel(message_id, GUILD, name, "thread", channel, private=False, owner_id=owner)
        self.note(f"it writes the name of the thread of message {post.number}: {name!r}")
        self.archive.save_channel(thread, archived=True, hidings=hidings.get(message_id, 0))
        self.look()

    def _save(self, post: Post, version: int, source: str, read_at: datetime | None) -> None:
        message_id, channel = self.ids[post.number]
        v = post.versions[version]
        author: Author = PEOPLE[post.member.name]
        message = Message(
            id=message_id,
            channel_id=channel,
            author=author,
            created_at=post.versions[0].at,
            content=v.words,
            attachments=tuple(image(f) for f in sorted(v.files)),
            edited_at=v.at if version else None,
        )
        files = dict.fromkeys(v.files, FILE)
        self.archive.save_message(message, source, files, content_known=True, read_at=read_at)
        before = post.refused_at
        judge.told_version(post, version, self.archive.now())
        self.seen["an edit against a wish"] += post.refused_at != before

    # ---------- wishes ----------

    def opt_out(self, member: Member) -> None:
        self.tick()
        self.archive.opt_out(PEOPLE[member.name].id)
        self.tick()
        member.out = True
        self.note(f"{member.name} opts out")
        self.look()

    def opt_in(self, member: Member) -> None:
        self.tick()
        self.archive.opt_in(PEOPLE[member.name].id)
        member.last_in = self.tick()
        member.out = False
        self.note(f"{member.name} opts in")
        self.look()

    def erase(self, member: Member) -> None:
        self.archive.erase(PEOPLE[member.name].id)
        member.erased = True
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
        self.page = self.listing = None
        self.needs_check = True
        Checks(self.archive).restored()
        for post in self.posts.values():
            judge.told_restored(post)
        self.seen["restored"] += 1
        self.note("the backup is restored; events on their way are lost")
        self.look()
        for member in self.members:
            if member.erased:
                self.erase(member)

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
            if post.names:
                self.read_name(post)
                checks.begin(self.ids[post.number][0])
                checks.finish(self.ids[post.number][0], name_seen=True)
                self.look()

    # ---------- the judge looks ----------

    def look(self) -> None:
        """After every write: nothing is shown that mustn't be."""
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
                name = self.archive.channel_name(self.ids[post.number][0])
                self.seen["a thread with" + ("out" if name is None else "") + " its name"] += 1
                self.seen["a name that a wish hides"] += judge.forbids_name(post, post.names[-1][1])
                assert name is None or not judge.forbids_name(post, name), self._say(
                    post, f"has a thread whose name still says old words: {name!r}"
                )

    def _shown(self, post: Post) -> str | None:
        found = self.archive.read_message(self.ids[post.number][0])
        if found is None:
            return None
        if found.get("withheld"):
            self.seen["hidden"] += 1
            return None
        return str(found["content"])

    def settle(self) -> None:
        """Everything on its way arrives, and what was noted is asked for. Without a check, unless
        events were lost: it would repair a mistake, and hide it."""
        self.note("in the end, everything on its way arrives:")
        self.catch_up()
        for channel in CHANNELS:
            if self.needs_check:
                self.check(channel)
            self.wait()
            self.ask_page(channel)
            while self.page is not None:
                self.write_row()
        self.wait()
        while waiting := self._to_ask():
            for post in waiting:
                self.ask_one(post)
            self.wait()
        self.archive.expire_early(timedelta(0))  # nothing older is on its way any more
        left = self._noted()
        assert not left, self._say(left[0], "is noted for ever")
        for post in self.posts.values():
            self._look_at_the_end(post)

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
        self.seen["shown again after a wish"] += post.refused_at is not None

    def _say(self, post: Post, what: str) -> str:
        return f"message {post.number} {what}"

    def story(self) -> str:
        return "\n  ".join(["", *self.log])
