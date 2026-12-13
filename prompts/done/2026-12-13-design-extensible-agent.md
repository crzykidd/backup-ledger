---
name: 2026-12-13-design-extensible-agent
status: completed        # pending | completed | failed
created: 2026-12-13
model: opus              # opus = research/planning, sonnet = coding
completed: 2026-12-13     # filled when the work is done
result: Design revised for primitives + recipes + command source, no skip-unchanged, slimmer server (no log_tail, no v1 accounts, operator-minted tokens), key helper; threat model, decisions, README, CHANGELOG updated
---

# Task: Revise the design for an extensible sidecar agent and a slimmer central server

The goal is one agent sidecar per service (Home Assistant, Forgejo, Gitea, Sonarr,
Radarr, …) and one central server that shows the status of every job and alerts on
failures. Revise the planning docs so the agent is extensible through **source
primitives**, **recipes** and a **`command` source**, and so the server is trimmed down
to what that goal needs. This is a docs-only planning change. No code.

## Before you start

- Read `CLAUDE.md`, `standards.md`, `docs/design.md`, `docs/threat-model.md`,
  `docs/decisions.md`, `docs/providers.md`, `README.md` and `CHANGELOG.md` in full.
- The project is in its **planning phase**. Don't add code, Dockerfiles, CI, recipe
  files or scripts. Only edit docs.
- **Generic and public:** no personal names, hostnames, domains, IPs or site paths. Use
  `example.com`, `backups-example-*` buckets and placeholder hosts.
- **The security model is the product.** None of the changes below give the agent read,
  list or delete rights, give the server read or delete rights, put the `age` identity
  where the agent or server runs, or make the agent prune. If you find that a change
  *would* do any of those, stop and report it instead of writing it in.
- Mark anything about app or provider behaviour that hasn't been tested as
  **Unverified** and add a prototype check for it. That includes *arr API endpoints,
  backup folder paths and default backup schedules. Don't state these as fact.

## Working tree check

Before making any edits, run `git status --porcelain` and cross-reference the files
this plan needs to modify (`docs/design.md`, `docs/decisions.md`,
`docs/threat-model.md`, `README.md`, `CHANGELOG.md`). If any of those files have
uncommitted changes, list them and ask the user before touching them. Surface unrelated
dirty files once as awareness; don't block. This file (the handoff prompt itself) is
exempt. It's expected to be modified by "When done" below.

## What to do

### 1. `docs/design.md`: agent extensibility (rewrite §4.2, add a new subsection)

Replace the source-types table with a three-layer model:

**a. Source primitives.** Code, kept small. Each primitive describes *how* data is
reached, not which app it belongs to:

| Primitive | Purpose | Examples it covers |
|---|---|---|
| `postgres` | `pg_dump` over the network as a read-only role (keep the current details: `pg_major`, the version check, `plain` as the default format) | Forgejo, Gitea, Immich, Paperless, *arr apps on Postgres |
| `mysql` | `mysqldump`/`mariadb-dump` over the network, read-only user, `--single-transaction` | Gitea and Nextcloud on MySQL/MariaDB |
| `sqlite` | online backup using the SQLite backup API from a mounted DB file | *arr apps (default DB), Gitea/Forgejo on SQLite, small apps |
| `files` | tar a read-only mounted tree (keep the current fields) | config folders, data dirs |
| `dir` | ship files the app already exports (keep the current fields) | HA backups, *arr scheduled backups |
| `http` | call an app API to trigger a backup (API key from env), wait for a stable file in a mounted folder, then ship it like `dir` | *arr `POST /api/v3/command {"name":"Backup"}` (**Unverified**) |
| `command` | run an operator-provided script mounted into the container; it writes into an output dir; on success the agent bundles that dir | anything the others don't cover |

Document the primitive interface as a design-level contract, not code:
`collect(staging_dir) -> files + meta` and `restore_steps(meta) -> text`. Primitives are
registered through a Python entry-point group so third-party packages can add sources
without forking. Keep the "Why no `docker exec`" paragraph.

**b. Recipes.** YAML presets shipped in the repo (planned path `recipes/<app>.yml`, plus
any helper scripts under `/usr/share/backup-ledger/scripts/` in the image). A recipe
expands into one or more sources with app-appropriate paths, excludes and settings, and
takes a small set of `params`. A job uses `recipe: <name>` plus `params`; any field the
recipe sets can be overridden in the job config. Supporting a new app means adding a
recipe and an example compose snippet, with no code change. CI validates every recipe
against the schema (note this for the build phase). Give example usage for Sonarr and
for Forgejo with Postgres. List the planned 0.1 recipes: `forgejo-postgres`,
`gitea-postgres`, `home-assistant`, `sonarr`, `radarr`. Mark their paths and behaviour
**Unverified** until the prototype checks pass.

