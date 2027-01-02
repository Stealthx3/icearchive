"""What the operator does when a member asks: stop archiving them, start again, erase them.

IDs are asked for at a prompt and never taken from the command line: there they would stay in the
shell's history, and after an erasure that would be the last place that has them. Nor does the
terminal show them while they are typed: in a container that is output, and Docker logs it. Nothing
printed holds a member's ID, not even a part of it, nor a name or words.
"""

from __future__ import annotations

import getpass
import re
import sys
import warnings
from collections.abc import Callable

from icearchive.store.archive import Archive, CommitUnknownError, MemberState, StoreError

_ID = re.compile(r"[0-9]{15,20}")
_RIGHTS_BACKUP = "Back up the rights schema now, so that a restore knows it."


class StoppedError(Exception):
    """The command ends here, with nothing changed. The text says why."""


def _ask(question: str) -> str:
    try:
        return input(question).strip()
    except (EOFError, KeyboardInterrupt):
        raise StoppedError("no answer") from None


def _ask_id(question: str) -> str:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            return getpass.getpass(question).strip()
    except (EOFError, KeyboardInterrupt):
        raise StoppedError("no answer") from None
    except getpass.GetPassWarning:
        raise StoppedError("this terminal would show the ID") from None


def _member_id(archive: Archive) -> int:
    text = _ask_id("Member's ID (not shown while you type or paste): ")
    if not _ID.fullmatch(text) or int(text) >= 2**63:
        raise StoppedError("that isn't a member's ID (a number of 15 to 20 digits)")
    if archive.is_other_id(int(text)):
        raise StoppedError("that is the ID of a message, a channel or the server, not a member's")
    return int(text)


def _again(member: int, question: str) -> None:
    """Nobody sees a typing error, so every ID is asked for twice."""
    if _ask_id(question) != str(member):
        raise StoppedError("the two IDs differ")


def _number(n: int, what: str) -> str:
    return f"{n} {what}" if n == 1 else f"{n} {what}s"


def _show(state: MemberState) -> None:
    """What is stored. If that is nothing, the ID may be a typing error, so ask."""
    if state.messages and state.first and state.last:
        print(
            f"Stored: {_number(state.messages, 'message')} from {state.first:%Y-%m-%d} to"
            f" {state.last:%Y-%m-%d}, {_number(state.files, 'file')}."
        )
        return
    print("From this ID nothing is stored. Is it the right one?")
    if _ask("Go on? (yes/no) ").lower() != "yes":
        raise StoppedError("not confirmed")


_WHAT_LEAVING_MEANS = """\
Everything the archive has from this member is deleted: messages, files, names and profile.
This can't be undone, not even if they come back later.
Where they wrote something, now or later, the archive only shows: "Someone wrote something here."
What can't be removed: their words where others typed or quoted them, their name where somebody
typed it out, and books or copies that already exist. People who were there may still know or guess
who wrote something.
Single message numbers can remain, without words or a name: of threads, of messages that were
deleted one by one, of messages the archive can't read, and in others' replies to a message that it
never received.
What they wrote just before leaving can be in the program's memory for a short time, at most an
hour. It is never stored."""


def stop(archive: Archive, backup_days: int) -> None:
    _leave(archive, backup_days, for_good=False)


def erase(archive: Archive, backup_days: int) -> None:
    _leave(archive, backup_days, for_good=True)


def _leave(archive: Archive, backup_days: int, for_good: bool) -> None:
    if not archive.sees_its_files():  # or theirs would be forgotten, and stay on the volume
        raise StoppedError(
            "none of the archive's files are here, so the member's couldn't be deleted."
            " With Docker, use the bot's container; no other one has the file volume"
        )
    member = _member_id(archive)
    state = archive.member(member)
    if not state.messages and (state.erased or (state.out and not for_good)):
        archive.sweep()
        print("OK already erased." if state.erased else "OK already out.")
        _files_left(archive)
        return
    _show(state)
    print(_WHAT_LEAVING_MEANS)
    if for_good:
        print("And they can't come back.")
    else:
        print("They can come back: `icearchive member start`.")
    _again(member, "To go on, enter the member's ID once more: ")
    if for_good:
        archive.erase(member)
    else:
        archive.opt_out(member)
    print("OK erased." if for_good else "OK this member is out, and everything of theirs is gone.")
    _files_left(archive)
    print(f"Archive backups from before now still hold their data, for up to {backup_days} days.")
    print(_RIGHTS_BACKUP)
    archive.forget_mentions()
    print("OK where others mentioned them, the archive says someone.")


def start(archive: Archive, backup_days: int) -> None:
    member = _member_id(archive)
    _again(member, "Once more: ")
    state = archive.member(member)
    if state.erased:
        raise StoppedError("this member was erased, and that can't be undone")
    if not state.out:
        print("OK this member isn't out, so there was nothing to do.")
        return
    archive.opt_in(member)
    print("OK this member is archived again from now on.")
    print("What they wrote before stays removed, and is never read again.")
    print(_RIGHTS_BACKUP)


def _files_left(archive: Archive) -> None:
    waiting = archive.files_to_sweep()
    if waiting:
        print(
            f"{_number(waiting, 'file')} couldn't be deleted yet."
            " Run this command again later, with the same ID."
        )


COMMANDS: dict[str, Callable[[Archive, int], None]] = {"stop": stop, "start": start, "erase": erase}


def run(action: str, archive: Archive, backup_days: int) -> int:
    """Returns the command's exit status."""
    try:
        COMMANDS[action](archive, backup_days)
    except StoppedError as why:
        print(f"FAIL {why}; nothing was changed", file=sys.stderr)
        return 1
    except CommitUnknownError:
        print(
            "FAIL the connection broke at the end, so it may have worked or not."
            " Run the command again: that does no harm",
            file=sys.stderr,
        )
        return 1
    except StoreError as exc:
        hint = "the archive is busy; try again in a minute" if exc.retryable else str(exc)
        print(f"FAIL {hint}", file=sys.stderr)
        return 1
    return 0
