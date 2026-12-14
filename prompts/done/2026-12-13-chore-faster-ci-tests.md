---
name: 2026-12-13-chore-faster-ci-tests
status: completed
created: 2026-12-13
model: sonnet
completed: 2026-12-13
result: Test job split (unit, xdist) + parallel Integration job; shared DB containers; e2e prebuilt gha-cached images
---

# Task: cut CI wall time for the Test job

The CI `Test` job takes ~3m40s (pytest 174s: ~40s unit, the rest Docker integration/e2e);
every other job is under 1.5 min. The maintainer finds it too slow. Make it fast without
dropping coverage.

## Measured (local, warm Docker cache)

- `tests/test_check_integration.py` mysql:8 19.5s, mariadb:11 16s; `tests/sources/test_mysql.py`
  mysql:8 13.7s, mariadb:11 9.1s; postgres check 7.4s + source 3.7s: each test starts its
  own DB container, so mysql/mariadb/postgres each cold-start twice.
- `tests/e2e/test_{agent,server}_e2e.py` run `docker build` of both images (lines ~134/136)
  with no cache in CI; on a cold runner that's most of the integration time.
- Unit tests: 581 in ~38s serial; slowest is a 3s command-timeout test.

## Before you start

- Read `CLAUDE.md`, `standards.md`, `.github/workflows/ci.yml`, `pyproject.toml` (pytest
  config/markers), `tests/conftest.py`, the integration tests above and `tests/e2e/`.
- You run in a **git worktree**. First `git log --oneline -1`; it must be the current `dev`
  tip (`git log --oneline -1 dev`). If not, `git merge --ff-only dev` while clean. Work
  only in the worktree; this prompt lives at
  `/home/manderse/projects/backup-ledger/prompts/2026-12-13-chore-faster-ci-tests.md` in
  the main checkout, which you must not edit.

## What to do

1. **Split the job.** Keep a job named exactly `Test` (it's a required status check on
   `main`) running the non-integration tests (`pytest -m "not integration"`), and add a job
   named `Integration` running `pytest -m integration`, in parallel. Use pip caching
   (`actions/setup-python` `cache: pip`). Consider `pytest-xdist` (`-n auto`) for the unit
   job only if the suite is xdist-safe (no shared ports/paths); add it to the `dev` extra
   if used; verify locally with `-n auto` several times. Don't use xdist for integration.
2. **Share DB containers.** Session- (or module-) scoped fixtures, in a shared conftest,
   that start one container per DB image (postgres:17, mysql:8, mariadb:11) and are used by
   both the source integration tests and the `check` integration tests. Each test gets its
   own database/role inside it so tests stay independent. Keep skip-if-no-Docker behaviour.
3. **Cache the e2e image builds.** In the `Integration` job, build both images with
   `docker/setup-buildx-action` + `docker/build-push-action` (`load: true`,
   `cache-from/to: type=gha` with a per-image scope), tagging them with fixed local tags,
   and let the e2e tests use a pre-built image via env vars (e.g. `BL_E2E_AGENT_IMAGE`,
   `BL_E2E_SERVER_IMAGE`; if set, skip `docker build`; locally they still build). Pin
   actions by major like the existing workflows. Check whether the existing `Image build`
   job can share the same gha cache scope so both benefit.
4. Measure before/after locally (`pytest --durations=15`) and report expected CI times.
5. `CHANGELOG.md` `[Unreleased]` only if operator-visible (probably not: CI-only → skip or
   one line under Changed if you add a dev dependency). README Development section: mention
   `BL_E2E_*_IMAGE` if added.
6. Validate: `ruff check . && ruff format --check .`, `pytest -m "not integration"`,
   `pytest -m integration` (Docker is available), actionlint if available
   (`pip install actionlint-py` into a scratch venv outside the repo is fine).

## Conventions to honor

- Commit prefix `chore:`. No `Co-authored-by:`. Don't remove or skip any test.

## When done

1. Copy this prompt into your worktree at `prompts/done/<same name>.md` with frontmatter
   set (`status: completed`, `completed: 2026-12-13`, `result:` one line).
2. Do **not** commit. Report: worktree path/branch, base commit, file list, before/after
   timings, the new job names (so the orchestrator can add `Integration` to the required
   checks on `main`), proposed one-line message, open questions.
