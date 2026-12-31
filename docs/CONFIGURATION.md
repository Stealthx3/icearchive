# Configuration

IceArchive reads one TOML settings file; every secret in it is a **reference to a file**, never a value.

- File: `--config <path>`, else `$ICEARCHIVE_CONFIG`, else `/etc/icearchive/icearchive.toml`.
- Example: [`config/icearchive.example.toml`](../config/icearchive.example.toml).
- Check it: `icearchive config check` (prints `OK` or each problem, and `WARN` for a key it doesn't know or an empty channel list; never prints a secret).

## Settings

| Key | Meaning |
| --- | --- |
| `discord.guild_id` | The one server IceArchive archives |
| `discord.channels` | Channel IDs to archive (the admin's list; the web panel takes over in Phase 6). A listed channel covers its public threads and forum posts. A private thread is archived only if its own ID is listed. Listing a category lists nothing in it |
| `discord.token_file` | File holding the bot token |
| `database.host`, `port`, `name`, `user` | PostgreSQL connection |
| `database.password_file` | File holding the database password |
| `crypto.kek_id` | Name of the current key-encryption key (for rotation) |
| `crypto.kek_file` | File holding the key-encryption key: 64 hex characters (256 bits) |
| `crypto.pepper_file` | File holding the pepper for keyed hashes of member IDs |
| `storage.blob_dir` | Where sealed attachment files are kept |
| `backups.archive_days` | The age, in days, of the oldest archive backup that could still be restored (default 35). Set it before the first real message ([why](OPERATOR-GUIDE.md#backups)) |

An unknown section, or an unknown key in `[capture]` or `[backups]`, stops the program.

## Rules for secrets

- A key named `token`, `password`, `kek`, `pepper`, `secret`, `key` or `api_key` anywhere in the file is
  refused: use `<key>_file`.
- Secret file paths must be absolute.
- A secret file readable by group or others is refused, except Docker secrets under `/run/secrets`.
- Secret values in the environment (`ICEARCHIVE_DISCORD_TOKEN`, `ICEARCHIVE_DB_PASSWORD`,
  `ICEARCHIVE_KEK`, `ICEARCHIVE_PEPPER`, `DISCORD_TOKEN`, `PGPASSWORD`) stop the program at start.
- Secret values are read when needed and never appear in `repr`, logs or command output.

## Making the secret files (owner, on the container host)

Run these on the container host, in the deployment folder, never on a shared machine. The token comes
from the Discord Developer Portal ([checklist](owner/discord-application.md)); paste it with an editor,
not on a command line.

```bash
mkdir -p secrets && chmod 700 secrets
openssl rand -hex 32 > secrets/archive_kek
openssl rand -hex 32 > secrets/archive_pepper
openssl rand -base64 32 > secrets/db_password
"${EDITOR:-nano}" secrets/discord_token
chmod 644 secrets/*
```

Compose mounts each file into its container with the file's own permissions, and the containers run as
their own users (IceArchive as uid 10001, PostgreSQL as `postgres`), so the files must be readable to
them (`644`). The `secrets/` folder itself stays `700`, so other users on the host can't reach the files.

**Keep a copy of `archive_kek` and `archive_pepper` somewhere safe and separate from the backups.**
Without the KEK, nothing in the archive can be read; with it beside the backups, the backups are only as
safe as that place.
