# backup-ledger — Claude Code Instructions

Off-site backups that stay safe when the backed-up host is compromised: an **agent**
image that collects, `age`-encrypts and uploads with a write-only S3 key, and a
**server** image that verifies with list-only keys, tracks runs and alerts. One repo,
one Python package, two images (`ghcr.io/crzykidd/backup-ledger-agent`,
`ghcr.io/crzykidd/backup-ledger-server`), one `VERSION`. MIT.

## Project rules

- **Planning phase: no application code until the design is approved.** The design in
  [`docs/design.md`](docs/design.md) is under review. Don't add code, Dockerfiles or CI
  until a build handoff prompt for that phase exists in `prompts/`.
- **Generic and public.** No personal names, hostnames, domains, IPs or site-specific
  paths in code, defaults, examples or docs. Examples use `example.com`, `backups-*`
  bucket names and placeholder hosts. Site-specific deployment lives in the operator's
  own infrastructure repos, not here. The design docs may say "the author's homelab".
- **The security model is the product.** Any change that gives the agent read, list or
  delete rights, gives the server read or delete rights, stores the `age` identity
  anywhere the agent or server runs, or makes the agent prune, is a design change: stop,
  record it in `docs/decisions.md` and ask. See [`docs/threat-model.md`](docs/threat-model.md).
- **No Docker socket and no `docker exec`** in the agent, ever.
- **A backup must never fail because the server is down.** Reports are best-effort,
  queued and retried.
- **Verify provider behaviour, don't assume it.** Anything in `docs/providers.md` or the
  design marked *unverified* stays flagged **pending** until its prototype check (or
  real-world use, e.g. `keycheck` output) confirms it. Pending checks are tracked and
  surfaced, but they don't block backups or releases (maintainer decision 2026-12-13).
  Never remove an *unverified* marker without recording the evidence in
  `docs/decisions.md`.
- Stack (confirmed 2026-12-13): Python 3.12+, pydantic v2, `boto3`, the `age` binary,
  `croniter`, hatchling, ruff, pytest; Debian-slim image with PGDG `pg_dump` 15-17 and a
  MariaDB client.
  `VERSION` holds the bare semver for both images. `CHANGELOG.md` follows Keep a
  Changelog; every operator-visible change gets an `[Unreleased]` entry in the same
  commit. Non-obvious calls go in `docs/decisions.md`, newest at top.
- Layout (see design §3): `backup_ledger/{common,agent,agent/sources,ops,server}/`
  (`server/` arrives in 0.2), `recipes/`, `docker/agent.Dockerfile`,
  `docker/server.Dockerfile`, `examples/`, `tests/`, `docs/`.

## Standards

This project adopts crzynet engineering standards from `homelab-configs`.
**Read [`standards.md`](standards.md) at session start** whenever the work
could touch anything a standard governs (branching, commits, CI, releases,
handoff prompts). It lists each adopted standard with its pinned version.

<!--
Source: standards/handoff-prompt-workflow @ v2.0.0 (crzynet/homelab-configs).
Paste the section below verbatim into the adopting project's CLAUDE.md.
The full standard (the plan→decide→execute→document principle, model selection,
TEMPLATE, adoption checklist) lives at:
https://gitea.crzynet.com/crzynet/homelab-configs/src/branch/main/standards/handoff-prompt-workflow/README.md
-->

## Handoff prompts (operational rules)

This project adopts the `handoff-prompt-workflow` standard. The full why-and-how lives at
the source above; the rules below are the per-session do/don'ts an agent must honor by
default:

- **Edit-size threshold — decide by how much you'll change:**
  - A genuinely small change — roughly **one or two files and a few lines** (a typo, one
    config value, a one-line fix) — do it **in-session**, no prompt.
  - **Anything bigger requires a handoff prompt** — more than ~2 files, a multi-step
    change, a new feature, or any edit large enough that a fresh context would run it
    more cleanly. **When in doubt, write the prompt.**
- **A handoff prompt is a file in `prompts/`** — one per task, from `prompts/TEMPLATE.md`,
  with frontmatter (`name`, `status`, `created`, `model`, `completed`, `result`). Set
  `model:` from the task type: **Opus** for research/planning, **Sonnet** for coding;
  mixed defaults to Opus.
- **Execute the prompt by spawning a subagent — don't hand the user a command.** Spawn an
  agent on the prompt's `model:`, let it run the prompt end-to-end, and **report the
  outcome back**. The agent gets a fresh context; you stay in the loop.
  - **Manual fallback only on explicit request.** If the user says e.g. "use manual
    prompts for this," give them
    `claude --model <model> "Read prompts/<file>.md and execute it as your task."`
    instead of spawning.
