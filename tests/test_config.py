from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from icearchive.config import ConfigError, SecretFile, load, parse, refuse_secret_env


def test_load_valid(settings_file: Path) -> None:
    s = load(settings_file, environ={})
    assert s.discord.guild_id == 100000000000000001
    assert s.discord.channels == (100000000000000002, 100000000000000003)
    assert s.database.port == 5432
    assert s.crypto.kek_id == "kek-2026"
    assert s.discord.token_file.read_text() == "placeholder-not-a-token"


def test_env_points_at_file(settings_file: Path) -> None:
    s = load(environ={"ICEARCHIVE_CONFIG": str(settings_file)})
    assert s.database.host == "db"


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load(tmp_path / "nope.toml", environ={})


def test_bad_toml(tmp_path: Path) -> None:
    p = tmp_path / "bad.toml"
    p.write_text("[discord", encoding="utf-8")
    with pytest.raises(ConfigError, match="TOML"):
        load(p, environ={})


def _data(settings_file: Path) -> dict[str, object]:
    return tomllib.loads(settings_file.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("section", "key"),
    [
        ("discord", "token"),
        ("database", "password"),
        ("crypto", "kek"),
        ("crypto", "pepper"),
    ],
)
def test_inline_secret_refused(settings_file: Path, section: str, key: str) -> None:
    data = _data(settings_file)
    data[section][key] = "inline-value"  # type: ignore[index]
    with pytest.raises(ConfigError, match="inline"):
        parse(data)


def test_relative_secret_path_refused(settings_file: Path) -> None:
    data = _data(settings_file)
    data["discord"]["token_file"] = "token.txt"  # type: ignore[index]
    with pytest.raises(ConfigError, match="absolute"):
        parse(data)


@pytest.mark.parametrize("bad", [0, -5, True, "123"])
def test_bad_guild_id(settings_file: Path, bad: object) -> None:
    data = _data(settings_file)
    data["discord"]["guild_id"] = bad  # type: ignore[index]
    with pytest.raises(ConfigError):
        parse(data)


def test_bad_channels(settings_file: Path) -> None:
    data = _data(settings_file)
    data["discord"]["channels"] = ["general"]  # type: ignore[index]
    with pytest.raises(ConfigError, match="channels"):
        parse(data)


def test_bad_port(settings_file: Path) -> None:
    data = _data(settings_file)
    data["database"]["port"] = 70000  # type: ignore[index]
    with pytest.raises(ConfigError, match="port"):
        parse(data)


def test_missing_section(settings_file: Path) -> None:
    data = _data(settings_file)
    del data["crypto"]
    with pytest.raises(ConfigError, match=r"\[crypto\]"):
        parse(data)


def test_secret_env_refused() -> None:
    with pytest.raises(ConfigError, match="ICEARCHIVE_DISCORD_TOKEN"):
        refuse_secret_env({"ICEARCHIVE_DISCORD_TOKEN": "x"})
    refuse_secret_env({"ICEARCHIVE_CONFIG": "/etc/x.toml"})


def test_secret_never_in_repr(settings_file: Path) -> None:
    s = load(settings_file, environ={})
    assert "placeholder-not-a-token" not in repr(s)
    assert "placeholder-password" not in repr(s)


def test_world_readable_secret_refused(tmp_path: Path) -> None:
    p = tmp_path / "s"
    p.write_text("value", encoding="utf-8")
    p.chmod(0o644)
    with pytest.raises(ConfigError, match="readable by others"):
        SecretFile(p).read_bytes()


def test_empty_secret_refused(tmp_path: Path) -> None:
    p = tmp_path / "s"
    p.write_text("\n", encoding="utf-8")
    p.chmod(0o600)
    with pytest.raises(ConfigError, match="empty"):
        SecretFile(p).read_bytes()


def test_missing_secret(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not readable"):
        SecretFile(tmp_path / "none").read_bytes()


def test_conninfo_reads_password(settings_file: Path) -> None:
    s = load(settings_file, environ={})
    info = s.database.conninfo()
    assert "dbname=icearchive" in info
    assert "placeholder-password" in info


def test_capture_defaults_are_the_protective_ones(settings_file: Path) -> None:
    c = load(settings_file, environ={}).capture
    assert (c.keep_edit_history, c.capture_bots, c.max_attachment_bytes) == (
        False,
        False,
        100 * 1024 * 1024,
    )


def test_capture_settings_parsed_and_checked(settings_file: Path) -> None:
    data = _data(settings_file)
    data["capture"] = {"keep_edit_history": True, "capture_bots": True, "max_attachment_mb": 8}
    c = parse(data).capture
    assert (c.keep_edit_history, c.capture_bots, c.max_attachment_bytes) == (True, True, 8 << 20)
    for bad in ({"keep_edit_history": "yes"}, {"max_attachment_mb": 0}, {"surprise": 1}):
        data["capture"] = bad
        with pytest.raises(ConfigError):
            parse(data)


def test_misspelt_and_empty_channel_list_warned(settings_file: Path) -> None:
    data = _data(settings_file)
    assert parse(data).warnings == ()
    discord = data["discord"]
    assert isinstance(discord, dict)
    discord["chanels"] = discord.pop("channels")
    assert parse(data).warnings == (
        "unknown setting discord.chanels is ignored",
        "discord.channels lists no channel: nothing will be archived",
    )


def test_how_long_archive_backups_are_kept(settings_file: Path) -> None:
    data = _data(settings_file)
    unsets: tuple[dict[str, object], ...] = ({}, {"backups": {}})
    for unset in unsets:
        settings = parse({k: v for k, v in data.items() if k != "backups"} | unset)
        assert settings.archive_backup_days == 35
        assert settings.warnings == ("backups.archive_days isn't set: 35 days are assumed",)
    data["backups"] = {"archive_days": 60}
    settings = parse(data)
    assert settings.archive_backup_days == 60
    assert settings.warnings == ()


@pytest.mark.parametrize("name", ["backup", "Backups", "retention"])
def test_an_unknown_section_is_refused(settings_file: Path, name: str) -> None:
    """What it was meant to set would silently stay at its default."""
    with pytest.raises(ConfigError, match=name):
        parse(_data(settings_file) | {name: {"archive_days": 60}})


@pytest.mark.parametrize(
    "bad",
    [
        {"archive_days": 0},
        {"archive_days": True},
        {"archive_days": "35"},
        {"archive_days": 3651},
        {"archiv_days": 60},  # misspelt: it would silently mean 35, and marks would go too early
        35,
    ],
)
def test_a_wrong_backup_lifetime_is_refused(settings_file: Path, bad: object) -> None:
    data = _data(settings_file)
    data["backups"] = bad
    with pytest.raises(ConfigError, match="backups"):
        parse(data)
