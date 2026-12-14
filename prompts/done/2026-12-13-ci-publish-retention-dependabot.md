---
name: 2026-12-13-ci-publish-retention-dependabot
status: completed        # pending | completed | failed
created: 2026-12-13
model: sonnet            # opus = research/planning, sonnet = coding
completed: 2026-12-13   # filled when the work is done
result: publish.yml, retention.yml, dependabot.yml added; placeholders and docs updated # one-line summary of the outcome
---

# Task: Add image publishing, registry retention and Dependabot (code-checkin-and-pr standard)

The required PR checks already exist in `.github/workflows/ci.yml` and `codeql.yml`.
Add the rest of what the `code-checkin-and-pr` standard requires: the image-publishing
matrix for **both** images, the registry-retention cleanup, and Dependabot.

## Before you start

- Read `standards.md`, `CLAUDE.md`, and the standard at
  `/home/manderse/projects/homelab-configs/standards/code-checkin-and-pr/README.md`
  ("Image publishing matrix", "Registry retention", "Adopting").
- **Reference implementation:**
  `/home/manderse/projects/service-tracker-dashboard/.github/{workflows/publish.yml,workflows/retention.yml,dependabot.yml}`.
  Adapt it; don't copy names that belong to that project. Read those files, don't edit
  them.
- Images: `ghcr.io/crzykidd/backup-ledger-agent` (`docker/agent.Dockerfile`) and
  `ghcr.io/crzykidd/backup-ledger-server` (`docker/server.Dockerfile`). Use one
  `VERSION` for both. A release publishes both or neither.
- **Ownership:** another agent is editing `ci.yml` and server files right now. Create
  only **new** files: `.github/workflows/publish.yml`,
  `.github/workflows/retention.yml` (or a cleanup job inside publish.yml, matching the
  reference) and `.github/dependabot.yml`. Use small `Edit`s on `standards.md`,
  `CHANGELOG.md` and `docs/decisions.md`. Don't touch `ci.yml`, `codeql.yml` or any
  code.

## Working tree check

Run `git status --porcelain`. Other agents' uncommitted files are expected; leave them.

## What to do

1. **`publish.yml`:**
   - Build and push both images with a matrix over `{agent, server}`. Triggers and tags
     follow the standard exactly:
     - push → `dev`: `:dev`, `:sha-<short>`
     - push → `main`: `:latest`, `:sha-<short>`
     - GitHub Release published (tag `v<semver>` on main): `:latest`, `:<semver>`,
       `:<major>` (bare, without `v`; e.g. `0.1.0` and `0`)
     - PRs: nothing (`ci.yml` already builds without pushing)
   - Use `docker/metadata-action`, `docker/build-push-action`, buildx and GHCR login
     with `GITHUB_TOKEN`. Grant only the permissions needed (`packages: write`,
     `contents: read`).
   - Pass the build arg for the version label from `VERSION`.
   - Build for `linux/amd64` and `linux/arm64` if the reference does and both
     Dockerfiles support it (PGDG and MariaDB packages exist for arm64 on bookworm).
     If unsure, amd64 only, and note it.
   - On release, fail if `VERSION` ≠ the tag without its `v`.
   - The smoke test runs before push (`docker/smoke-test.sh`,
     `docker/server-smoke-test.sh`), or note why not.
   - Name the workflow and jobs so `/release-cut` can find them. Then fill the `TBD`
     placeholders in `.claude/commands/release-prep.md` and `release-cut.md`:
     `<LOCAL_CHECKS>` = `ruff check .`, `ruff format --check .`, `pytest`;
     `<MAIN_CI_WORKFLOW>` = `CI`; `<PUBLISH_WORKFLOW>` = your publish workflow name.
     Keep those files otherwise unchanged.
2. **Retention:** after each successful publish, for **each** image:
   - keep the 30 newest `sha-*` versions
   - keep the 15 newest semver versions
   - never delete `latest`, `dev` or bare-major tags
   Follow the reference's approach (e.g. `actions/delete-package-versions` or the
   GitHub API script it uses).
3. **`dependabot.yml`:** weekly updates for `pip` (`/`, `pyproject.toml`),
   `github-actions` (`/`) and `docker` (`/docker`). Target branch `dev`, a small
   open-PR limit, and grouped minor/patch updates if the reference does that.
4. **Docs:**
   - `standards.md`: update the code-checkin row notes (publishing + retention +
     Dependabot now exist; branch protection on `main` is set by the maintainer in
     GitHub settings, listing the exact required check names: `Lint`, `Test`,
     `Config validation`, `Migration check`, `Compose validation`, `Image build`,
     `Analyze (python)`).
   - The release-prep-and-cut row: the placeholders are filled.
   - `CHANGELOG.md` `[Unreleased]` → `### Added`: image publishing for both images,
     retention, Dependabot.
   - `docs/decisions.md`: the platform choice and anything non-obvious.
5. **Validate:** parse every workflow YAML (Python `yaml.safe_load`), and run
   `actionlint` if it's available (or download it into
   `/tmp/claude-1000/s/953956858688/scratchpad/` and run it from there). Report the
   result.

## Conventions

- Pin actions at least to major versions, as `ci.yml` does.
- Don't use secrets beyond `GITHUB_TOKEN`.
- Commit prefix `chore:`; no `Co-authored-by:`.

## When done

1. Update this file's frontmatter and move it to `prompts/done/` with a plain `mv`.
2. **Don't commit.** Report back:
   - the files created or edited
   - the validation results
   - the exact branch-protection check list for the maintainer to set
   - your file list and a one-line `chore:` commit message