**c. The `command` source.** A full subsection:

```yaml
sources:
  - name: export
    type: command
    run: /scripts/backup.sh         # mounted :ro from compose
    timeout: 30m
    env: [APP_API_KEY]              # the only env vars the script receives
    restore_notes: |                # printed by `restore` for this source
      Upload export/*.zip in the app's Settings → Backup → Restore.
```

- **Inputs the script gets:** `BL_OUTPUT_DIR` (an empty `staging/<source-name>/`),
  `BL_JOB`, `BL_RUN_ID`, and only the env vars listed in `env:`.
- **Success:** exit 0 **and** at least one file in `BL_OUTPUT_DIR`.
- **Failure:** a non-zero exit, a timeout (the whole process group is killed), or empty
  output. The run fails and nothing is uploaded; the last lines of stderr, after
  redaction, become the reported error. `optional: true` downgrades the failure to a
  warning, as for any source.
- **Guardrails:** a **scrubbed environment**. The script never sees storage keys, the
  report token or other sources' secrets. Make clear this is the most important
  guardrail. The script also runs as the agent's non-root user with a timeout, and the
  agent warns if the script file is writable.
- **Toolbox:** the script can use only what the image ships. Document a fixed toolbox:
  `sh`, `bash`, `curl`, `jq`, `sqlite3`, `pg_dump` (several majors), `mysqldump`, `tar`,
  `gzip`, `zstd`. To add tools, use `FROM backup-ledger-agent` and install them; that's
  the supported extension route.
- Rule of thumb for operators: use a built-in primitive if one fits, a recipe if one
  exists, and `command` for everything else.

Update the §4.10 config examples: show one recipe-based job (Sonarr), keep the full
Forgejo example (or express it as a recipe plus overrides), and add a `command` example
with its compose volume mount.

### 2. `docs/design.md`: remove skip-unchanged

Every scheduled run uploads; storage cost is negligible per §8. Remove the
skip-unchanged step, `max_skip_age`, the `skipped` status and the determinism caveat
from §4.1, §4.3, §4.10, §5.3 and §6.3. Keep `manifest.json` with per-file SHA-256 (it
proves integrity at restore) and keep `content_hash` in the object key only if it still
earns its place; otherwise use a short run id. State your choice in decisions.md. Drop
prototype check 5 (pg_dump determinism). Simplify §6.3 verification rule 3 to: the
newest object in a tier is younger than the tier's expected interval plus grace, where
`run` = the schedule interval and `weekly` = 8 days. Note explicitly that the week's
first upload goes to the weekly bucket. Decide and document whether it **also** goes
to the run bucket so the run tier has no daily gap. Recommend the simplest option that
keeps verification simple.

### 3. `docs/design.md`: slimmer central server

- Reports stay; they're the central status feed. Trim the payload: **drop `log_tail`**.
  Keep a short redacted `error` string. Keep sizes, tier, object key and next run time.
  Collapse §6.8 into a short "error-string redaction" note on the agent: literal secret
  values, URL userinfo, bearer tokens, `AGE-SECRET-KEY-`, PEM, `KEY=`-style pairs. This
  also applies to `command` stderr.
- **Jobs self-register** on their first valid report. Rework token issuance so it fits
  the key helper below. A sensible option: the helper mints the report token and the
  operator adds only its hash to the server, or the server accepts tokens it was given
  in a config file. Pick one, explain it, and keep "token bound to one job".
- **Defer local user accounts.** v1 has no users, sessions, Argon2, CSRF or roles. The UI
  is read-only and meant to sit behind the reverse proxy's forward-auth (or on the LAN),
  and that's documented clearly. Admin actions (rotate token, override schedule) move to
  a config file or CLI in v1. Move accounts and OIDC to "Later". Update §6.1, §6.2, the
  §6.7 schema sketch (drop `users`/`sessions`) and decision 6.
- Keep: bucket checks with list-only keys, tamper signals, missed-run detection, the
  jobs page, per-job and overall health endpoints, webhook/ntfy alerts.
- Keep the API revision window, but simplify the outbox where you can. Keep "a backup
  never fails because the server is down".

### 4. `docs/design.md`: key-provisioning helper

One sidecar per service means one write key per job per tier. Add an operator-side CLI
(name it something like `backup-ledger keys create --job <job>`). It runs **only on the
operator's workstation** using the admin key, and is never deployed with the agent or
server. It creates the prefix-restricted write keys for each tier and a report token,
then prints an `.env` block for the sidecar. Plan it for B2 first; other providers
follow the recipes in `providers.md`. Call out that the admin key is offline and never
stored where the agent or server runs.

