# Usage Plan — icearchive
_Standard: TOKEN-USAGE-OPTIMIZATION-STANDARD v1.3 · Created 2026-12-17_
_Plan: Claude Max · weekly reset per Settings > Usage · project share set by the IceSuite coordinating session_

## Routing (A)
Project default effort (`.claude/settings.json` → `effortLevel`): medium
| Task type | Tier | Effort | Why |
|---|---|---|---|
| Planning, reviews, audits, gates | opus | high | decisions are expensive to reverse |
| Schema and members'-rights design | opus | high | the raw store is the master copy |
| Executing planned work (code, docs, tests) | opus | medium | default build work |
| Mechanical steps (formatting, lockfile, renames) | haiku or opus | low | no judgement needed |
| Web lookups (Discord docs) | web-fetch agent | low | conclusion only |

No Fable except under the Frontier rule, with the reason logged here. No usage credits or API keys.

## Agents (B)
| Agent | Model | Effort | Tools | Used for |
|---|---|---|---|---|
| web-fetch | inherited | low | WebFetch | reading Discord's developer docs |
| runner | haiku | low | Bash | run the test suite, return failures only (when suites grow) |

Child tasks carry this plan's usage block (§4.1).

## Tools (C)
| Tool | Path | Scope | Replaces |
|---|---|---|---|
| repo-check | scripts/repo-check.mjs | standard | manual structure audit |
| pii-scan | scripts/pii-scan.mjs | standard | manual PII review |
| lab | scripts/lab.sh | standard | hand-run virsh |
Candidates to watch: seeding a synthetic archive for renderer tests (Phase 4).

## Pacing (D)
One session per 5-hour window; checkpoint to `docs/handoff/` and stop if the weekly limit passes 75% or
the 5-hour window passes 80%.
| Session | Covers | Size | Checkpoint |
|---|---|---|---|
| 1 | Phase 0 foundations | M | branch ready for the coordinating session's review |
| 2 | Phase 1 IceTome spike | S | spike report (needs the live IceTome) |
| 3–5 | Phases 2–4 | L each | one phase per session, at its gate |

## Context (E)
- Never read by default: `uv.lock`, `LICENSE`, `docs/standards/*` (read the section needed), `.venv/`.
- On-demand docs: `docs/RAW-STORE.md`, `docs/CONFIGURATION.md`, `docs/owner/*`.
- CLAUDE.md line budget: 60

## Log
- 2026-12-17 — Phase 0 run at medium as briefed; no slides.
- 2026-12-31 — effort Phase 2 store for the engine medium → high (risky: locks, commit outcomes); back to
  medium for the backfill.
- 2026-12-31 — effort Phase 2 store rework medium → high (risky: concurrency and members' rights, after
  a review with five blocking points); back to medium for the next PR.
- 2026-12-26 — Phase 1 spike at medium; one read-only Explore agent mapped Grimmory's API from the icetome
  checkout; no slides.

## Handoff
Phase 1 (the IceTome spike) passed in the lab on 26 Dec and waits for the owner's gate and answers on the
live IceTome (`docs/spikes/icetome.md`). Next: Phase 2, capture core, needs the Discord application and test
server (owner checklists).
