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
| **You** | the `age` **identity** (private key), an admin/restore key, kept offline | restore | — |

Put plainly: **the agent can only add, the server can only list, only you can decrypt.**
A compromised host can stop backing up (the server notices) but can't erase or read
what was already shipped. Pruning is done by the storage provider's lifecycle rules,
never by anything running in your lab.

## Components

One repo, one Python package, **two images** on the same version:

- **agent** — `ghcr.io/crzykidd/backup-ledger-agent`. Collects from configured sources
  (`postgres` via `pg_dump` over the network, `sqlite` via `.backup`, `files` from a
  read-only mount, `dir` for files an app already produced), bundles them with a
  `manifest.json`, skips the upload if nothing changed, encrypts with `age`, uploads with
  a plain S3 `PutObject`, and reports. Runs as a sidecar, a standalone scheduler, or a
  one-shot from cron/systemd. No Docker socket, no `docker exec`. Works without the
  server.
- **server** — `ghcr.io/crzykidd/backup-ledger-server`. Web UI + API with its own login.
  Receives run reports, **independently verifies** each job by listing the bucket (a
  report is a claim; the listing is the truth), detects missed runs, keeps run history
  with redacted log tails, exposes per-job health endpoints for any monitor, and can send
  webhook/ntfy alerts.

Destinations: any S3-compatible store. Backblaze B2 is the reference; AWS S3, Cloudflare
R2 and MinIO have recipes with their caveats.

## Docs

- [Design](docs/design.md) — architecture, agent, report API, server, restore, retention,
  open decisions, roadmap.
- [Threat model](docs/threat-model.md) — attacker positions and what each can do.
- [Providers](docs/providers.md) — bucket, lock, lifecycle and key recipes per provider.
- [Decisions](docs/decisions.md) — why it's built this way, and what was rejected.
- [Standards](standards.md) — the engineering standards this repo follows.

## What's New

_No releases yet._

## License

[MIT](LICENSE)
