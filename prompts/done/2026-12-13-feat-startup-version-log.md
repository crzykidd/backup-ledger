---
name: 2026-12-13-feat-startup-version-log
status: completed
created: 2026-12-13
model: sonnet
completed: 2026-12-13
result: version_string() + BL_BUILD_REVISION in startup logs, CLIs, /status; REVISION build arg; tests and smoke tests pass
---

# Task: log the version and build revision when the agent and server start

The maintainer wants the version in the log when each service starts. The agent's
`serve` already logs `backup-ledger agent <version>: job=… schedule=…`; the server logs
only `listening on host:port`. And on `:dev` images the version is always `0.0.0` (no
release yet), so the line can't tell two builds apart. Add the git revision.

## Before you start

- Read `CLAUDE.md`, `standards.md`, `backup_ledger/common/version.py`,
  `backup_ledger/agent/{service.py,cli.py,run.py}`, `backup_ledger/server/cli.py`,
  `docker/{agent,server}.Dockerfile`, `docker/*smoke-test.sh`,
  `.github/workflows/{publish.yml,ci.yml}`.
- You run in a **git worktree**. First run `git log --oneline -1`: it must be `ad7062a`
  or later on `dev`. If not, `git merge --ff-only dev` while the tree is clean. Work only
  in your worktree; this prompt is at
  `/home/manderse/projects/backup-ledger/prompts/2026-12-13-feat-startup-version-log.md`
  in the main checkout, which you must not edit.
- A parallel agent is changing `agent/sources/files.py`, bundle/manifest code and the
  Forgejo recipes. Don't touch those. Keep `CHANGELOG.md` / `README.md` / `docs/*` edits
  in your own bullets.

## What to do

1. Build revision: add `ARG REVISION=unknown` to both Dockerfiles, set
   `org.opencontainers.image.revision` and an env var (e.g. `BL_BUILD_REVISION`) from it.
   In `publish.yml` pass `REVISION=${{ github.sha }}` alongside `VERSION`. CI's image
   build job can pass it too if cheap.
2. `common/version.py`: add `get_build_revision()` (env var, short 12-char form, or
   `None` if unset/`unknown`) and `version_string()` returning e.g. `0.0.0 (rev 1a2b3c4d5e6f)`
   or just `0.0.0`. Never read git at runtime.
3. Startup log line, INFO, first line after logging is set up:
   - agent `serve`: change the existing line to use `version_string()`
     (`backup-ledger agent 0.0.0 (rev …): job=… schedule=…`).
   - agent `run --once`: log the same version line at start (it's often run from cron;
     the version belongs in its log too).
   - server `serve`: `backup-ledger server 0.0.0 (rev …) starting` before `listening on`.
   - `version` subcommands and `--version` on both CLIs print the same `version_string()`.
   - Optional, if trivial: include `version`/`revision` in the agent `/status` and the
     server's health JSON/pages footer if they already show a version.
   - Keep `agent_version` in reports as the bare semver (the report schema expects it);
     add the revision to reports only if the schema already allows extra fields; don't
     change the report schema.
4. Smoke tests: assert the startup/version output contains the version; build the images
   locally with `--build-arg REVISION=test1234` and run both smoke tests if Docker works.
5. Tests for `version_string()` with/without the env var and for the server/agent startup
   lines (caplog).
6. `CHANGELOG.md` `[Unreleased]` → Added; README/design only where startup output or
   image labels are described.
7. Validate: `ruff check . && ruff format --check .`, `pytest -m "not integration"`,
   actionlint on changed workflows if available.

## Conventions to honor

- Commit prefix `feat:`. No `Co-authored-by:`. `VERSION` stays bare semver; no `v` prefix.

## When done

1. Copy this prompt into your worktree at `prompts/done/<same name>.md` with frontmatter
   set (`status: completed`, `completed: 2026-12-13`, `result:` one line).
2. Do **not** commit. Report: worktree path/branch, base commit, file list, test results,
   proposed one-line message, decisions, open questions.
