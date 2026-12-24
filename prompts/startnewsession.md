# Start a new session: backup-ledger

Read this first in a new session, then wait for commands. This is not a handoff prompt:
it has no frontmatter and never moves to `done/`. Update it at the end of each session.

*Last updated: 2026-12-24.*

## Read at start

1. `CLAUDE.md`: project rules, security model, and the three standards' snippets.
2. `standards.md`: the adopted standards, their pinned versions, and the **deviation**
   on handoff-prompt-workflow.
3. Skim `docs/decisions.md` (newest at top). `docs/design.md`, `docs/threat-model.md` and
   `docs/providers.md` only when the work touches them.

## What it is

Off-site backups that stay safe when the backed-up host is compromised. An **agent**
image collects, `age`-encrypts and uploads with a write-only S3 key. A **server** image
verifies with list-only keys, tracks runs and alerts. One Python package, two images
(`ghcr.io/crzykidd/backup-ledger-{agent,server}`), one bare `VERSION`.

## Where things stand

- **v0.1.0 released 2026-12-13** (tag on `main`, images `:0.1.0`/`:0`/`:latest`). It's
  running in production on the maintainer's homelab, with B2 as the provider.
- `dev` is ahead of `main` with unreleased work (see `CHANGELOG.md` `[Unreleased]`): the
  server UI version badge and the per-user what's-new notice (migration `0003`), plus
  the CI split into Test and Integration jobs.
- The maintainer files deployment findings as GitHub issues ("check the issues board").
  Fixes land on `dev`. `Closes #N` only takes effect when `dev` merges to `main`.
- The B2 provider prototype checks are still **pending** (`docs/providers.md`). They're
  tracked, but they don't block anything.

## How we work here

- Anything over ~2 files or a few lines gets a handoff prompt in `prompts/` (from
  `TEMPLATE.md`), run by a spawned subagent on the prompt's `model:`. Small fixes are
  done in-session.
- **One commit per prompt.** The prompt file and its `git mv` into `prompts/done/` go in
  the same commit. Stage named paths only.
- **Deviation:** commit and push verified work (`ruff check .`, `ruff format --check .`,
  `pytest` green) to `dev` **without asking y/n**, then report. Never push to `main`, and
  never tag or release unless asked (see `docs/decisions.md`, 2026-12-24).
- This repo is code only. Deployment and real services belong to a separate infra
  session. Never touch the running instances.
- Releases go through `/release-prep <version>` (on `dev`, opens a PR) and then
  `/release-cut`, only after the PR is merged and `main` CI is green.

## Next steps (open as of 2026-12-24)

1. **#14: lifecycle-pruned hide markers reported as tamper.** Every job goes red once
   its finest tier passes the lifecycle hide age. The frequent tier is already red, and
   daily tiers will follow at about 30 days. This is the most urgent one. It changes the
   tamper rules in `docs/design.md` (and touches `threat-model.md`), so it starts with a
   **design (Opus) prompt** before code. The issue proposes `lifecycle_hide_after` plus
   slack on `BucketConfig`, matching each marker to its hidden version's age.
2. **#15: false size anomaly on steady growth.** `_size_anomalies()` compares only to a
   lagging median. The issue lists five options (a previous-object step factor,
   self-clearing, acknowledge, per-job tuning or warning severity, current versions
   only). Pick a combination, update the design, then code.
3. **Housekeeping, low priority.**
   - The homelab-configs registry `projects/backup-ledger/README.md` is stale
     ("planning, no code", `0.0.0`, "TBD"). The maintainer lands that change; give
     them a diff.
   - `DOCS_TO_SYNC` in `.claude/commands/release-prep.md` is still "TBD (build phase)".
     Fill it in (at least `docs/design.md`) before the next release prep.
4. After #14 and #15 are fixed and the maintainer is happy, run `/release-prep 0.2.0` (or
   the next version they choose).
