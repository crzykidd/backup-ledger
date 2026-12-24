---
name: 2026-12-13-feat-server-version-badge-release-notes
status: completed
created: 2026-12-13
model: sonnet
completed: 2026-12-13
result: server UI version badge by build channel plus per-user what's-new notice (migration 0003); lint, 613 tests and server image smoke test pass; not committed
---

# Task: server UI version badge (release vs dev builds) and a "what's new" popup after an upgrade

Maintainer request: "add version info to the main page, maybe top right of the interface,
showing both release and dev builds. Also release notes should pop up when you upgrade to a
new release."

## Before you start

- Read `CLAUDE.md`, `standards.md`, design §6 (server UI, security headers/CSP, auth),
  `backup_ledger/common/version.py` (`get_version`, `get_build_revision`, `version_string`),
  `backup_ledger/server/{app.py,ui.py,models.py,accounts.py}`, `templates/base.html`,
  `static/style.css`, `migrations/versions/`, `docker/server.Dockerfile`,
  `.github/workflows/publish.yml`, `CHANGELOG.md`.
- You run in a **git worktree**. First `git log --oneline -1`; it must equal
  `git log --oneline -1 dev` (currently `6a60782` or later). If not, `git merge --ff-only dev`
  while clean. Work only in the worktree; this prompt is at
  `/home/manderse/projects/backup-ledger/prompts/2026-12-13-feat-server-version-badge-release-notes.md`
  in the main checkout, which you must not edit.
- A parallel agent is speeding up CI: it edits `.github/workflows/ci.yml`, test conftests
  and the e2e tests. **Don't touch `ci.yml` or `tests/e2e/`**. You may edit
  `publish.yml` and the Dockerfiles.
- The server sends a strict CSP: no inline scripts or styles. Any JS goes in a static file
  served by the app; prefer no JS at all (a server-rendered `<dialog open>` or a banner
  with a POST "dismiss" form works without JS).

## What to do

1. **Build channel.** Add `ARG CHANNEL=dev` → `ENV BL_BUILD_CHANNEL` to both Dockerfiles
   (keep them in step even though only the server shows it). In `publish.yml` pass
   `CHANNEL=release` for the `release` event, `CHANNEL=main` for pushes to `main`, and
   `CHANNEL=dev` for pushes to `dev`. Add `get_build_channel()` to `common/version.py`
   (`release` | `main` | `dev`; unset → `dev` when running from a source tree, tests can
   set it). Keep `version_string()` output stable (other code and smoke tests use it).
2. **Badge, top right of every page (logged-in and the login/setup pages):**
   - release: `v0.1.0` linking to `https://github.com/crzykidd/backup-ledger/releases/tag/v0.1.0`.
   - main / dev: `0.1.0 · dev · 1a2b3c4` (short rev; channel shown) styled visibly
     different (e.g. amber), linking to the commit
     `https://github.com/crzykidd/backup-ledger/commit/<full rev>` when the revision is known.
   - Hover title with the full `version_string()`. Put the repo URL in one constant.
   - Expose via a Flask context processor. Don't leak more on the unauthenticated pages
     than the version (that's already public via `/api/v1/meta`; check what meta returns
     and keep them consistent).
3. **Release notes on upgrade.**
   - Bundle `CHANGELOG.md` into the server package/image (package data or copy in the
     Dockerfile; make sure `pip install` from git includes it too). Parse the
     `## [<version>] — <date>` section for the running version (reuse one small parser;
     unit-test it against the real CHANGELOG).
   - Store per user the last release they've seen (`users.last_seen_version`, nullable)
     with an Alembic migration `0003_...` (follow the existing migration style; the CI
     migration/model-drift check must pass: run `backup-ledger-server db check` the way
     CI does).
   - After login, on any page, if the build channel is `release` and the user's
     `last_seen_version` differs from the running version, show a "What's new in
     v<version>" dialog with that changelog section rendered as safe HTML (convert the
     limited Markdown in our changelog: headings, bullets, `code`, **bold**, links; escape
     everything else; no raw HTML passthrough) plus a link to the GitHub release. A
     "Got it" POST (CSRF-protected) sets `last_seen_version`. Also add a "Release notes"
     link in the badge/footer to view it any time (`/about` or `/release-notes` page showing
     the current version's section, channel and revision).
   - First login after setup on a fresh install: set `last_seen_version` to the current
     version at user creation so a new install doesn't pop up notes.
   - dev/main builds: no popup (their version doesn't change per build); the
     release-notes page shows `[Unreleased]` + the latest release section.
4. Tests: badge rendering per channel (release/main/dev, with and without revision),
   changelog parser (real file, missing version → graceful "no notes" message), popup
   shown once then dismissed, not shown for new users or dev builds, CSRF on dismiss,
   escaping (a `<script>` in a fixture changelog is escaped), migration up/down.
5. Docs: design §6 (UI) and the server data model if it lists columns; README server
   section one line; `CHANGELOG.md` `[Unreleased]` → Added; `docs/decisions.md` (channel
   build arg, per-user seen version, no-JS dialog).
6. Validate: `ruff check . && ruff format --check .`, `pytest -m "not integration"`,
   build the server image locally with `--build-arg CHANNEL=release --build-arg
   VERSION=0.1.0 --build-arg REVISION=$(git rev-parse HEAD)` and run
   `docker/server-smoke-test.sh` on it; check the CHANGELOG is present in the image.

## Conventions to honor

- Commit prefix `feat:`. No `Co-authored-by:`. Generic/public. No new server rights.

## When done

1. Copy this prompt into your worktree at `prompts/done/<same name>.md` with frontmatter
   set (`status: completed`, `completed: 2026-12-13`, `result:` one line).
2. Do **not** commit. Report: worktree path/branch, base commit, file list, test results,
   proposed one-line message, decisions, open questions.
