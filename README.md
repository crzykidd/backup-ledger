# backup-ledger

![version](https://img.shields.io/badge/version-0.0.0-blue) ![status](https://img.shields.io/badge/status-planning-lightgrey) ![license](https://img.shields.io/badge/license-MIT-green)

Off-site backups for self-hosted services that **stay safe when the backed-up host is
compromised**, plus a small server that tells you whether they actually happened.

> **Status: pre-alpha.** The agent is built and tested end to end; the server is in
> progress. Nothing here has been tried against a real provider yet.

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
- **operator CLI** — `backup-ledger keys create --job <job>` runs on your workstation
  with the admin key, creates the job's write-only keys and prints the sidecar's `.env`
  block. The admin key never goes near the agent or server.

Destinations: any S3-compatible store. Backblaze B2 is the reference; AWS S3, Cloudflare
R2 and MinIO have recipes with their caveats.

## Docs

- [Design](docs/design.md) — architecture, agent, report API, server, restore, retention,
  open decisions, roadmap.
- [Threat model](docs/threat-model.md) — attacker positions and what each can do.
- [Providers](docs/providers.md) — bucket, lock, lifecycle and key recipes per provider.
- [Decisions](docs/decisions.md) — why it's built this way, and what was rejected.
- [Standards](standards.md) — the engineering standards this repo follows.

## Quick start (agent)

The agent works on its own, without the server. Start from
[`examples/forgejo-postgres`](examples/forgejo-postgres): a compose stack with a Forgejo
sidecar and its `agent.yml`. In short:

1. Generate an `age` keypair on your workstation and put only the **public** key in
   `encryption.recipients`. Keep the identity offline.
2. Create the tier buckets and a write-only key per tier ([providers](docs/providers.md)),
   and pass them to the sidecar as `BL_<TIER>_KEY_ID` / `BL_<TIER>_KEY`.
3. `backup-ledger-agent config validate`, then `backup-ledger-agent keycheck` (every tier
   key must come back write-only), then `backup-ledger-agent run --once`.
4. Run `serve` (the image default) for the built-in schedule, or `run --once` from
   cron or a systemd timer.

Restore by hand with the procedure in [design §7.0](docs/design.md).

## Quick start (server)

Start from [`examples/server`](examples/server): a compose service, `server.yml` and
`.env.example`. Run it behind a reverse proxy that terminates TLS, with `BL_BASE_URL`
set to its public URL and `BL_TRUSTED_PROXIES` to the proxy's address.

1. On first start the server writes a one-time setup token to `/data/setup-token` and
   logs where it is. Read it (`docker compose exec server cat /data/setup-token`), open
   `<BL_BASE_URL>/setup` and create the first admin. (Or set `BL_ADMIN_USER` and
   `BL_ADMIN_PASSWORD_FILE` to create it on start.)
2. **Jobs → New job** with the agent's `job` name. Copy the `BL_REPORT_TOKEN=…` line
   (shown once) into the sidecar's env and set its `report.url`.
3. The job shows *awaiting first report* until the agent reports.

The status pages, bucket verification and alerts are still being built (0.2).

## Development

```sh
pip install -e '.[dev,server]'
ruff check . && ruff format --check .
pytest
backup-ledger-agent config validate --config examples/forgejo-postgres/backup/agent.yml
backup-ledger-agent config show --config examples/forgejo-postgres/backup/agent.yml
```

The agent image builds with `docker build -f docker/agent.Dockerfile .`; `docker/smoke-test.sh
<image>` checks it. The server image builds with `docker build -f docker/server.Dockerfile .`;
`docker/server-smoke-test.sh <image>` checks it. `backup-ledger-server db upgrade` and
`db check` run the migrations and the model-drift check against `BL_DATA_DIR`. `pytest -m integration tests/e2e` runs the Docker end-to-end test (Postgres, MinIO and
the real image).

## What's New

_No releases yet._

## License

[MIT](LICENSE)
