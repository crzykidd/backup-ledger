---
name: 2026-12-13-fix-files-permissions-forgejo
status: completed        # pending | completed | failed
created: 2026-12-13
model: sonnet
completed: 2026-12-13
result: files source fails on unreadable paths (allow_unreadable), extra_exclude, ssh/** excluded in Forgejo recipes, state-dir startup check, deploy docs; 509 tests pass
---

# Task: fail on unreadable files, add `extra_exclude`, fix Forgejo recipes/examples and deploy docs (issues #2–#6)

The first real deployment showed a `files` source running as uid 10001 could not read
Forgejo's `app.ini` (mode 600) and still reported success, and that several deploy
details are undocumented. Fix GitHub issues #2, #3, #4, #5, #6 (`gh issue view N` for
each; read all five first).

## Before you start

- Read `CLAUDE.md`, `standards.md`, `docs/design.md` §4 (sources, recipes), and
  `docs/decisions.md` (top entries) for conventions.
- You are running in a **git worktree** branched from `dev`. Work only in your worktree.
  This prompt file lives in the main checkout at
  `/home/manderse/projects/backup-ledger/prompts/2026-12-13-fix-files-permissions-forgejo.md`
  and is **not** in your worktree; see "When done".
- A parallel agent is adding a `check` subcommand (`dbcheck`/`sourcecheck`, issue #7) in
  another worktree. Do **not** add CLI subcommands. You'll both touch `CHANGELOG.md`,
  `README.md` and maybe `docs/design.md`: keep your edits to those files small and in
  your own paragraphs/bullets so a merge is easy.
- Generic and public: no personal hostnames, IPs or paths. `example.com`, placeholders.

## Working tree check

Run `git status --porcelain` before editing. The worktree should be clean.

## Maintainer decisions (already made — implement these)

1. **#2 — unreadable files fail the run by default.** In the `files` source (and `dir`
   if it has the same copier path), any file/dir that can't be read makes the source
   raise `SourceError` (run fails, exit 1, server sees `failed`) with a message naming
   the count and the first few relative paths, and hinting at `user:` / `allow_unreadable`.
   Add `allow_unreadable: list[str] = []` (glob patterns, same matching semantics as
   `exclude`) to `FilesSource` (and `DirSource` if relevant). Denied paths matching it
   are skipped with a warning as today. Keep the other warnings (changed, special,
   other-fs) as warnings.
2. **#3 — `extra_exclude: list[str] = []`** on `FilesSource` (and `DirSource` if it has
   `exclude`), always appended to `exclude`. This lets a job's `overrides:` add to a
   recipe's excludes without restating them. Make sure `config show` prints the
   effective exclude list (merged, or both fields — whichever is clearer) and that
   recipe merge semantics are documented.
3. **#4 — Forgejo recipes exclude `ssh/**` by default** (root-owned host keys). Document
   in the recipe header and `restore_notes` that a restore regenerates host keys and
   clients see a changed fingerprint. Keep `git/.ssh` (readable by the Forgejo uid;
   Forgejo can also rebuild `authorized_keys` from the DB — mention that in restore notes).
4. **#2 docs/examples** — the `files` sidecar must run as a uid that can read the
   source. In `examples/forgejo-postgres` and `examples/forgejo-mysql`, set the files
   sidecar to `user: "1000:1000"` (Forgejo's default uid/gid; say so in a comment and
   how to find it). The DB-only sidecar can stay on the image default uid. Note this in
   design §4 (sources) and the README agent quick-start.
5. **#5** — README agent quick-start and each example compose: a comment that the
   `/state` bind-mount dir must exist and be owned by the sidecar's uid, e.g.
   `install -d -m 700 -o 10001 -g 10001 /path/to/backup-state` (or the `user:` uid).
   Also: at agent startup (`run --once` and `serve`; reuse one helper) check `/state` (the
   configured state dir) is writable and fail with a clear message naming the current
   uid/gid. Not in `config validate` (it may run elsewhere).
6. **#6** — README agent section and example compose comments: the health endpoint is
   for the in-container Docker `HEALTHCHECK` only; don't publish 8080; the agent only
   makes outbound connections (bucket + server report URL); the server never connects
   to the agent. State the actual bind address (read `health.py`/config).

## What to do

1. Implement 1–3 and 5's startup check, with tests (unit tests for denied → fail,
   `allow_unreadable` match → warn, `extra_exclude` merge via a recipe override, the
   state-dir check). Simulate unreadable files with `chmod 000` in tmp dirs; skip those
   tests when running as root.
2. Update recipes (`recipes/forgejo-*.yml`), examples, README, design §4,
   `docs/decisions.md` (one entry for the fail-on-unreadable default + `extra_exclude`
   choice over `+`-suffix keys, and the `ssh/**` exclusion), `CHANGELOG.md`
   `[Unreleased]` (Changed: unreadable files fail runs; Added: `allow_unreadable`,
   `extra_exclude`, state-dir check; Fixed/docs as appropriate).
3. Validate: `ruff check . && ruff format --check .`, `pytest -m "not integration"`,
   `backup-ledger-agent config validate` against each example (see CI's
   "Config validation" job in `.github/workflows/ci.yml` for the exact invocation), and
   `docker compose --env-file .env.example config --quiet` in each example dir if a
   `.env.example` exists.

## Conventions to honor

- pydantic v2 models, `extra="forbid"` as existing models do.
- Changelog entry in the same commit. Commit prefix `fix:`. No `Co-authored-by:`.
- Don't weaken the security model (no new agent read/list/delete rights).

## When done

1. Copy this prompt from the main checkout into your worktree at
   `prompts/done/2026-12-13-fix-files-permissions-forgejo.md` with frontmatter set
   (`status: completed`, `completed: 2026-12-13`, `result:` one line). Do not touch the
   main checkout.
2. Do **not** commit. Report back: the worktree path and branch, the file list, test
   results, the proposed one-line commit message (ending with
   `Closes #2, #3, #4, #5, #6` on a following line), and any decisions or open questions.
