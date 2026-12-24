# Start a new session: backup-ledger

Read this first in a new session, then wait for commands. This is not a handoff prompt:
it has no frontmatter and never moves to `done/`. Update it at the end of each session.

*Last updated: 2026-12-24 (end of session).*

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
- `dev` is ahead of `main` with unreleased work. `CHANGELOG.md` `[Unreleased]` has all
  of it:
  - The server UI version badge and the per-user what's-new notice (migration `0003`).
  - The CI split into Test and Integration jobs.
  - **#14 fixed** (`81694d8`): on-schedule lifecycle hide markers are counted as
    expected pruning, not tamper. Operators must set `lifecycle_hide_after` per bucket
    (with an optional per-job, per-tier override) to get this; unset keeps the old
    behaviour. Adds migration `0004`.
  - **#15 fixed** (`c543ec9`): the size check compares to the largest of the last 10
    current versions, with a new shrink check. Size anomalies are now **warnings**:
    health stays 200, a low-priority alert is sent, and `size_anomaly_factor` can be set
    per job or turned off.
  - `876422e`: test containers are removed with `-v`. Leaked anonymous volumes (about
    30 GB) had filled the disk.
- #14 and #15 stay open on GitHub until `dev` merges to `main`, since the `Closes #N`
  lines only take effect then.
- The maintainer files deployment findings as GitHub issues ("check the issues board").
  Fixes land on `dev`.
- The B2 provider prototype checks are still **pending** (`docs/providers.md`). They're
  tracked, but they don't block anything. #14's production data is recorded in
  `docs/decisions.md` as partial evidence for check 2, but doesn't settle it.

## Running the tests locally

- There's no `.venv` in the repo. Make one, e.g. in the scratchpad, with
  `pip install -e '.[server,dev]'`. **The `server` extra is required.** Without it,
  every server test is skipped without any warning and pytest reports only about 411
  tests.
- The full suite is **about 666 tests and takes about 2–2.5 minutes**, including Docker
  databases and e2e. Give pytest a timeout of 400 s or more, or run it in the
  background.
- Docker must have free disk space. If tests fail with "no space left on device", check
  `df -h /` and `docker system df`, and ask before pruning.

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

## Next steps (open as of end of session 2026-12-24)

1. **Release 0.2.0** when the maintainer is ready: `/release-prep 0.2.0` on `dev`, which
   opens the PR to `main`, then `/release-cut` once it's merged and `main` CI is green.
   Before prep, fill in `DOCS_TO_SYNC` in `.claude/commands/release-prep.md`; it's still
   "TBD (build phase)" and should include at least `docs/design.md`. The release notes
   should tell operators to set `lifecycle_hide_after` on their buckets.
2. **Check the issues board** for new deployment findings (`gh issue list`).
3. **Housekeeping, low priority.** The homelab-configs registry
   `projects/backup-ledger/README.md` is stale ("planning, no code", `0.0.0`, "TBD").
   The maintainer lands that change; give them a diff.
