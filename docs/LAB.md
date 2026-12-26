# Lab — icearchive
_Standard: VM-LAB-STANDARD v1.4 · Created 2026-12-17_

## Host (from lab.sh doctor)
- Host meets the standard's requirements (libvirt, KVM, virt-manager). Real values, if needed, go in the
  git-ignored `docs/LAB.local.md` (PII Redaction Standard §6).
- Network: default (NAT, 192.0.2.0/24 as a placeholder) · Pool: `VMDisks`
- Machine file: `~/.config/vm-lab/machine.env` (pool, base volumes, network)

## Guest decision (§2)
| Role | Kind | Rule | "Yes" answers | Note |
|---|---|---|---|---|
| main | vm | 2 | runs PostgreSQL and Docker | services and containers need a full VM |

## Guests (watch in virt-manager → QEMU/KVM)
| Guest | Kind | Base | vCPU/RAM | Purpose | Snapshots |
|---|---|---|---|---|---|
| lab-icearchive-main | vm | lab-base-debian13 | 2 / 3 GB | PostgreSQL 17 tests, container builds | clean |

## Provisioning
- `scripts/provision.sh` installs PostgreSQL 17, Python 3, uv and Docker in the guest, and a scratch test database.

## Commands
- Up: `scripts/lab.sh up` (count guests first: at most 3 on this host, across all projects)
- Test: `scripts/lab.sh run '~/.local/uv/bin/uv sync --all-extras && ICEARCHIVE_TEST_DSN=postgresql://icearchive:lab-scratch-only@localhost:5432/icearchive_test ~/.local/uv/bin/uv run pytest -m pg -v 2>&1 | tail -n 50'`
- Watch: `scripts/lab.sh view`
- Down at the end of each work unit: `scripts/lab.sh down`

## Host exceptions
- Unit tests that need no services run on the host in the repository's `.venv` (dependencies from PyPI);
  allowed by the coordinating session's brief, 2026-12-17.
- `docker compose config` (parsing only, nothing started) may run on the host to validate `compose.yaml`.

## Log
- 2026-12-17 — Lab set up on paper. The host was at its 3-guest limit, so the guest wasn't created and the
  PostgreSQL tests wait for a free slot.
- 2026-12-17 — Guest created (snapshot `clean`) and provisioned (PostgreSQL 17, uv, Docker). Full suite: 50
  passed, including the 9 PostgreSQL tests. `docker compose up --build` with throwaway secrets: migrate
  applied 0001, bot `check` OK (exit 0), db healthy. Found and fixed: the bot service needs `build:`
  (otherwise Compose tries to pull it), and secret files must be 644 inside a 700 folder. Guest shut down.
- 2026-12-26 — Phase 1 spike: `lab-icearchive-main` ran `spikes/icetome/spike.py` against icesuite-lab's shared
  Grimmory 3.6.0 (`icesuite labkit server up grimmory@3.6`; credentials by `server creds --pipe` into a private
  guest file, deleted afterwards). 11/11 steps passed twice; test book and users removed. Guest shut down.
  The server guest, which labkit started, was left running (labkit's commands don't stop the guest).