- **Check the working tree before editing.** Run `git status --porcelain`, cross-reference
  the files the plan touches; if any have uncommitted changes, list them and ask before
  touching. Surface unrelated dirty files once; they don't block.
- **The prompt self-updates and moves when done.** The executing agent sets its
  frontmatter (`status`/`completed`/`result`) and `git mv`s the file into `prompts/done/`
  (success) or `prompts/failed/` (failure).
- **One commit at the end; the prompt bundles in.** The prompt file is **not** committed
  up front — it lands in the single end commit alongside the work and the prompt move.
  Propose ONE commit (files list + one-line message), ask `y/n`, stage only those specific
  paths. **Never `git add -A`, never auto-commit, never push.** A spawned agent prepares
  the tree and reports the proposed commit back; the orchestrating session surfaces the
  `y/n`.
- **Record non-obvious decisions** (approach changes, rejected alternatives, workarounds)
  in `docs/decisions.md`, newest at top.

If you're unsure whether an action would violate one of the above, stop and ask before
acting.

<!--
Source: standards/code-checkin-and-pr @ v1.2.0 (crzynet/homelab-configs).
Paste the section below verbatim into the adopting project's CLAUDE.md.
The full standard (publishing matrix, retention, CI check definitions) lives at:
https://gitea.crzynet.com/crzynet/homelab-configs/src/branch/main/standards/code-checkin-and-pr/README.md
-->

## Code check-in (operational rules)

This project adopts the `code-checkin-and-pr` standard. The full why-and-how lives at
the source above; the rules below are the per-session do/don'ts a coding agent must
honor by default:

- **Never push directly to `main`.** `main` is protected. All changes land via a pull
  request from `dev` → `main`, and only when every required check is green.
- **Day-to-day work happens on `dev`** (or a short-lived branch off `dev`). Push to
  `dev` freely.
- **Commit message prefixes are required** — Conventional-Commits style:
  - `feat:` — new user-facing feature
  - `fix:` — bug fix
  - `chore:` — config, tooling, dependencies, maintenance
  - `docs:` — documentation-only changes
- **Do not add `Co-authored-by:` trailers** unless the user explicitly asks.
- **Doc updates ship in the same commit as the code they describe** — never as a
  follow-up commit.
- **Never bypass hooks** (no `--no-verify`, `--no-gpg-sign`, etc.) unless the user
  explicitly asks. If a hook fails, fix the underlying issue.
- **Stable releases are tagged from `main` only.** Don't tag from `dev`.

If you're unsure whether an action would violate one of the above, stop and ask before
acting.

<!--
Source: standards/release-prep-and-cut @ v1.1.0 (crzynet/homelab-configs).
Paste the section below verbatim into the adopting project's CLAUDE.md.
The full standard (two-phase prep/cut workflow, archive trigger, validation
steps, adoption checklist) lives at:
https://gitea.crzynet.com/crzynet/homelab-configs/src/branch/main/standards/release-prep-and-cut/README.md
-->

## Release process (operational rules)

This project adopts the `release-prep-and-cut` standard. The full why-and-how
lives at the source above; the rules below are the per-session do/don'ts a
coding agent must honor by default:

- **The version is stored BARE in the source-of-truth file** — no `v` prefix
  anywhere in code. The `v` prefix is added in exactly one place: the git tag
  and matching GitHub release name. Don't add it to README badges, CHANGELOG
  headers, in-code image tags, or anywhere else.
- **`CHANGELOG.md` is the single source of truth for release notes.** The PR
  description (set by `/release-prep`) and the GitHub release body (set by
  `/release-cut`) reuse the **same section verbatim**. Never author release
  notes twice.
- **One commit per release prep.** Version bump + changelog roll + every doc
  sync ship in a single `chore(release): prepare v<version>` commit. No
  `Co-authored-by:` trailers.
- **Never re-tag.** If `v<version>` already exists as a local tag, a remote
  tag, or a GitHub release, STOP. Never delete-and-recreate; never `--force`.
  Pick the next version instead.
- **`/release-cut` only after the PR has merged and CI is green.** The
  publish-to-`main` workflow must have already pushed `:latest` images to the
  registry before `/release-cut` runs. If you cannot confirm both — STOP and
  tell the user to wait.
- **The release tag is the only thing the cut command writes to `main`.** Both
  the prep commit and any follow-up docs commit land on `dev` and reach `main`
  only via PR. Never push directly to `main` as part of a release.

If you're unsure whether an action would violate one of the above, stop and
ask before acting.
