"""Settings from a TOML file; every secret by reference only.

The settings file names secret *files* (Docker secrets, or files only the service user can read). A
secret's value is read when it's needed and never printed: :class:`SecretFile` shows only its path.
Inline secret values in the settings file, and secret values in the environment, are refused.

Search order for the settings file: the ``--config`` option, then ``ICEARCHIVE_CONFIG``, then
``/etc/icearchive/icearchive.toml``.
"""

from __future__ import annotations

import os
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from icearchive.policy import CapturePolicy

DEFAULT_PATH = Path("/etc/icearchive/icearchive.toml")
DEFAULT_BACKUP_DAYS = 35

# Keys that would hold a secret's value. Each must be given as ``<key>_file`` instead.
SECRET_KEYS = frozenset({"token", "password", "kek", "pepper", "secret", "key", "api_key"})
# Environment variables that must never carry a secret value.
FORBIDDEN_ENV = (
    "ICEARCHIVE_DISCORD_TOKEN",
    "ICEARCHIVE_DB_PASSWORD",
    "ICEARCHIVE_KEK",
    "ICEARCHIVE_PEPPER",
    "DISCORD_TOKEN",
    "PGPASSWORD",
)


class ConfigError(Exception):
    """The settings are missing, malformed, or try to hold a secret inline."""


@dataclass(frozen=True)
class SecretFile:
    """A secret, by path. The value is read on demand and never appears in ``repr`` or logs."""

    path: Path

    def read_bytes(self) -> bytes:
        try:
            mode = self.path.stat().st_mode
        except OSError as exc:
            raise ConfigError(f"secret file not readable: {self.path}") from exc
        if mode & (stat.S_IRWXG | stat.S_IRWXO) and not _is_docker_secret(self.path):
            raise ConfigError(f"secret file is readable by others; chmod 600 {self.path}")
        data = self.path.read_bytes().strip()
        if not data:
            raise ConfigError(f"secret file is empty: {self.path}")
        return data

    def read_text(self) -> str:
        return self.read_bytes().decode("utf-8")

    def __repr__(self) -> str:
        return f"SecretFile({str(self.path)!r})"


def _is_docker_secret(path: Path) -> bool:
    # Docker mounts secrets read-only under /run/secrets with mode 0444 by default.
    return path.is_relative_to("/run/secrets")


@dataclass(frozen=True)
class DatabaseSettings:
    host: str
    port: int
    name: str
    user: str
    password_file: SecretFile

    def conninfo(self) -> str:
        """A libpq connection string. Reads the password file; never log the result."""
        from psycopg.conninfo import make_conninfo

        return make_conninfo(
            host=self.host,
            port=self.port,
            dbname=self.name,
            user=self.user,
            password=self.password_file.read_text(),
        )


@dataclass(frozen=True)
class DiscordSettings:
    guild_id: int
    token_file: SecretFile
    channels: tuple[int, ...] = ()


@dataclass(frozen=True)
class CryptoSettings:
    kek_id: str
    kek_file: SecretFile
    pepper_file: SecretFile


@dataclass(frozen=True)
class Settings:
    discord: DiscordSettings
    database: DatabaseSettings
    crypto: CryptoSettings
    blob_dir: Path
    capture: CapturePolicy = field(default_factory=CapturePolicy)
    # The age of the oldest archive backup that could still be restored.
    archive_backup_days: int = DEFAULT_BACKUP_DAYS
    warnings: tuple[str, ...] = ()  # settings that are probably a mistake; key names only


def _section(data: dict[str, Any], name: str) -> dict[str, Any]:
    value = data.get(name)
    if not isinstance(value, dict):
        raise ConfigError(f"missing [{name}] section")
    return value


def _require(section: dict[str, Any], where: str, key: str, kind: type) -> Any:
    if key not in section:
        raise ConfigError(f"missing {where}.{key}")
    value = section[key]
    if kind is int and isinstance(value, bool):
        raise ConfigError(f"{where}.{key} must be an integer")
    if not isinstance(value, kind):
        raise ConfigError(f"{where}.{key} must be {kind.__name__}")
    return value


def _secret(section: dict[str, Any], where: str, key: str) -> SecretFile:
    path = Path(_require(section, where, f"{key}_file", str))
    if not path.is_absolute():
        raise ConfigError(f"{where}.{key}_file must be an absolute path")
    return SecretFile(path)


def _refuse_inline_secrets(data: dict[str, Any], where: str = "") -> None:
    for key, value in data.items():
        here = f"{where}.{key}" if where else key
        if isinstance(value, dict):
            _refuse_inline_secrets(value, here)
        elif key.lower() in SECRET_KEYS:
            raise ConfigError(
                f"{here} holds a secret inline; put it in a file and set {here}_file instead"
            )


def refuse_secret_env(environ: dict[str, str] | None = None) -> None:
    """Refuse to start when a secret value is set in the environment."""
    env = os.environ if environ is None else environ
    found = [name for name in FORBIDDEN_ENV if env.get(name)]
    if found:
        raise ConfigError(
            "secrets must come from files, not the environment; unset " + ", ".join(found)
        )


