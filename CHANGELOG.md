# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.1] — 2026-12-24

**Upgrade notes:**

- **Back up the server's data first** (`/data`). Migrations `0003` and `0004` run on start,
  and the 0.1.0 image won't start on a database at `0004`, so a rollback means
  restoring that backup.
- **Set the lifecycle hide age on every bucket:** `lifecycle_hide_after` in `server.yml`, matching its real
  lifecycle rule (for shared buckets, the per-job override must match the value the
  provider actually applies). Unset, hide markers are still reported as tamper. Set too
  short, a hide inside that window is accepted without an alert.
- **Size anomalies no longer fail health checks.** `/health` stays 200; they send one low-priority alert (kind
  `warning`, ntfy priority `low`, no reminders), and a second anomaly doesn't alert
  while one is active. If you only watch `/health`, route warnings somewhere you'll see
  them. Webhook receivers get the new `kind: "warning"`.

### Fixed

- Server: a size anomaly is now a **warning**, not tamper, and no longer goes red on
  steady growth (issue #15). The newest object in a tier is compared to the **largest**
  of the previous 10 (was: their median), so a ramp of legitimate growth stays quiet
  while a sudden spike still fires; a new **shrink** check flags an object below 1/3 of
  the recent median (a host emptied before backup). Only the current version of each key
  counts. Warnings keep `/health/jobs/<job>` at 200 and runs `verified`, show as a
  *size warning* tag on the Jobs page and a **Warnings** list on the job page, and alert
  once as kind `warning` (ntfy priority `low`, no reminders, a recovery when cleared).
  New `server.yml` keys: `defaults.size_anomaly_factor` (default `3`) and
  `jobs.<job>.size_anomaly_factor` (a number above 1, or `off`).

- Server: hide markers placed by the bucket's own lifecycle rule are no longer reported as
  `tamper: hide marker`, which turned every job permanently red once its finest tier
  passed its lifecycle age (issue #14). New optional `server.yml` field
  `buckets[].lifecycle_hide_after` (set it to the bucket's lifecycle hide age: `3d`,
  `30d`, `180d`, `2557d` for the documented ladder), `buckets[].lifecycle_slack`
  (default `2d`) and, for a per-prefix rule in a shared bucket,
  `jobs.<job>.lifecycle_hide_after.<tier>`. A marker that lands within
  `[hide_after - 1h, hide_after + slack]` of the hidden object's upload counts as an
  expected **lifecycle hide** (shown per verification on the job page, migration `0004`
  adds `verifications.lifecycle_hides`); anything earlier, later or unmatched still
  alerts, and hiding the latest claimed object still reports `object hidden`. Unset keeps
  the old behaviour. A hide age at or below `max_upload_age_limit` logs a warning on
  start. **Acknowledge hide markers** now acknowledges only the markers listed as
  findings.

### Added

- Server UI: a version badge top right on every page. Release builds show `v0.1.0`
  linked to the GitHub release; `:dev` and `main` builds show `0.1.0 · dev · 1a2b3c4` in
  amber, linked to the commit. The images take a `CHANNEL` build arg (`BL_BUILD_CHANNEL`,
  set by the publish workflow to `release`, `main` or `dev`). Logged-out pages show only
  the version and channel.
- Server UI: after an upgrade to a new release, each user sees that release's notes
  (from the bundled `CHANGELOG.md`) once, with a **Got it** button, and **Release notes**
  in the footer shows them any time. New users and dev/main builds see no popup. Adds
  `users.last_seen_version` (migration `0003`, applied on start).

## [0.1.0] — 2026-12-13

### Added

- Komodo Core support (issue #10): `dir` sources get `select_type: dir` (folder mode:
  the candidates are subdirectories of `path`, shipped whole under
  `sources/<name>/<folder>/`, empty subdirectories included), `complete_marker` (a folder
  counts once that file exists in it; `min_age` and `new_since_last` use the marker's
  mtime) and `max_age` (fail with "the app's own backup has not run" when nothing eligible
  is newer; also works for files). `backup-ledger-agent check` reports the folder it would
  pick, the marker, the age against `max_age` and unreadable files. New `komodo` recipe
  (unverified, prototype check 14) and `examples/komodo` (root sidecar, read-only mounts,
  schedule `30 5 * * *`).
- Both images log the version and git revision on start (`backup-ledger agent 0.0.0 (rev
  1a2b3c4d5e6f): job=...`, `backup-ledger server ... starting`; also `agent run --once`),
  and `version` / `--version` on both CLIs and the agent's `/status` show it. The images
  take a `REVISION` build arg (set by CI and the publish workflow to the commit SHA),
  expose it as `BL_BUILD_REVISION` and the `org.opencontainers.image.revision` label, so
  `:dev` builds that are all `0.0.0` can be told apart. Reports keep the bare semver.
- `files` source `extra_exclude` (appended to `exclude`; use it in a recipe `overrides:`
  to add an exclude without restating the recipe's list) and `allow_unreadable`;
  `config show` prints the merged `exclude`.
- `run --once` and `serve` check at startup that the state dir is writable and exit 1
  naming the agent's uid/gid otherwise.
- Docs: bind-mount `/state` ownership, running the `files` sidecar as the app's uid, and
  that the health endpoint needs no published port (README, design §4, example composes).
- `backup-ledger-agent check [--source NAME]`: a read-only preflight for every source
  (design §4.12). Postgres and MySQL/MariaDB sources connect with the configured role,
  compare the dump client's version with the server's and prove dump-level access;
  SQLite sources open read-only and pass `quick_check`; `files` and `dir` sources walk
  the tree with the source's exclude logic and list every file the agent's uid can't
  read; `command` sources check the script exists and is executable. Exit `0` all OK, `3`
  warnings only, `1` any failure. Writes nothing.
- README install section (image tags, prerequisites, pip install from git) and an
  examples table; example compose files take the image tag from `BL_TAG`.
- Image publishing (`Publish images` workflow) for both `backup-ledger-agent` and
  `backup-ledger-server` to GHCR: `:dev` and `:sha-<short>` from `dev`, `:latest` and
  `:sha-<short>` from `main`, and `:latest`, `:<semver>`, `:<major>` on a release. The
  smoke test runs before push and a release fails if `VERSION` differs from the tag.
- GHCR retention (`Registry retention` workflow): per image, keeps the 30 newest `sha-*`
  and 15 newest semver versions, never `latest`, `dev` or a bare major.
- Dependabot weekly updates for pip, Docker and GitHub Actions, targeting `dev`.
- Server status pages, verification, health and alerts: a background worker lists each
  tier's bucket with the list-only key (every `verify_interval` and shortly after each
  report), verifies reports against the listing, tracks missed runs every minute and
  prunes history nightly. Pages for jobs, job and run detail (collapsed `unchanged`
  history, findings, verification history), buckets and alerts; admins can acknowledge
  hide markers and send a test alert. `GET /health` and `GET /health/jobs/<job>` return
  plain-text `200 ok` or `503 <reason>`, optionally behind `BL_HEALTH_TOKEN`. Alerts go
  to ntfy and signed webhooks (`X-Backup-Ledger-Signature` is HMAC-SHA256 over
  `"<timestamp>.<body>"` with the timestamp in `X-Backup-Ledger-Timestamp`) with one
  alert, daily reminders and one recovery per job and kind; `backup-ledger-server
  alerts test` sends a test alert. A new migration adds the alert state, known marker
  and finding tables.
- Server core (`backup-ledger-server`, image `backup-ledger-server`): Flask app, SQLite
  (WAL) with Alembic migrations run on start, `server.yml` settings (`*_env` names
  only; an `age` identity in config or env is refused).
- Server local accounts: one-time first-run setup token in `/data/setup-token` (or
  `BL_ADMIN_USER` + `BL_ADMIN_PASSWORD_FILE`), Argon2id passwords with a length and
  common-password policy, login rate limiting per username and IP with doubling
  lockouts, server-side `__Host-` sessions (12 h idle, 7 days absolute), CSRF + Origin
  checks, strict security headers, `admin`/`viewer` roles with last-admin protection,
  and an audit log.
- Report API: `GET /api/v1/meta`, `POST /api/v1/reports` (bearer token bound to one
  job; idempotent `201`/`200`/`409`, `426` for an unsupported `api_revision`, 256 KiB
  limit, error strings re-redacted), `/healthz`, and `/health` stubs behind the optional
  `BL_HEALTH_TOKEN`.
- Jobs and report tokens: **New job** / **Rotate token** / **Disable** / **Delete** in
  the UI, `token new|revoke`, `user create|reset-password`, `db upgrade|check` and
  `serve` (waitress) in the CLI. Tokens are shown once; only SHA-256 hashes are stored.
- `examples/server` (compose, `server.yml`, `.env.example`); CI Migration check and a
  server image build + smoke test.
- Source primitives `postgres`, `mysql`, `sqlite`, `files`, `dir` and `command`, with
  the optional `commit` hook so `dir` `new_since_last` only advances after a successful
  upload.
- Run pipeline: manifest and `content_hash`, skip-unchanged with the tier ladder,
  `tar` + `zstd` + `age` bundle, S3 upload with a write-only key (single and multipart),
  local keep-N, report outbox with retries.
- `serve` (scheduler with jitter and overlap recording, `/healthz` and `/status`, PID 1
  signal handling and reaping), `run --once`, `healthcheck` and `keycheck` (checks that
  each tier's key is write-only). State directory via `BL_STATE_DIR`.
- Docker end-to-end test (`tests/e2e`, marker `integration`): Postgres, MinIO with
  versioning and a put-only key, three runs, and the manual restore procedure.
- Agent package skeleton (`backup_ledger`, hatchling, `VERSION` as the single version
  source) and the `backup-ledger-agent` CLI: `config validate`, `config show`, `version`.
- Agent config schema (pydantic) with duration and size units, secret rules (`*_env`
  fields take names only; an `age` identity in the config file or environment is
  refused), `BL_` env overrides, and recipe expansion (`params`, `overrides`, extra
  sources).
- Forgejo recipes `forgejo-postgres` and `forgejo-mysql` (paths unverified until
  prototype check #8) and examples for both plus a `command` source.
- Agent image (`docker/agent.Dockerfile`): Debian-slim, `age`, `zstd`, `sqlite3`,
  MariaDB client, PGDG `pg_dump` 15-17, non-root user, agent as PID 1.
- CI: lint, tests, config validation, compose validation, image build with smoke test,
  CodeQL.
- Planning docs: design (`docs/design.md`), threat model (`docs/threat-model.md`),
  provider recipes (`docs/providers.md`) and the decision log (`docs/decisions.md`).

### Changed

- A `files` source now fails the run when it cannot read a file or directory (the error
  names the count and the first few relative paths and hints at `user:` and
  `allow_unreadable`), instead of warning on a successful run. Expected exceptions go in
  the new `allow_unreadable` globs.
- The `forgejo-postgres` and `forgejo-mysql` recipes exclude `ssh/**` (root-owned SSH host
  keys); a restore regenerates them and clients see a new fingerprint. The restore notes
  cover this and rebuilding `git/.ssh/authorized_keys`.
- Forgejo example composes run the `files` sidecar as `user: "1000:1000"` with a
  host-bind `./backup-state` for `/state`.
- Design: the server has local logins in v1 (decision 6 reversed; forward-auth is no
  longer the access control), and report tokens are minted by an admin in the UI or
  CLI with only the hash in the database (decision 11); `server.yml` `jobs:` entries are
  optional overrides and a `token_sha256` there is now an error. Report `overlaps` is a
  count. Threat model: login, setup race, stolen session and stolen admin positions.
- Design: extensible agent (source primitives, recipes, `command` source), server
  slimmed (no `log_tail`, accounts deferred behind forward-auth, self-registering jobs,
  operator-minted report tokens), key-provisioning helper planned.
- Design: skip-unchanged reinstated with server-side verification of unchanged runs and a
  `stale` state; tier ladder (`frequent`/`daily`/`weekly`/`long`, `run` renamed `daily`)
  for sub-daily schedules; interval-scaled jitter and grace, overlap reporting, hourly as
  the finest supported schedule; one sidecar = one job = one schedule.
- Design: defaults confirmed (server auth and report-token issuance deferred to 0.2);
  0.1 scope set: Forgejo on Postgres and MySQL/MariaDB (`forgejo-postgres`,
  `forgejo-mysql`), `mysql` source moved into 0.1, other app recipes deferred to later
  minor releases, a manual restore procedure until the 0.3 `restore` command, and the
  0.1 build running in parallel with the prototype checks behind explicit gates.

### Fixed

- Empty directories are now kept in bundles (`files` and `command` sources): they go
  into the tar with their mode and mtime and are listed in the manifest as
  `sources[].empty_dirs`. A restored bare git repository whose refs live only in
  `packed-refs` (empty `refs/heads` / `refs/tags`) was "not a git repository". Bundles
  from older agents lack them: run `mkdir -p refs/heads refs/tags` in each restored
  `*.git`. `content_hash` is unchanged for trees without empty directories.
- Forgejo recipes (`forgejo-postgres`, `forgejo-mysql`) excluded `log/**`, `queues/**`,
  `indexers/**` and `tmp/**` at the data dir root, where Forgejo does not keep them; they
  now exclude `gitea/log/**`, `gitea/queues/**`, `gitea/indexers/**` and `gitea/tmp/**`.
  Overrides that restated the old list need the same change.
- Server behind a reverse proxy: waitress no longer strips `X-Forwarded-For` /
  `X-Forwarded-Proto` before the app's trusted-proxy check (`BL_TRUSTED_PROXIES`), so
  login lockouts and audit entries use the real client IP and HSTS is sent over HTTPS.
