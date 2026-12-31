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
from datetime import datetime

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


def _time(when: datetime) -> str:
    return f"{when:%Y-%m-%d %H:%M} UTC"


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


def stop(archive: Archive, backup_days: int) -> None:
    member = _member_id(archive)
    _again(member, "Once more: ")
    state = archive.member(member)
    if state.erased:
        raise StoppedError("this member was erased, so nothing of theirs is archived")
    if state.out_since:
        print(f"OK already out, since {_time(state.out_since)}.")
        return
    _show(state)
    archive.opt_out(member)
    print("OK nothing new of this member is archived from now on. What is stored stays.")
    print("If they edit a stored message on Discord, its old words aren't shown any more.")
    print(_RIGHTS_BACKUP)


def start(archive: Archive, backup_days: int) -> None:
    member = _member_id(archive)
    _again(member, "Once more: ")
    state = archive.member(member)
    if state.erased:
        raise StoppedError("this member was erased, and that can't be undone")
    if not state.out_since:
        print("OK this member isn't out, so there was nothing to do.")
        return
    archive.opt_in(member)
    print("OK this member is archived again from now on.")
    print(f"What they wrote since {_time(state.out_since)} is never read.")
    print(_RIGHTS_BACKUP)


def erase(archive: Archive, backup_days: int) -> None:
    if not archive.sees_its_files():  # or theirs would be forgotten, and stay on the volume
        raise StoppedError(
            "none of the archive's files are here, so the member's couldn't be deleted."
            " With Docker, use the bot's container; no other one has the file volume"
        )
    member = _member_id(archive)
    state = archive.member(member)
    if state.erased and not state.messages:
        archive.sweep()
        print("OK already erased.")
        _files_left(archive)
        return
    _show(state)
    print("Erasing removes all of it and stops archiving this member. It can't be undone.")
    print("Books that are already published keep what they have until their next edition.")
    _again(member, "To erase, enter the member's ID once more: ")
    archive.erase(member)
    print("OK erased.")
    _files_left(archive)
    print(f"Archive backups from before now still hold their data, for up to {backup_days} days.")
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
