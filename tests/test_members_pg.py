"""The operator's commands for a member's request: stop, start, erase."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import psycopg
import pytest

from icearchive import cli
from icearchive.store.archive import Archive, Keyring
from tests.pg import KEYRING, TEST_DSN, Conn, blob_files, count
from tests.synthetic import ALEX, GENERAL, SAM, image, message

pytestmark = pytest.mark.pg

Command = Callable[..., tuple[int, str]]
NOBODY = 910000000000099999  # an ID nothing is stored from
MESSAGE = 910000000000000300


@pytest.fixture
def stored(archive: Archive) -> Archive:
    archive.save_message(
        message(1, SAM, attachments=(image(5001),)), "backfill", {5001: b"x" * 1024}
    )
    archive.save_message(message(MESSAGE, SAM), "backfill")
    archive.save_message(message(2, ALEX), "backfill")
    return archive


@pytest.fixture
def run(
    settings_file: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> Command:
    """``run("stop", answer, answer, …)``: the exit status and everything printed, prompts too.
    Every answer must be asked for."""
    monkeypatch.setattr(cli, "_connect", lambda _settings: psycopg.connect(TEST_DSN))
    monkeypatch.setattr(Keyring, "from_settings", staticmethod(lambda _settings: KEYRING))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)

    def command(action: str, *answers: object) -> tuple[int, str]:
        waiting = [str(a) for a in answers]

        def answer(prompt: str = "") -> str:
            print(prompt)
            if not waiting:
                raise EOFError
            return waiting.pop(0)

        def seen(prompt: str = "") -> str:
            """What is typed here ends up in the output, and so in a container's log."""
            given = answer(prompt)
            print(given)
            return given

        monkeypatch.setattr("builtins.input", seen)
        monkeypatch.setattr("getpass.getpass", answer)
        status = cli.main(["--config", str(settings_file), "member", action])
        said = capsys.readouterr()
        assert not waiting, "not every answer was asked for"
        return status, said.out + said.err

    return command


def messages_of(conn: Conn, author_id: int) -> int:
    return count(conn, "SELECT count(*) FROM messages WHERE author_id = %s", author_id)


def test_stop_and_start(stored: Archive, run: Command, pg_conn: Conn) -> None:
    status, said = run("stop", SAM.id, SAM.id)
    assert status == 0
    assert "2 messages" in said
    assert "1 file" in said
    assert "35 days" in said
    assert said.index("can't be undone") < said.index("once more")
    assert stored.is_excluded(SAM.id)
    assert not stored.member(SAM.id).erased
    assert not stored.save_message(message(5, SAM), "live")
    assert messages_of(pg_conn, SAM.id) == 0
    assert messages_of(pg_conn, ALEX.id) == 1
    assert blob_files(stored.blobs.root) == []
    status, said = run("start", SAM.id, SAM.id)
    assert status == 0
    assert "never read" in said
    assert messages_of(pg_conn, SAM.id) == 0
    assert not stored.is_excluded(SAM.id)


def test_twice(stored: Archive, run: Command) -> None:
    run("stop", SAM.id, SAM.id)
    status, said = run("stop", SAM.id)
    assert status == 0
    assert "already" in said
    assert stored.member(SAM.id).out
    run("start", SAM.id, SAM.id)
    status, said = run("start", SAM.id, SAM.id)
    assert status == 0
    assert "isn't out" in said


def test_erased_after_a_stop(stored: Archive, run: Command) -> None:
    """Nothing is stored any more, so the ID is checked another way. But now it is for good."""
    run("stop", SAM.id, SAM.id)
    assert run("erase", SAM.id, "yes", SAM.id)[0] == 0
    assert stored.member(SAM.id).erased


def test_others_mentions_go_at_once(stored: Archive, run: Command) -> None:
    stored.save_message(message(7, ALEX, content=f"ask <@{SAM.id}>"), "live")
    run("stop", SAM.id, SAM.id)
    assert (stored.read_message(7) or {})["content"] == "ask <@someone>"
    assert stored.forget_mentions() == 0


def test_erase(stored: Archive, run: Command, pg_conn: Conn) -> None:
    status, said = run("erase", SAM.id, SAM.id)
    assert status == 0
    assert "2 messages" in said
    assert "1 file" in said
    assert "35 days" in said
    assert said.index("can't be undone") < said.index("once more")
    assert messages_of(pg_conn, SAM.id) == 0
    assert messages_of(pg_conn, ALEX.id) == 1
    assert stored.member(SAM.id).erased
    assert stored.is_excluded(SAM.id)
    assert blob_files(stored.blobs.root) == []


