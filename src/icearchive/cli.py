"""The ``icearchive`` command.

Phase 0 commands:

* ``icearchive version``
* ``icearchive config check``: validate the settings and that every secret file is readable
  (values are never printed)
* ``icearchive db migrate``: apply pending raw store migrations
* ``icearchive db status``: list applied and pending migrations
* ``icearchive rights init``: record the pepper's and the KEK's check values in the rights schema,
  once, after the first migration; capture refuses to start until they're there
* ``icearchive member stop | start | erase``: what a member asked for. Needs a terminal, because the
  member's ID is asked for and never taken from the command line
* ``icearchive check``: settings, database and migrations together; the container's Phase 0 command

The bot (``icearchive bot``) arrives with Phase 2's capture core.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from icearchive import __version__
from icearchive.config import ConfigError, Settings, load
from icearchive.quiet import no_memory_dumps


def _settings(args: argparse.Namespace) -> Settings:
    return load(Path(args.config) if args.config else None)


def _check_secrets(settings: Settings) -> list[str]:
    problems: list[str] = []
    secrets = (
        ("discord token", settings.discord.token_file),
        ("database password", settings.database.password_file),
        ("key-encryption key", settings.crypto.kek_file),
        ("pepper", settings.crypto.pepper_file),
    )
    for label, ref in secrets:
        try:
            ref.read_bytes()
        except ConfigError as exc:
            problems.append(f"{label}: {exc}")
    try:
        from icearchive.crypto import KEY_BYTES

        if len(settings.crypto.kek_file.read_bytes()) != KEY_BYTES * 2:
            problems.append(f"key-encryption key: expected {KEY_BYTES * 2} hex characters")
        else:
            bytes.fromhex(settings.crypto.kek_file.read_text())
    except ConfigError:
        pass  # already reported above
    except ValueError:
        problems.append("key-encryption key: not hexadecimal")
    return problems


def cmd_config_check(args: argparse.Namespace) -> int:
    settings = _settings(args)
    problems = _check_secrets(settings)
    for warning in settings.warnings:
        print(f"WARN {warning}", file=sys.stderr)
    for problem in problems:
        print(f"FAIL {problem}", file=sys.stderr)
    if problems:
        return 1
    print(
        f"OK settings for server {settings.discord.guild_id}, "
        f"{len(settings.discord.channels)} channel(s) listed"
    )
    return 0


def _connect(settings: Settings):  # type: ignore[no-untyped-def]
    import psycopg

    return psycopg.connect(settings.database.conninfo())


def cmd_db_migrate(args: argparse.Namespace) -> int:
    from icearchive.store.migrate import migrate

    with _connect(_settings(args)) as conn:
        done = migrate(conn)
    for m in done:
        print(f"applied {m.version:04d}_{m.name}")
    if not done:
        print("up to date")
    return 0


def cmd_db_status(args: argparse.Namespace) -> int:
    from icearchive.store.migrate import status

    with _connect(_settings(args)) as conn:
        applied, todo = status(conn)
    print("applied: " + (", ".join(f"{v:04d}" for v in applied) or "none"))
    print("pending: " + (", ".join(f"{m.version:04d}_{m.name}" for m in todo) or "none"))
    return 0


def cmd_rights_init(args: argparse.Namespace) -> int:
    from icearchive.store.archive import Archive, Keyring, StoreError

    settings = _settings(args)
    keyring = Keyring.from_settings(settings.crypto)
    with _connect(settings) as conn:
        try:
            made = Archive.initialize_rights(conn, keyring)
        except StoreError as exc:
            print(f"FAIL {exc}", file=sys.stderr)
            return 1
    print("OK check values recorded" if made else "OK check values already recorded and matching")
    return 0


def cmd_member(args: argparse.Namespace) -> int:
    if not sys.stdin.isatty():
        print(
            "FAIL this command asks questions, so it needs a terminal"
            " (with Docker: docker compose exec, without -T)",
            file=sys.stderr,
        )
        return 1
    from icearchive import members
    from icearchive.store.archive import Archive, Keyring, StoreError
    from icearchive.store.blobs import BlobStore
    from icearchive.store.migrate import status

    settings = _settings(args)
    with _connect(settings) as conn:
        _, todo = status(conn)
        if todo:
            print(
                f"FAIL {len(todo)} migration(s) pending; run `icearchive db migrate`",
                file=sys.stderr,
            )
            return 1
        try:
            keyring = Keyring.from_settings(settings.crypto)
            archive = Archive(conn, keyring, BlobStore(settings.blob_dir), settings.capture)
        except StoreError as exc:
            print(f"FAIL {exc}", file=sys.stderr)
            return 1
        return members.run(args.action, archive, settings.archive_backup_days)


def cmd_check(args: argparse.Namespace) -> int:
    if cmd_config_check(args) != 0:
        return 1
    from icearchive.store.migrate import status

    with _connect(_settings(args)) as conn:
        _, todo = status(conn)
        verbosity = conn.execute("SHOW log_error_verbosity").fetchone()[0]
    if verbosity != "terse":
        print("WARN set log_error_verbosity=terse on the database", file=sys.stderr)
    if todo:
        print(
            f"FAIL {len(todo)} migration(s) pending; run `icearchive db migrate`", file=sys.stderr
        )
        return 1
    print("OK database reachable, migrations current")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="icearchive", description=__doc__.splitlines()[0])
    parser.add_argument(
        "--config",
        help="settings file (default: $ICEARCHIVE_CONFIG or /etc/icearchive/icearchive.toml)",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("version", help="print the version").set_defaults(
        func=lambda _a: print(__version__) or 0
    )
    cfg = sub.add_parser("config", help="settings").add_subparsers(dest="action", required=True)
    cfg.add_parser("check", help="validate settings and secret files").set_defaults(
        func=cmd_config_check
    )
    db = sub.add_parser("db", help="raw store").add_subparsers(dest="action", required=True)
    db.add_parser("migrate", help="apply pending migrations").set_defaults(func=cmd_db_migrate)
    db.add_parser("status", help="list applied and pending migrations").set_defaults(
        func=cmd_db_status
    )
    rights = sub.add_parser("rights", help="members' rights").add_subparsers(
        dest="action", required=True
    )
    rights.add_parser("init", help="record the pepper and KEK check values").set_defaults(
        func=cmd_rights_init
    )
    member = sub.add_parser("member", help="what a member asked for").add_subparsers(
        dest="action", required=True
    )
    for action, text in (
        ("stop", "remove everything of a member, and archive nothing more until a start"),
        ("start", "archive a member again, from now on"),
        ("erase", "like stop, and there is no way back"),
    ):
        member.add_parser(action, help=text).set_defaults(func=cmd_member)
    sub.add_parser("check", help="settings, database and migrations").set_defaults(func=cmd_check)
    return parser


def main(argv: list[str] | None = None) -> int:
    no_memory_dumps()
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except ConfigError as exc:
        print(f"icearchive: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
