# backup-ledger

![version](https://img.shields.io/badge/version-0.0.0-blue) ![status](https://img.shields.io/badge/status-planning-lightgrey) ![license](https://img.shields.io/badge/license-MIT-green)

Off-site backups for self-hosted services that **stay safe when the backed-up host is
compromised**, plus a small server that tells you whether they actually happened.

> **Status: planning — pre-alpha.** There is no code yet. This repo holds the design and
> threat model for review. Nothing here is ready to run.

## The security model in one screen

| Who | Holds | Can | Cannot |
|---|---|---|---|
| **Agent** (on the backed-up host) | an `age` **public** key, a **write-only** storage key, a report token | collect, encrypt, **add** new objects | read, list, delete or overwrite past backups; decrypt anything |
| **Storage bucket** | ciphertext only, with **default object lock** and **lifecycle rules** | keep each object for its lock period, then prune it | be pruned early by the agent or the server |
| **Server** | **list-only** storage keys, report-token hashes | verify that the newest object exists, detect missed runs, alert | read, decrypt or delete backups |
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
  missed runs, alerts via webhook/ntfy, and exposes per-job health endpoints for any monitor. Jobs register
  themselves on their first report. The v1 UI is read-only with no user accounts; put it
  behind your reverse proxy's forward-auth or keep it on the LAN.
- **operator CLI** — `backup-ledger keys create --job <job>` runs on your workstation
  with the admin key, creates the job's write-only keys and report token, and prints the
  sidecar's `.env` block. The admin key never goes near the agent or server.

Destinations: any S3-compatible store. Backblaze B2 is the reference; AWS S3, Cloudflare
R2 and MinIO have recipes with their caveats.

## Docs

- [Design](docs/design.md) — architecture, agent, report API, server, restore, retention,
  open decisions, roadmap.
- [Threat model](docs/threat-model.md) — attacker positions and what each can do.
- [Providers](docs/providers.md) — bucket, lock, lifecycle and key recipes per provider.
- [Decisions](docs/decisions.md) — why it's built this way, and what was rejected.
- [Standards](standards.md) — the engineering standards this repo follows.

## Development

```sh
pip install -e '.[dev]'
ruff check . && ruff format --check .
pytest
backup-ledger-agent config validate --config examples/forgejo-postgres/backup/agent.yml
backup-ledger-agent config show --config examples/forgejo-postgres/backup/agent.yml
```

The agent image builds with `docker build -f docker/agent.Dockerfile .`; `docker/smoke-test.sh
<image>` checks it. In this build the agent can validate and show configs; the sources,
run pipeline and scheduler arrive in the next build parts.

## What's New

_No releases yet._

## License

[MIT](LICENSE)