### 5. `docs/design.md`: open decisions, prototype checks, phases

- Update §9. Mark these new or changed defaults **Proposed — to confirm**: recipes as
  the extension mechanism, the `command` source and its contract, no skip-unchanged, no
  `log_tail`, auth deferred to forward-auth, the token issuance model, run-tier gap
  handling. Remove decisions this change makes moot.
- Update §10 prototype checks: add the *arr API backup trigger and backup folder path in
  a container install; the *arr SQLite DB backed up from a read-only mount (merge this
  with the existing SQLite check); `mysqldump` with a read-only user. Drop the pg_dump
  determinism check.
- New phases:
  - **0.1** agent: `postgres`, `sqlite`, `files`, `dir`, `command`; recipe loading and
    the 0.1 recipes; run/weekly tiers; local keep-N; `/healthz` + `/status`; scheduler +
    `run --once`; report outbox.
  - **0.2** server: reports, self-registering jobs, bucket checks, missed-run
    detection, jobs/job/run pages, health endpoints, webhook + ntfy alerts.
  - **0.3** `http` and `mysql` sources, `restore` (+ `--local`), the key helper, the
    `long` tier, the optional `local_dir` destination, restore-test tracking.
  - **Later** local accounts then OIDC, PVE/PBS webhooks, more provider recipes,
    size-anomaly checks.
- Update the §2 architecture diagram and §3 repo layout: add `recipes/`, and a
  `sources/` registry under `agent/`.

### 6. `docs/threat-model.md`

Add the `command` source: it runs inside the agent container with the agent's mounts
and network but **without** its storage keys or report token (scrubbed env). A malicious
or buggy script can produce bad backup content, which counts as a residual risk on the
same footing as a compromised app. Add the key helper to the operator responsibilities
(the admin key stays offline). Note the reduced server attack surface (no accounts in
v1) and that forward-auth or the LAN boundary is now the server's access control.

### 7. `docs/decisions.md`

Add entries dated 2026-12-13 (newest at top, matching the existing format: **What**,
**Why**, **Rejected**) for:
- Extensibility via primitives + recipes + entry points (rejected: one source type per
  app in code; shell hooks around built-in sources).
- The `command` source, a reversal of the earlier "no shell hooks" stance (rejected:
  passing the full agent env to scripts; running scripts in other containers).
- Dropping skip-unchanged (rejected: content-hash skip, which costs complexity for
  trivial savings).
- Slimmer server: no `log_tail`, no local accounts in v1, self-registering jobs.
- The key-provisioning helper.
- Any choice you made in step 2 or 3 (object key naming, run-tier gap, token
  issuance).

### 8. `README.md` and `CHANGELOG.md`

- Bring any design summary in `README.md` in line with the above.
- Add an `[Unreleased]` → `### Changed` entry to `CHANGELOG.md`, for example: "Design:
  extensible agent (source primitives, recipes, `command` source), skip-unchanged
  removed, server slimmed (no `log_tail`, accounts deferred), key-provisioning helper
  planned."

### 9. Consistency pass

Re-read all edited docs end to end. Check the contents links and section numbers, and
make sure no section still mentions `skipped`, `max_skip_age`, `log_tail`, local
accounts in v1, or a phase number that has moved.

## Conventions to honor

- Plain, direct prose matching the existing docs; tables where they already are.
- Keep the **Proposed — to confirm** and **Unverified** markers.
- No personal or site-specific details.
- Commit prefix `docs:`; no `Co-authored-by:`; branch `dev`.

## When done

1. Update this file's frontmatter: set `status` (completed/failed), `completed` (the
   date), and `result` (one line).
2. `git mv` this file into `prompts/done/` (on success) or `prompts/failed/` (on
   failure). Create the subdir if it doesn't exist yet.
3. Record any non-obvious decisions in the project's `docs/decisions.md`.
4. Hand off ONE commit covering this prompt file, the files this session modified, and
   the prompt move (the prompt is **not** pre-committed — it bundles in here). Present
   the file list and a one-line message summarising the changes.
   - **If you are a spawned agent:** do **not** commit. Prepare the working tree, then
     report the file list + proposed message back to the orchestrating session, which
     surfaces the `y/n` to the user.
   - **If you are running directly (manual fallback):** ask the user
     `commit these as "<message>"? (y/n)` yourself. On `y`, stage those specific paths
     and commit on the current branch.
   Either way: never `git add -A`, never push, never auto-commit. By default the message
   is a plain one-liner and the branch is whatever the session is on. **Only if** the
   project also adopts `code-checkin-and-pr` do its branch rules (`dev`, never `main`)
   and commit-prefix conventions (`feat:` / `fix:` / `chore:` / `docs:`, no
   `Co-authored-by:`) apply on top.
