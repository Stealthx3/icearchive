"""Which rules of the store does the model test notice when they are broken?

Run by hand, with a scratch database (see docs/DEVELOPMENT.md)::

    ICEARCHIVE_TEST_DSN=... uv run python -m tests.breaks [part of a name]

Each break is made in a copy of the source, never here. It ends with an error unless a **scenario**
notices every one: seeds find orders nobody thought of, but which rules they cover is chance.
``test_breaks`` makes sure that each break still fits the source.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).parents[1]
A = "src/icearchive/store/archive.py"
C = "src/icearchive/store/checks.py"
M = "src/icearchive/store/migrations/0012_live_capture.sql"
W = "src/icearchive/capture/writer.py"
Q = "src/icearchive/capture/waiting.py"
STORE = ("tests/test_store_model_pg.py",)
WRITER = ("tests/test_writer.py", "tests/test_writer_pg.py")

# name: (file, what stands there once, what stands there instead)
BREAKS = {
    "deleted is stored again": (
        A,
        "if self._removed(msg.id):\n            self._settle",
        "if False:\n            self._settle",
    ),
    "a position nobody can place": (
        A,
        "and (m.author.is_bot or m.author.webhook or self._is_entry(channel_id, m.id))",
        "",
    ),
    "posted in a gap, and taken": (
        A,
        "not row[4] or self._in_gap(channel_id, None if row[3] else row[2], created_at)",
        "not row[4]",
    ),
    "a reply keeps a leaver's ID": (
        M,
        "    UPDATE messages SET reply_to_id = NULL WHERE reply_to_id = ANY(p_ids);\n",
        "",
    ),
    "no reply is linked": (A, "            return answered.id\n", "            return None\n"),
    "not taken, so not there": (A, "and not (last and unsure_above)", ""),
    "nothing above was read": (A, "unsure: bool = True", "unsure: bool = False"),
    "above is newer than the answer": (A, "else not known[0][1]", "else False"),
    "a key whose member is missing": (
        M,
        "wrapped_key = NULL, author_id = NULL,",
        "wrapped_key = NULL,",
    ),
    "no early deletion": (A, "            if not was_stored:\n", "            if False:\n"),
    "older over newer": (A, "or (row[1] is not None and msg.edited_at <= row[1])", ""),
    "refusal lifted by any page": (
        A,
        "= ANY(%s) AND refused_at < %s",
        "= ANY(%s) AND %s::timestamptz IS NOT NULL",
    ),
    "refusal never lifted": (
        A,
        "if message_ids and read_at is not None:",
        "if False and read_at is not None:",
    ),
    "refusal only if stored": (
        A,
        "if self._takes(channel_id, mid, snowflake_time(mid)) or stored:",
        "if stored:",
    ),
    "written while out is taken": (
        A,
        "if not admitted or self._written_before_return(msg.author.id, msg.created_at):",
        "if not admitted:",
    ),
    "files of hidden messages": (A, "row[0] is None or row[3]:", "row[0] is None:"),
    "removed files stay": (
        A,
        "key, payload, {a.id for a in msg.attachments})",
        "key, payload, None)",
    ),
    "restore hides nothing": (
        C,
        'CASE WHEN deleted_at IS NULL THEN now() END, now()"',
        'CASE WHEN deleted_at IS NULL THEN now() END, NULL::timestamptz"',
    ),
    "words taken in against a wish": (
        A,
        '            " AND returned_at IS NULL),"\n            " (SELECT count(*) FROM keystore',
        '            " AND returned_at IS NULL AND false),"\n'
        '            " (SELECT count(*) FROM keystore',
    ),
    "a name beside words nobody understands": (A, ' AND NOT is_hidden(c.channel_id)"', '"'),
    "a restored name before its check": (
        A,
        '" AND NOT is_unchecked(c.channel_id) WHERE c.channel_id = %s"',
        '" WHERE c.channel_id = %s"',
    ),
    "answers never lag": (
        A,
        "return None if read_at is None else read_at - self.answers_lag",
        "return read_at",
    ),
    "new messages off the list": (
        A,
        "            not row[4] or self._in_gap(",
        "            self._in_gap(",
    ),
    "deleted on request, and restored": (
        C,
        "JOIN messages USING (message_id) ORDER BY message_id",
        "JOIN messages USING (message_id) WHERE false",
    ),
    "leaving hides nothing": (
        A,
        "            paths = self._remove_member(author_id)\n",
        "            paths: list[str] = []\n",
    ),
    "a placeholder is missing": (
        M,
        "        WHERE g.said OR EXISTS (",
        "        WHERE false OR EXISTS (",
    ),
    "the entry above is gone, a little further up": (
        A,
        "said_is_gone = self._none",
        "said_is_gone = edge.said == at and self._none",
    ),
    "a placeholder for what isn't taken": (
        A,
        "placed = {m.id for m in theirs if self._takes(channel_id, m.id, m.created_at)}",
        "placed = {m.id for m in theirs}",
    ),
    "what it hung on is gone": (
        M,
        "    DELETE FROM someone_wrote w USING",
        "    DELETE FROM someone_wrote w USING (SELECT WHERE false) AS never,",
    ),
    "no placeholder from an event": (
        A,
        "                if read_at is None:\n"
        "                    self._place(msg.channel_id, [msg])\n",
        "",
    ),
    "no placeholder from a page": (A, "            if inside & theirs or (", "            if ("),
    "a late message moves nothing": (
        A,
        "                not_there.append(entry)\n",
        "                pass\n",
    ),
    "an old answer takes a placeholder away": (A, "bool(r[1]) or int(r[0]) in read", "True"),
    "one deleted on request is a reason": (
        A,
        "        if someone_above or theirs:\n",
        "        if someone_above or self._left_before_writing(stretch.messages):\n",
    ),
    "carried over to no page": (A, "or (last and someone_above):", "or False:"),
    "the place to go on is gone": (
        A,
        "edge.someone or said_is_gone",
        "edge.someone",
    ),
    "it stays at the beginning": (
        A,
        "elif stretch.first_time and someone_above and known and not unsure_below:",
        "elif False:",
    ),
    "an old cursor keeps their ID": (
        M,
        "UPDATE capture_cursors SET oldest_message_id = entry_after(channel_id,"
        " oldest_message_id)\n"
        "        WHERE",
        "UPDATE capture_cursors SET oldest_message_id = entry_after(channel_id,"
        " oldest_message_id)\n"
        "        WHERE false AND",
    ),
    "back after an erasure": (
        A,
        " AND NOT for_good AND returned_at IS NULL",
        " AND returned_at IS NULL",
    ),
    "the return by another clock": (
        A,
        "SET returned_at = coalesce(%s, now())",
        "SET returned_at = coalesce(%s - interval '1 year', now())",
    ),
    "a restore brings them back": (C, "        a.remove_who_left()\n", ""),
    "their place goes with the first page": (A, "if entry != keep]", "]"),
    "a thread's name stays": (
        M,
        "    UPDATE channels c SET sealed_name = NULL, name_key_id = NULL\n"
        "        WHERE c.channel_id = OLD.message_id",
        "    UPDATE channels c SET sealed_name = NULL, name_key_id = NULL\n"
        "        WHERE false AND c.channel_id = OLD.message_id",
    ),
    "a name without the first message": (A, "if not parent[2] or expired", "if expired"),
    "the name of whoever left": (
        A,
        "                or self._written_before_return(author.id, started)\n",
        "",
    ),
}

# The same for the writer. Its tests notice these.
WRITER_BREAKS = {
    "who left is still there when it writes": (W, "archive.remove_who_left()", "pass"),
    "a gap is forgotten if clearing up fails": (
        W,
        "                    if not self._waiting_noted:\n",
        "                    if False:\n",
    ),
    "what is owed waits for the clearing up": (
        W,
        "                self._note_what_is_owed(archive)\n                # Before",
        "                # Before",
    ),
    "a gap owes nothing": (
        W,
        "        elif isinstance(event, Gap):\n            self._owe_all(archive)\n",
        "        elif isinstance(event, Gap):\n            pass\n",
    ),
    "a gap before the deletions": (
        Q,
        "            if self._deleted:\n",
        "            if self._lost:\n                return Lost()\n"
        "            if self._deleted:\n",
    ),
    "a dropped edit keeps no number": (
        Q,
        "self._note(self._changed, m.id, m.channel_id, m.author.id)",
        "pass",
    ),
    "hidden before deleted": (
        Q,
        "            if self._deleted:\n",
        "            if self._changed:\n"
        "                return Changed(self._changed.first(AT_ONCE))\n"
        "            if self._deleted:\n",
    ),
    "a dropped deletion is a change": (
        Q,
        "self._note(self._deleted, mid, event.channel_id)",
        "self._note(self._changed, mid, event.channel_id, 0)",
    ),
    "the number of somebody who left": (C, "if mid not in left]", "]"),
    "their number once they are back": (
        C,
        "            if author in out or a._written_before_return(author, snowflake_time(mid))\n",
        "            if author in out\n",
    ),
    "no check for a missing placeholder": (
        C,
        "missing = bool(left) and cause is Cause.NOT_WRITTEN",
        "missing = False",
    ),
    "a bad event is the database": (W, "    return Fault.EVENT\n", "    return Fault.DATABASE\n"),
    "a bad event leaves no number": (
        W,
        "            self._give_up(archive, task.event)\n",
        "            pass\n",
    ),
    "no catching up where nothing is stored": (
        W,
        "        Checks(archive).owe()\n        self.for_reader.catch_up = True\n",
        "        Checks(archive).owe()\n",
    ),
    "nobody understood it, and its number is lost": (
        W,
        "        elif isinstance(event, NotUnderstood) and event.message_ids:\n"
        "            self.waiting.only_numbers(event)\n",
        "        elif isinstance(event, NotUnderstood) and event.message_ids:\n"
        "            self._owe_all(archive)\n",
    ),
    "markers end too early": (W, "return not self.waiting.too_old()", "return True"),
    "a text waits for ever": (
        Q,
        "self._clock() - oldest.arrived <= self._max[2]:",
        "self._clock() - oldest.arrived <= 1e9:",
    ),
    "a failed deletion is given up": (W, "                self._try_later(row)\n", ""),
    "no end to a standstill": (
        W,
        "        task = self.waiting.next()\n",
        "        if self._standing is not None:\n"
        "            return MAX_WAIT\n"
        "        task = self.waiting.next()\n",
    ),
    "errors in a row mean nothing": (W, "self._in_a_row + 1 >= IN_A_ROW", "False"),
    "one standstill after the other": (W, "            self._may_stand = False\n", ""),
    "a deletion allows another standstill": (
        W,
        "            self._standing, self._in_a_row = None, 0\n        if stored:",
        "            self._standing, self._in_a_row, self._may_stand = None, 0, True\n"
        "        if stored:",
    ),
    "a deletion says that all is well": (W, "        if stored:  #", "        if True:  #"),
    "a hanging write keeps its text": (W, "overdue |= self.waiting.expire()", "overdue = False"),
    "a hanging write holds up a stop": (W, "stopping > STOPPING", "False"),
    "their ID stays in memory": (W, "            self._profiled.discard(author_id)\n", ""),
    "their key stays in memory": (
        W,
        "                self._archive.forget_cached_keys(author_id)\n",
        "                pass\n",
    ),
    "their changed messages stay in memory": (
        W,
        "            self.waiting.forget_member(author_id)\n",
        "",
    ),
    "who left elsewhere stays in memory": (W, "if now >= self._forget_at:", "if False:"),
    "connections are left open": (
        W,
        "            except BaseException:\n                self._hang_up(conn)\n",
        "            except BaseException:\n",
    ),
    "an error is quoted": (
        W,
        "return str(exc) if isinstance(exc, StoreError) else type(exc).__name__",
        "return str(exc)",
    ),
    "silence owes nothing at first": (W, "now - self._heard > SILENCE and not", "False and not"),
    "the end of a silence owes nothing": (
        W,
        "        if now - self._heard > SILENCE:\n",
        "        if False:\n",
    ),
    "only a silence that nobody noticed": (
        W,
        "        if now - self._heard > SILENCE:\n",
        "        if now - self._heard > SILENCE and not self._silence_counted:\n",
    ),
    "a check that is owed meanwhile is lost": (
        W,
        "                self._owe_all(archive)\n            except BaseException:\n",
        "                self._owe_all(archive)\n                self._owe = False\n"
        "            except BaseException:\n",
    ),
    "no heartbeat": (W, "        self._heard = now\n", ""),
    "a long time without the database": (W, "and now - self._gone_since > SILENCE", "and False"),
    "a stop writes texts": (W, "        self.waiting.drop_texts()\n", ""),
}
BREAKS |= WRITER_BREAKS


def broken(name: str) -> str:
    """The file with that break in it."""
    file, old, new = BREAKS[name]
    good = (ROOT / file).read_text(encoding="utf-8")
    if good.count(old) != 1:
        raise ValueError(f"{name!r} no longer fits {file}: found {good.count(old)} times")
    return good.replace(old, new)


def noticed(name: str) -> tuple[int, list[str]]:
    """How many seeds fail with that break, and which scenarios."""
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder)
        for part in ("src", "tests"):
            shutil.copytree(ROOT / part, copy / part)
        shutil.copy(ROOT / "pyproject.toml", copy)
        (copy / BREAKS[name][0]).write_text(broken(name), encoding="utf-8")
        env = {**os.environ, "PYTHONPATH": str(copy / "src"), "ICEARCHIVE_SHORTEN_SECONDS": "0"}
        run = [sys.executable, "-m", "pytest", "-q", "--tb=line", "-p", "no:cacheprovider"]
        out = subprocess.run(  # noqa: S603  (our own tests)
            [*run, *(WRITER if name in WRITER_BREAKS else STORE)],
            cwd=copy,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        ).stdout
    if " passed" not in out:
        raise RuntimeError(f"the tests didn't run:\n{out[-2000:]}")
    failed = re.findall(r"^(?:FAILED|ERROR) \S+?::(\S+)", out, re.M)
    scenarios = [f for f in failed if not f.startswith(("test_random_steps", "test_the_seeds"))]
    return sum(f.startswith("test_random_steps") for f in failed), scenarios


def main() -> None:
    if not os.environ.get("ICEARCHIVE_TEST_DSN"):
        sys.exit("set ICEARCHIVE_TEST_DSN to a scratch database")
    missed = []
    for name in (n for n in BREAKS if " ".join(sys.argv[1:]) in n):
        seeds, scenarios = noticed(name)
        print(f"{name}: {seeds} seeds; {', '.join(scenarios) or 'NO SCENARIO'}", flush=True)
        if not scenarios:
            missed.append(name)
    if missed:
        sys.exit(f"no scenario notices: {', '.join(missed)}")


if __name__ == "__main__":
    main()
