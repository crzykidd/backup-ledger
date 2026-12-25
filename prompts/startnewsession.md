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

- **v0.1.1 released 2026-12-24** (tag `v0.1.1` on `main` at `a5056a9`; images `:0.1.1`,
  `:0` and `:latest` for both agent and server). v0.1.0 was released 2026-12-13. It's
  running in production on the maintainer's homelab, with B2 as the provider; the
  infra session does the upgrade.
- 0.1.1 contains:
  - #14: on-schedule lifecycle hide markers are counted as expected pruning, not tamper.
    It needs `lifecycle_hide_after` set per bucket in `server.yml`.
  - #15: size anomalies are warnings compared to the recent maximum, with a new shrink
    check.
  - The version badge and the per-user what's-new notice.
  - Migrations `0003` and `0004`.
  - The CodeQL redirect hardening on the release-notes "Got it" form.
  - Upgrade notes at the top of the `[0.1.1]` changelog section: back up `/data`, since
    0.1.0 won't start on the migrated database; set the hide age; size warnings don't
    fail `/health`.
- #14 and #15 are closed. `[Unreleased]` is empty.
- **Branches:** #16 was **squash-merged**, then `main` was merged back into `dev`
  (`689e819`) so they share history again. After any future squash-merged release PR,
  do the same, or use "Create a merge commit" for release PRs.
- The maintainer files deployment findings as GitHub issues ("check the issues board").
  Fixes land on `dev`.
- The B2 provider prototype checks are still **pending** (`docs/providers.md`). #14's
  production data is partial evidence for check 2, recorded in `docs/decisions.md`.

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

1. **Check the issues board** (`gh issue list`). The open follow-ups from 0.1.1 are:
   - **#20 (bug):** the release-notes renderer shows literal `**` when bold contains a
     code span. It's a small fix in `server/release_notes.py`. Until then, avoid
     backticks inside bold in `CHANGELOG.md`.
   - **#17:** a second size anomaly doesn't alert while one is active. Wait for real
     data.
   - **#18:** the shrink check may warn after a legitimate drop from a sustained larger
     size. Wait for real data.
   - **#19:** a clear error when an older image starts on a newer database (today it's
     a raw Alembic error).
   - Plus any new deployment findings from the 0.1.1 upgrade.
2. **Before the next `/release-prep`:** fill in `DOCS_TO_SYNC` in
   `.claude/commands/release-prep.md`. It's still "TBD (build phase)" and should include
   at least `docs/design.md`.
3. **Nobody has looked at the new UI in a browser yet:** the size-warning tag, the
   Warnings table and the Lifecycle hides column. Tests only check the page content.
   Worth a look on a deployed `:latest`.
4. **Housekeeping, low priority.** The homelab-configs registry
   `projects/backup-ledger/README.md` is stale ("planning, no code", `0.0.0`, "TBD").
   The maintainer lands that change; give them a diff.