@pytest.mark.parametrize("action", ["stop", "erase"])
@pytest.mark.parametrize("second", [(ALEX.id,), ("",), ("yes",), ()])
def test_leaving_needs_the_same_id_twice(
    stored: Archive, run: Command, pg_conn: Conn, second: tuple[object, ...], action: str
) -> None:
    status, said = run(action, SAM.id, *second)
    assert status == 1
    assert "nothing was changed" in said
    assert messages_of(pg_conn, SAM.id) == 2
    assert messages_of(pg_conn, ALEX.id) == 1
    assert not stored.is_excluded(SAM.id)
    assert not stored.is_excluded(ALEX.id)


def test_an_erased_member(stored: Archive, run: Command) -> None:
    run("erase", SAM.id, SAM.id)
    status, said = run("start", SAM.id, SAM.id)
    assert status == 1
    assert "erased" in said
    for action in ("stop", "erase"):
        status, said = run(action, SAM.id)
        assert status == 0
        assert "already erased" in said
    assert stored.member(SAM.id).erased


def test_an_erased_member_whose_data_came_back(
    stored: Archive, run: Command, pg_conn: Conn
) -> None:
    """As after a restore. Then "already erased" would be wrong."""
    pg_conn.execute(
        "INSERT INTO rights.leavers (author_hash, for_good) VALUES (%s, true)",
        (KEYRING.author_hash(SAM.id),),
    )
    status, _ = run("erase", SAM.id, SAM.id)
    assert status == 0
    assert messages_of(pg_conn, SAM.id) == 0


def test_an_id_nothing_is_stored_from(stored: Archive, run: Command) -> None:
    """Perhaps a typing error. But a member may ask before they ever wrote."""
    for action in ("stop", "erase"):
        status, said = run(action, NOBODY, "no")
        assert status == 1
        assert "nothing is stored" in said
        assert not stored.is_excluded(NOBODY)
    assert run("stop", NOBODY, "yes", NOBODY)[0] == 0
    assert stored.member(NOBODY).out
    assert run("erase", NOBODY, "yes", NOBODY)[0] == 0
    assert stored.member(NOBODY).erased


@pytest.mark.parametrize(
    "wrong",
    [MESSAGE, GENERAL, "1", "", "abc", "-5", "1.5", "9" * 30, "9" * 19 + "9", "\u0663" * 18],
)
def test_not_a_members_id(stored: Archive, run: Command, wrong: object) -> None:
    """The first two are a stored message and a channel."""
    for action in ("stop", "start", "erase"):
        status, said = run(action, wrong)
        assert status == 1
        assert "nothing was changed" in said


def test_nothing_printed_names_anybody(stored: Archive, run: Command) -> None:
    said = "".join(
        run(action, *answers)[1]
        for action, *answers in (
            ("stop", SAM.id, SAM.id),
            ("start", SAM.id, SAM.id),
            ("erase", SAM.id, "yes", SAM.id),
            ("erase", SAM.id),
        )
    )
    assert str(SAM.id)[-4:] not in said  # in a small server four digits are enough
    for word in (SAM.username, SAM.display_name, "synthetic"):
        assert word not in said


@pytest.mark.parametrize("action", ["stop", "start"])
def test_a_typing_error_that_nobody_sees(stored: Archive, run: Command, action: str) -> None:
    status, said = run(action, SAM.id, ALEX.id)
    assert status == 1
    assert "nothing was changed" in said
    assert not stored.is_excluded(SAM.id)
    assert not stored.is_excluded(ALEX.id)


def test_not_from_a_script(stored: Archive, run: Command, monkeypatch: pytest.MonkeyPatch) -> None:
    """An ID in a command line would stay in the shell's history."""
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    status, said = run("stop")
    assert status == 1
    assert "terminal" in said


def test_pending_migrations(stored: Archive, run: Command, pg_conn: Conn) -> None:
    pg_conn.execute(
        "DELETE FROM icearchive_migrations"
        " WHERE version = (SELECT max(version) FROM icearchive_migrations)"
    )
    status, said = run("stop")
    assert status == 1
    assert "db migrate" in said


def test_a_member_who_is_writing(stored: Archive, second: Archive, run: Command) -> None:
    """The bot holds the member's lock for longer than the command waits."""
    with second._write():
        second._lock_member(SAM.id, exclusive=False)
        status, said = run("erase", SAM.id, SAM.id)
    assert status == 1
    assert "try again" in said
    assert not stored.is_excluded(SAM.id)


@pytest.mark.parametrize("action", ["stop", "erase"])
def test_where_the_files_are_not(stored: Archive, run: Command, pg_conn: Conn, action: str) -> None:
    """In a container without the file volume the member's files would stay there, forgotten."""
    root = stored.blobs.root
    root.rename(root.with_name("elsewhere"))
    status, said = run(action)
    assert status == 1
    assert "container" in said
    assert messages_of(pg_conn, SAM.id) == 2
    root.with_name("elsewhere").rename(root)
    assert run(action, SAM.id, SAM.id)[0] == 0
