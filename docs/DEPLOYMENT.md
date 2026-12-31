# Deployment

IceArchive runs as Docker containers on its own container host and uploads to IceTome over the network
(27 Nov). [`compose.yaml`](../compose.yaml) has three services:

| Service | Image | Does |
| --- | --- | --- |
| `db` | `postgres:17` | The raw store. On an internal network only; never reachable from outside. |
| `migrate` | `icearchive` (built from the [`Dockerfile`](../Dockerfile)) | Applies pending migrations, then exits. |
| `bot` | `icearchive` | Phase 0: `icearchive check` (settings, database, migrations), then exits. Phase 2: the bot. |

Volumes: `pgdata` (the database) and `blobs` (sealed attachments). Backups go to the outside backup
service (27 Nov) in three streams with different retention: the archive (the database without the
`keystore` and `rights` schemas, plus `blobs`), the keystore alone, and the rights schema alone. Use logical dumps only, never copies of
`pgdata`. See [Raw store → Backups](RAW-STORE.md#backups).

## First start (owner)

1. On the container host, put the repository (or a release) in a deployment folder.
2. Make the secret files: [Configuration → Making the secret files](CONFIGURATION.md#making-the-secret-files-owner-on-the-container-host).
3. `cp config/icearchive.example.toml config/icearchive.toml` and set the server and channel IDs.
4. `docker compose up --build`. Expect `migrate` to print each applied migration, and `bot` to print
   `OK database reachable, migrations current`.
5. Once, after the first migration: `docker compose run --rm migrate rights init`. It records the
   pepper's and the KEK's check values; capture refuses to start until they're there, and stops if the
   pepper or KEK ever changes.

## Hardening already in place

- The bot runs as an unprivileged user, with a read-only root file system, no capabilities and
  `no-new-privileges`.
- Secrets arrive as Docker secrets (files under `/run/secrets`), never as environment variables.
- The database sits on an internal network with no route out.

## Later phases

- Phase 1 pins the IceTome (Grimmory) version and adds IceTome's address and an upload credential (as a
  secret file).
- Phase 6 adds the web panel behind IceSuite sign-in (Keycloak), in the icesuite-server home deployment.
