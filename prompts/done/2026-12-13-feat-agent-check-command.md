---
name: 2026-12-13-feat-agent-check-command
status: completed         # pending | completed | failed
created: 2026-12-13
model: sonnet
completed: 2026-12-13
result: added `backup-ledger-agent check` (backup_ledger/agent/check.py) with unit and Docker integration tests, docs and changelog; not committed
---

# Task: add `backup-ledger-agent check` — preflight for database and file sources (issue #7)

`keycheck` verifies bucket keys without a backup. Database and file sources have no
equivalent: a wrong host/role/password, a missing grant, a too-old `pg_dump`, or files
the agent's uid can't read only show up on a full `run --once`. Add a read-only
preflight. Read GitHub issue #7 (`gh issue view 7`) and issue #2 proposal 4
(`gh issue view 2`).

## Before you start

- Read `CLAUDE.md`, `standards.md`, design §4 (sources) and §4.11 (keycheck), and
  `backup_ledger/agent/{cli.py,keycheck.py}`, `backup_ledger/agent/sources/{postgres,mysql,files,dir,_util}.py`.
- You are running in a **git worktree** branched from `dev`. Work only in your worktree.
  This prompt file lives in the main checkout at
  `/home/manderse/projects/backup-ledger/prompts/2026-12-13-feat-agent-check-command.md`
  and is not in your worktree; see "When done".
- A parallel agent (issues #2–#6) is changing `files`/`dir` sources: adding
  `allow_unreadable: list[str]` and `extra_exclude: list[str]` to `FilesSource`, and
  making unreadable files fail the run. **Don't edit `sources/files.py`, `sources/dir.py`,
  `common/config.py` or recipes/examples.** Your check code must read those optional
  fields with `getattr(source, "allow_unreadable", [])` / `getattr(..., "extra_exclude", [])`
  so it works before and after their merge. Keep your edits to `CHANGELOG.md`,
  `README.md`, `docs/design.md` in your own bullets/paragraphs for an easy merge.
- Generic and public: no personal hostnames, IPs or paths.

## Working tree check

Run `git status --porcelain` before editing. The worktree should be clean.

## What to do

1. New subcommand `backup-ledger-agent check [--source NAME]` (one command, one module
   `backup_ledger/agent/check.py`). It loads config like the other subcommands, then for
   each source (or the named one) prints one OK / WARN / FAIL line plus detail lines, and
   exits 0 if all OK, 3 if only WARNs (match keycheck), 1 on any FAIL. It writes nothing:
   no staging, no state, no uploads, no reports.
   - **postgres:** connect with the configured host/port/db/user/password env (reuse the
     source's env/arg building — refactor a shared helper out of `postgres.py` if needed,
     without changing dump behaviour). Use `psql` (in the image? check the Dockerfile;
     if not, add the client package matching `pg_dump`) or `pg_dump --schema-only` to
     `/dev/null` … choose the cheapest reliable way; record the choice in
     `docs/decisions.md`. Report server version, the selected `pg_dump` major vs server
     major (FAIL if client < server), and dump-level access: FAIL if the role can't read
     every table in the configured db/schemas (e.g. `pg_read_all_data` membership or
     `has_table_privilege` over all user tables, listing the first few it can't read).
   - **mysql:** same idea with the `mysql` client: connect, version check vs `mysqldump`,
     and confirm `SELECT` (+ `SHOW VIEW`, `TRIGGER`, `EVENT`, `LOCK TABLES`/`--single-transaction`
     requirements as the dump uses them) on the configured database(s).
   - **sqlite:** file exists and is readable; `PRAGMA quick_check` via read-only URI.
   - **files / dir:** walk the configured paths with the same exclude logic the source
     uses (`exclude` + `extra_exclude` if present), report count of readable files/bytes
     and every unreadable path (first ~20, then a count). Unreadable not matching
     `allow_unreadable` = FAIL; matching = WARN. Don't copy anything.
   - **command:** WARN "not checked: command sources are only exercised by a real run"
     unless there's a cheap honest check (script exists and is executable → still OK/FAIL on that).
   - Never print secret values (passwords, DSNs with passwords). Reuse `redaction.py`.
2. Tests: unit tests with fakes/mocks for each source type's pass/fail paths and exit
   codes; Docker integration tests (marked `integration`, like the existing postgres/mysql
   ones) for postgres and mysql good-role vs no-grant role.
3. Docs: README (agent quick-start: run `check` after `keycheck`, before the first
   `run --once`; mention it after password rotation), design §4.11 or a new §4.12,
   `CHANGELOG.md` `[Unreleased]` → Added.
4. Validate: `ruff check . && ruff format --check .`, `pytest -m "not integration"`, and
   the integration tests if Docker is available. If you changed the Dockerfile, build the
   image and run `docker/smoke-test.sh`.

## Conventions to honor

- Match `keycheck`'s output style and exit codes. Commit prefix `feat:`. No `Co-authored-by:`.
- The agent stays read-only toward sources and write-only toward buckets; `check` touches
  no bucket.

## When done

1. Copy this prompt into your worktree at
   `prompts/done/2026-12-13-feat-agent-check-command.md` with frontmatter set
   (`status: completed`, `completed: 2026-12-13`, `result:` one line). Do not touch the
   main checkout.
2. Do **not** commit. Report back: worktree path and branch, file list, test results,
   proposed one-line commit message (with `Closes #7` on a following line), and any
   decisions or open questions.
