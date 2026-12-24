# backup-ledger

![version](https://img.shields.io/badge/version-0.1.1-blue) ![status](https://img.shields.io/badge/status-early%20%E2%80%94%20use%20with%20caution-orange) ![license](https://img.shields.io/badge/license-MIT-green)

Off-site backups for self-hosted services that **stay safe when the backed-up host is
compromised**, plus a small server that tells you whether they actually happened.

> **Very early: use with caution.** 0.1.x is the first release series and has had one real
> deployment. Config and report formats may change before 1.0. Several provider and app
> behaviours are still *pending* prototype checks (B2 write-only keys, object lock and
> lifecycle rules, the Forgejo and Komodo restores; see [design §10](docs/design.md)).
> Keep your existing backups running alongside it and test a restore before relying on
> it. `keycheck` and `check` output from real deployments counts as evidence.

## The security model in one screen

| Who | Holds | Can | Cannot |
|---|---|---|---|
| **Agent** (on the backed-up host) | an `age` **public** key, a **write-only** storage key, a report token | collect, encrypt, **add** new objects | read, list, delete or overwrite past backups; decrypt anything |
| **Storage bucket** | ciphertext only, with **default object lock** and **lifecycle rules** | keep each object for its lock period, then prune it | be pruned early by the agent or the server |
| **Server** | **list-only** storage keys, report-token hashes, local user accounts | verify that the newest object exists, detect missed runs, alert, mint report tokens | read, decrypt or delete backups |
| **You** | the `age` **identity** (private key), an admin key (used by the key helper on your workstation) and a restore key, kept offline | restore, mint keys | — |

Put plainly: **the agent can only add, the server can only list, only you can decrypt.**
A compromised host can stop backing up (the server notices) but can't erase or read
what was already shipped. Pruning is done by the storage provider's lifecycle rules,
never by anything running in your lab.

## Components

One repo, one Python package, **two images** on the same version:

- **agent** — `ghcr.io/crzykidd/backup-ledger-agent`. One sidecar per service. Collects
  through a few **source primitives** (`postgres` and `mysql` dumps over the network,
  `sqlite` via the backup API, `files` from a read-only mount, `dir` for files an app
  already produced, and later `http` to trigger an app's own backup), **recipes** that
  turn those into one-line presets per app (the first supported app is **Forgejo**, on
  Postgres and on MySQL/MariaDB; Gitea, Home Assistant, Sonarr, Radarr and others are
  planned as later recipe-only additions), and
  a **`command` source** for anything else: an operator script run with a scrubbed
  environment that never sees the storage keys. Bundles everything with a
  `manifest.json`, encrypts with `age`, uploads with a plain S3 `PutObject` when the
  content changed or a tier is due (skip-unchanged, with a forced upload at least daily),
  and reports. A tier ladder (`frequent` / `daily` / `weekly` / `long`, one locked
  bucket each) keeps hourly schedules from multiplying long-locked storage. Runs as a sidecar, a standalone scheduler, or a one-shot from
  cron/systemd. No Docker socket, no `docker exec`. Works without the server.
- **server** — `ghcr.io/crzykidd/backup-ledger-server`. The central status page:
  receives run reports, **independently verifies** each job by listing the bucket (a
  report is a claim; the listing is the truth), tells "nothing changed" (verified
  against the last object) apart from "didn't run" and "stopped uploading", detects
  missed runs, alerts via webhook/ntfy, and exposes per-job health endpoints for any monitor. Local
  user accounts (`admin` / `viewer`) with a token-protected first-run setup, Argon2id
  passwords, rate-limited login and strict sessions. An admin creates each job in the UI
  (or `backup-ledger-server token new --job <job>`), which mints its report token, shown
  once; only the hash is stored.
- **operator CLI** (planned, 0.3) — `backup-ledger keys create --job <job>` will run on
  your workstation with the admin key, create the job's write-only keys and print the
  sidecar's `.env` block. Until then, create the keys by hand per
  [providers](docs/providers.md). The admin key never goes near the agent or server.

Destinations: any S3-compatible store. Backblaze B2 is the reference; AWS S3, Cloudflare
R2 and MinIO have recipes with their caveats.

## Docs

- [Design](docs/design.md) — architecture, agent, report API, server, restore, retention,
  open decisions, roadmap.
- [Threat model](docs/threat-model.md) — attacker positions and what each can do.
- [Providers](docs/providers.md) — bucket, lock, lifecycle and key recipes per provider.
- [Decisions](docs/decisions.md) — why it's built this way, and what was rejected.
- [Standards](standards.md) — the engineering standards this repo follows.

## Install

Both components ship as container images on GHCR, built for `linux/amd64`:

```sh
docker pull ghcr.io/crzykidd/backup-ledger-agent:0.1.1
docker pull ghcr.io/crzykidd/backup-ledger-server:0.1.1
```

| Tag | Meaning |
|---|---|
| `dev` | latest build of the `dev` branch (unreleased, may break) |
| `latest` | latest build of `main` |
| `0`, `0.1.0`, … | releases (bare major follows the newest release in that major) |
| `sha-<short>` | one specific commit |

The examples read the tag from `BL_TAG` (default `0`, the newest 0.x release); pin an
exact version like `0.1.1`, or use `dev` to test unreleased fixes.

What you need:

- **Storage:** an S3-compatible provider with **object lock** and **lifecycle rules**
  (Backblaze B2 is the reference). One bucket per tier (`daily` and `weekly` required,
  `frequent` and `long` optional), each with default object lock, plus per job a
  **write-only** key per tier for the agent and per bucket a **list-only** key for the
  server. See [providers](docs/providers.md).
- **An `age` keypair** made on your workstation (`age-keygen -o identity.txt`). Only the
  public `age1…` key goes into agent configs; keep the identity file offline, it's the
  only way to decrypt.
- **The server** (optional) behind a reverse proxy that terminates TLS.

The agent image bundles everything it calls (`age`, `zstd`, `pg_dump` 15/16/17, the
MariaDB client, `sqlite3`, `curl`, `jq`) and runs as uid 10001 with no Docker socket.

Without Docker, for development or a workstation restore:
`pip install 'backup-ledger[server] @ git+https://github.com/crzykidd/backup-ledger@v0.1.1'`
(Python 3.12+; the agent also needs `age` and `zstd` on `PATH`).

## Examples

| Example | What it shows |
|---|---|
| [`examples/forgejo-postgres`](examples/forgejo-postgres) | Forgejo on Postgres with two sidecars: an hourly database-only job (`frequent`/`daily`/`weekly`) and a nightly full job using the `forgejo-postgres` recipe |
| [`examples/forgejo-mysql`](examples/forgejo-mysql) | the same on MySQL/MariaDB with the `forgejo-mysql` recipe |
| [`examples/komodo`](examples/komodo) | Komodo Core with one root sidecar (read-only mounts) using the `komodo` recipe: Core's own nightly DB export (newest complete run folder) plus its keys dir, scheduled after Core's backup and key rotation |
| [`examples/command`](examples/command) | the `command` source: your own script writes into `BL_OUTPUT_DIR` |
| [`examples/server`](examples/server) | the central server with `server.yml` |

**Komodo Core.** Komodo writes its backups root-owned, mode 0600, so the `komodo` sidecar
runs as `user: "0:0"` with every mount `:ro`, no added capabilities and only write-only
bucket keys. Make sure Core's `/backups` is a host bind mount (the example adds
`./backups:/backups`; without it the run folders vanish when Core is recreated), and
schedule the job after Core's database backup and key rotation (`30 5 * * *`). The recipe
is **unverified** until a full restore has been tested (design §10, check 14).

Each has a `.env.example`; copy it to `.env` and fill in real values. All of them are
validated in CI (`docker compose config` and `config validate` on every `agent.yml`).

## Quick start (agent)

The agent works on its own, without the server. Start from
[`examples/forgejo-postgres`](examples/forgejo-postgres): a compose stack with a Forgejo
sidecar and its `agent.yml`. In short:

1. Generate an `age` keypair on your workstation and put only the **public** key in
   `encryption.recipients`. Keep the identity offline.
2. Create the tier buckets and a write-only key per tier ([providers](docs/providers.md)),
   and pass them to the sidecar as `BL_<TIER>_KEY_ID` / `BL_<TIER>_KEY`.
3. `backup-ledger-agent config validate`, then `backup-ledger-agent keycheck` (every tier
   key must come back write-only), then `backup-ledger-agent check` (each source is
   reachable and readable: database login and grants, client version, files the agent's
   uid can't read), then `backup-ledger-agent run --once`. Run `check` again after
   rotating a database password or changing a role's grants.
4. Run `serve` (the image default) for the built-in schedule, or `run --once` from
   cron or a systemd timer.

Deployment notes:

- **Run as a uid that can read the source.** The image runs as uid 10001; a `files`
  source fails the run if it cannot read a path (for example a mode-600 `app.ini`). Set
  `user: "<app uid>:<app gid>"` on the sidecar (`1000:1000` for Forgejo's default). Expected
  exceptions go in `allow_unreadable`.
- **Create the `/state` bind-mount dir first, owned by the sidecar's uid**, or Docker
  creates it as root and the agent refuses to start (it checks at startup and names its
  uid/gid): `install -d -m 700 -o 10001 -g 10001 /path/to/backup-state` (use the `user:`
  uid if you set one).
- **Don't publish the health port.** The `/healthz` endpoint (port 8080, bound to
  `0.0.0.0` inside the container) is for the image's Docker `HEALTHCHECK` only. The agent
  only makes outbound connections (the bucket and the server's report URL); the server
  never connects to it, so no `ports:` mapping or reverse-proxy route is needed.

Restore by hand with the procedure in [design §7.0](docs/design.md).

## Quick start (server)

Start from [`examples/server`](examples/server): a compose service, `server.yml` and
`.env.example`. Run it behind a reverse proxy that terminates TLS, with `BL_BASE_URL`
set to its public URL and `BL_TRUSTED_PROXIES` to the proxy's address.

In `server.yml`, list one entry per bucket under `buckets:` with its list-only key, and
set **`lifecycle_hide_after`** to the bucket's lifecycle "hide after" age (`3d` / `30d` /
`180d` / `2557d` for the [documented ladder](docs/providers.md)). Hide markers the
provider places on that schedule are then counted as expected pruning; left unset, every
hide marker is reported as tamper. A job whose prefix has its own lifecycle rule in a
shared bucket can override it with `jobs.<job>.lifecycle_hide_after.<tier>`.

1. On first start the server writes a one-time setup token to `/data/setup-token` and
   logs where it is. Read it (`docker compose exec server cat /data/setup-token`), open
   `<BL_BASE_URL>/setup` and create the first admin. (Or set `BL_ADMIN_USER` and
   `BL_ADMIN_PASSWORD_FILE` to create it on start.)
2. **Jobs → New job** with the agent's `job` name. Copy the `BL_REPORT_TOKEN=…` line
   (shown once) into the sidecar's env and set its `report.url`.
3. The job shows *awaiting first report* until the agent reports, then the server
   verifies it against the bucket listing (every hour and shortly after each report).
4. Point your monitor at `/health` (all jobs) or `/health/jobs/<job>`: `200 ok`, or
   `503` with a one-line reason. Set `BL_HEALTH_TOKEN` if the server is reachable beyond
   your LAN. A **size warning** (the newest bundle more than 3x the recent maximum, or
   under a third of the recent median) shows on the job and alerts at low priority but
   keeps health at `200`. Tune it with `defaults.size_anomaly_factor` or per job with
   `jobs.<job>.size_anomaly_factor` (a number above 1, or `off`).
5. Add ntfy or webhook channels under `alerts:` in `server.yml` and press **Alerts →
   Send test alert**.
6. The top-right badge shows the build: `v0.1.1` for a release, `0.1.1 · dev · 1a2b3c4`
   (amber) for `:dev` and `:latest`-from-`main` builds. After an upgrade to a new release
   the UI shows that release's notes once per user; **Release notes** in the footer shows
   them again.

## Development

```sh
pip install -e '.[dev,server]'
ruff check . && ruff format --check .
pytest -m 'not integration' -n auto   # unit tests, parallel
pytest -m integration                  # needs Docker
backup-ledger-agent config validate --config examples/forgejo-postgres/backup/agent.yml
backup-ledger-agent config show --config examples/forgejo-postgres/backup/agent.yml
```

The agent image builds with `docker build -f docker/agent.Dockerfile .`; `docker/smoke-test.sh
<image>` checks it. The server image builds with `docker build -f docker/server.Dockerfile .`;
`docker/server-smoke-test.sh <image>` checks it. `backup-ledger-server db upgrade` and
`db check` run the migrations and the model-drift check against `BL_DATA_DIR`. `pytest -m integration tests/e2e` runs the Docker end-to-end tests (agent: Postgres,
MinIO and the real image, including a restore; server: setup, token, report, verification
and tamper detection). They build the images themselves; set `BL_E2E_IMAGE` (agent) and
`BL_E2E_SERVER_IMAGE` (server) to use prebuilt images instead, as CI does.

## What's New

### v0.1.1 (2026-12-24)

Fixes for two false alarms seen in production, plus a version badge.

- **Lifecycle hides are no longer tamper (#14).** Hide markers placed on schedule by
  the bucket's own lifecycle rule no longer turn every job red once its finest tier
  passes its lifecycle age. **Set `lifecycle_hide_after` on each bucket in `server.yml`**
  to match its lifecycle rule (`3d` / `30d` / `180d` / `2557d` for the documented
  ladder); left unset, every marker still alerts. Early, late or unmatched markers still
  alert.
- **Size anomaly is a warning (#15).** The newest object is compared to the largest of
  the previous 10, so steady growth stays quiet and a sudden spike still fires; a new
  shrink check flags a much smaller bundle. Size warnings keep health at 200 and alert
  once at low priority. Tune or turn off per job with `size_anomaly_factor`.
- **Server UI:** a version badge on every page, and each user sees a new release's notes
  once after upgrading (**Release notes** in the footer any time).
- **Before upgrading:** back up the server's `/data` (migrations `0003` and `0004` run
  on start, and 0.1.0 won't start on the migrated database), set `lifecycle_hide_after`
  on every bucket to its real lifecycle age, and since size warnings no longer fail
  `/health`, make sure their low-priority alerts reach you.

### v0.1.0 (2026-12-13)

First release. **Very early: use with caution.**

- **Agent:** `postgres`, `mysql`, `sqlite`, `files`, `dir` (newest file, or newest
  complete folder) and `command` sources; `forgejo-postgres`, `forgejo-mysql` and
  `komodo` recipes; `tar` + `zstd` + `age` bundles uploaded with a write-only key to the
  `frequent` / `daily` / `weekly` / `long` tiers; unchanged runs skipped; `serve` with a
  built-in schedule or `run --once`; `keycheck` (bucket keys are write-only) and `check`
  (database login and grants, client version, unreadable files) preflights.
- **Server:** first-run admin setup and hardened logins, per-job report tokens,
  verification of every report against the list-only bucket listing (tamper and hide
  detection), missed / stale / unchanged tracking, status pages, `/health` endpoints, and
  ntfy and signed-webhook alerts.
- **Fixed during the first deployment:** proxy headers behind a reverse proxy,
  unreadable files now fail the run, empty directories kept in bundles, Forgejo excludes
  and SSH host keys.

## License

[MIT](LICENSE)