def parse(data: dict[str, Any]) -> Settings:
    """Build :class:`Settings` from parsed TOML."""
    _refuse_inline_secrets(data)
    unknown = set(data) - {"discord", "database", "crypto", "storage", "capture", "backups"}
    if unknown:  # what it was meant to set would silently stay at its default
        raise ConfigError(f"unknown section(s): {', '.join(sorted(unknown))}")
    d, db, cr = _section(data, "discord"), _section(data, "database"), _section(data, "crypto")
    guild_id = _require(d, "discord", "guild_id", int)
    channels = d.get("channels", [])
    if not isinstance(channels, list) or not all(
        isinstance(c, int) and not isinstance(c, bool) and c > 0 for c in channels
    ):
        raise ConfigError("discord.channels must be a list of channel IDs")
    if guild_id <= 0:
        raise ConfigError("discord.guild_id must be a Discord server ID")
    port = db.get("port", 5432)
    if not isinstance(port, int) or isinstance(port, bool) or not 0 < port < 65536:
        raise ConfigError("database.port must be a port number")
    storage = data.get("storage", {})
    blob_dir = Path(storage.get("blob_dir", "/var/lib/icearchive/blobs"))
    capture = _capture(data.get("capture", {}))
    return Settings(
        discord=DiscordSettings(
            guild_id=guild_id,
            token_file=_secret(d, "discord", "token"),
            channels=tuple(channels),
        ),
        database=DatabaseSettings(
            host=_require(db, "database", "host", str),
            port=port,
            name=_require(db, "database", "name", str),
            user=_require(db, "database", "user", str),
            password_file=_secret(db, "database", "password"),
        ),
        crypto=CryptoSettings(
            kek_id=_require(cr, "crypto", "kek_id", str),
            kek_file=_secret(cr, "crypto", "kek"),
            pepper_file=_secret(cr, "crypto", "pepper"),
        ),
        blob_dir=blob_dir,
        capture=capture,
        archive_backup_days=_backup_days(data.get("backups", {})),
        warnings=_warnings(data, bool(channels)),
    )


_KNOWN_KEYS = {
    "discord": {"guild_id", "channels", "token_file"},
    "database": {"host", "port", "name", "user", "password_file"},
    "crypto": {"kek_id", "kek_file", "pepper_file"},
    "storage": {"blob_dir"},
}


def _warnings(data: dict[str, Any], any_channels: bool) -> tuple[str, ...]:
    found = [
        f"unknown setting {section}.{key} is ignored"
        for section, known in _KNOWN_KEYS.items()
        for key in sorted(set(data.get(section, {})) - known)
    ]
    if not any_channels:
        found.append("discord.channels lists no channel: nothing will be archived")
    if "archive_days" not in data.get("backups", {}):
        found.append(f"backups.archive_days isn't set: {DEFAULT_BACKUP_DAYS} days are assumed")
    return tuple(found)


def _capture(section: Any) -> CapturePolicy:
    if not isinstance(section, dict):
        raise ConfigError("[capture] must be a table")
    unknown = set(section) - {"keep_edit_history", "capture_bots", "max_attachment_mb"}
    if unknown:
        raise ConfigError(f"unknown capture setting(s): {', '.join(sorted(unknown))}")
    default = CapturePolicy()
    keep = section.get("keep_edit_history", default.keep_edit_history)
    bots = section.get("capture_bots", default.capture_bots)
    mb = section.get("max_attachment_mb", default.max_attachment_bytes // (1024 * 1024))
    if not isinstance(keep, bool) or not isinstance(bots, bool):
        raise ConfigError("capture.keep_edit_history and capture.capture_bots are true or false")
    if not isinstance(mb, int) or isinstance(mb, bool) or not 0 < mb <= 1024:
        raise ConfigError("capture.max_attachment_mb must be 1 to 1024")
    return CapturePolicy(keep, bots, mb * 1024 * 1024)


def _backup_days(section: Any) -> int:
    if not isinstance(section, dict):
        raise ConfigError("[backups] must be a table")
    unknown = set(section) - {"archive_days"}
    if unknown:  # not only a warning: the default would apply, and may be too short
        raise ConfigError(f"unknown backups setting(s): {', '.join(sorted(unknown))}")
    days = section.get("archive_days", DEFAULT_BACKUP_DAYS)
    if not isinstance(days, int) or isinstance(days, bool) or not 0 < days <= 3650:
        raise ConfigError("backups.archive_days must be 1 to 3650")
    return days


def load(path: Path | None = None, environ: dict[str, str] | None = None) -> Settings:
    """Find, read and validate the settings file."""
    env = os.environ if environ is None else environ
    refuse_secret_env(dict(env))
    chosen = path or (Path(env["ICEARCHIVE_CONFIG"]) if env.get("ICEARCHIVE_CONFIG") else None)
    chosen = chosen or DEFAULT_PATH
    try:
        with chosen.open("rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError as exc:
        raise ConfigError(f"settings file not found: {chosen}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"settings file is not valid TOML: {exc}") from exc
    return parse(data)
