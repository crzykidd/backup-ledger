# backup-ledger — design

**Status:** planning, under review. No code. Version `0.0.0`.
Companion docs: [threat model](threat-model.md), [providers](providers.md),
[decisions](decisions.md).

Items marked **Proposed — to confirm** are defaults awaiting the maintainer's sign-off.
Items marked **Unverified** are provider or tool behaviour that has to be proven by a
prototype check (see [Prototype checks](#prototype-checks)) before code relies on it.

## Contents

1. [Goals and non-goals](#1-goals-and-non-goals)
2. [Architecture](#2-architecture)
3. [Repo layout and versioning](#3-repo-layout-and-versioning)
4. [Agent](#4-agent)
5. [Report API](#5-report-api)
6. [Server](#6-server)
7. [Restore](#7-restore)
8. [Retention](#8-retention)
9. [Open decisions](#9-open-decisions)
10. [Roadmap and prototype checks](#10-roadmap-and-prototype-checks)

---

## 1. Goals and non-goals

### Goals

- **Off-site copies that survive a compromised host.** Whoever owns the backed-up host
  can stop new backups, but can't read, delete or overwrite the ones already shipped.
- **One agent image for every service**, configured per deployment. Source types cover
  the common cases: a Postgres database, an SQLite file, a directory tree, and files an
  application already exports.
- **Know, don't hope.** A server that independently checks the bucket, notices missed
  runs, and exposes health endpoints any monitor can poll.
- **Boring storage.** Any S3-compatible provider with object lock and lifecycle rules.
  Pruning is the provider's job.
- **Restore is a documented, tested command**, not an afterthought.

### Non-goals

- **Not a file-sync or general backup tool.** No deduplicated repository, no
  incremental chains, no browsing of file history. Each run is a self-contained,
  encrypted bundle. (Restic/kopia/borg do repositories well; see
  [decisions](decisions.md) for why they don't fit the threat model here.)
- **Not a replacement for hypervisor backups** (Proxmox vzdump / PBS, VM snapshots).
  Those stay the fast local restore layer. backup-ledger is the off-site, tamper-resistant
  layer for service state.
- **Not a key manager.** The operator generates and stores the `age` identity and the
  admin/restore storage keys. backup-ledger only ever sees public keys and narrow keys.
- **Not bulk-media backup.** Photo libraries and multi-terabyte NAS shares belong to
  tools built for that (e.g. a NAS vendor's own cloud backup).
- **No orchestration of other containers.** No Docker socket, no `docker exec`, no
  stopping or pausing apps.

---

## 2. Architecture

```mermaid
flowchart LR
  subgraph host["Backed-up host (untrusted after compromise)"]
    app[(App data / DB)]
    agent["agent<br/>age public key<br/>write-only key<br/>report token"]
    app -- "pg_dump / .backup / RO mount" --> agent
  end
  subgraph provider["S3-compatible provider"]
    run[("bucket: run tier<br/>default lock short<br/>lifecycle")]
    weekly[("bucket: weekly tier<br/>default lock long<br/>lifecycle")]
  end
  subgraph srv["Server host"]
    server["server<br/>list-only keys<br/>token hashes<br/>SQLite"]
  end
  op(["Operator<br/>age identity + restore key<br/>(offline)"])
  mon(["Monitor<br/>(Uptime Kuma, etc.)"])

  agent -- "PutObject (ciphertext)" --> run
  agent -- "PutObject (first run of week)" --> weekly
  agent -- "POST /api/v1/reports" --> server
  server -- "ListObjectVersions" --> run
  server -- "ListObjectVersions" --> weekly
  mon -- "GET /health/jobs/{job}" --> server
  server -- "webhook / ntfy" --> op
  op -. "restore: read key + identity at run time" .-> provider
```

### Actors

| Actor | Runs where | Trust | Credentials it holds |
|---|---|---|---|
| Agent | next to the app (sidecar) or on the same host | **untrusted after compromise** | `age` recipient(s) (public), write-only key per tier, report token |
| Provider | off-site | trusted to honour object lock | — |
| Server | any host, behind a reverse proxy | trusted to report honestly, not trusted with data | list-only key per bucket, token hashes, user password hashes |
| Operator | a person | root of trust | `age` identity, an admin key for bucket setup, a restore (read) key — all offline |

### Flows

- **Data:** app → agent (collect) → staging dir → bundle → `age` → `PutObject` → bucket.
  Data never passes through the server.
- **Control:** agent → server report (claim). Server → provider listing (evidence).
  Server → monitor (health) and → operator (alerts).
- **Pruning:** provider lifecycle rules only, bounded below by object lock.

---

## 3. Repo layout and versioning

```
backup-ledger/
├── backup_ledger/
│   ├── common/        # config models, manifest + report schemas, API revision, redaction, version
│   ├── agent/         # sources/, bundle, crypto (age), upload (S3), scheduler, outbox, healthz, restore, cli
│   └── server/        # app, auth, db + migrations, verify, missed-run, alerts, health, ui templates
├── docker/
│   ├── agent.Dockerfile
│   └── server.Dockerfile
├── examples/          # compose snippets + annotated agent configs (validated in CI)
├── tests/
├── docs/
├── VERSION            # bare semver, shared by both images
└── pyproject.toml
```

- **One package, two entry points**: `backup-ledger-agent` and `backup-ledger-server`
  (`python -m backup_ledger.agent` / `.server`). `common/` holds everything both sides
  must agree on (report schema, manifest schema, API revision), so the wire contract
  lives in one file.
- **Two images, one version.** Both images are built from the same commit and tagged
  with the same `VERSION`. A release publishes both or neither.
- **API revision.** The report API carries an integer `api_revision` separate from the
  release version. The server advertises the range it accepts (`min`..`max`). Rules:
  - Additive, optional fields don't bump the revision.
  - A breaking change bumps it, and the server keeps accepting the previous revision for
    at least one minor release, so agents and server can be upgraded in either order.
  - An agent whose revision is outside the server's range keeps its reports queued and
    logs a clear "server accepts revisions X–Y, agent sends Z" — it never drops backups.

  This avoids the lockstep-upgrade trap where a producer and its server had to be
  upgraded together before anything worked.
- **Stack (Proposed — to confirm):** Python 3.12+, pydantic for config and schemas,
  `boto3`/`botocore` for S3, the `age` binary (from the image) for encryption, Flask +
  SQLAlchemy + Alembic + SQLite for the server (matches the author's other services),
  ruff, pytest.

---

## 4. Agent

### 4.1 Run lifecycle

```mermaid
sequenceDiagram
  participant S as Scheduler
  participant A as Agent
  participant P as Provider
  participant V as Server
  S->>A: tick (cron) or one-shot
  A->>A: run_id = uuid4, lock (one run at a time)
  A->>V: report status=running (best-effort, queued)
  A->>A: collect each source into staging/
  A->>A: build manifest.json, content_hash
  alt content_hash == last uploaded AND tier=run AND last upload younger than max_skip_age
    A->>A: result=skipped (unchanged)
  else
    A->>A: tar + zstd + age (streamed)
    A->>P: PutObject (multipart if large) with write-only key
    P-->>A: 200 + ETag
    A->>A: keep encrypted bundle locally (last N)
  end
  A->>A: clean staging/, update state.json, /healthz verdict
  A->>V: report final status (queued, retried)
```

1. **Start.** Generate `run_id` (UUID). Take a file lock in the state dir so two runs
   never overlap. Decide the **tier**: `weekly` if this is the first successful upload of
   the ISO week (from local state), otherwise `run`. If the state is lost, the agent
   uploads a weekly — an extra weekly is harmless; a missing one isn't.
2. **Collect.** Each source writes into `staging/<source-name>/`. A source failure fails
   the run (no partial bundles are shipped) unless that source has `optional: true`.
3. **Manifest + hash.** Hash every collected file (SHA-256), build `manifest.json`,
   compute the `content_hash` (§4.3).
4. **Skip if unchanged.** Only for the `run` tier, only if `content_hash` equals the last
   *uploaded* hash, and only if that upload is younger than `max_skip_age` (default 3
   days). Weekly uploads always happen, so the newest object in the bucket is never
   older than about a week even for a database that never changes.
5. **Bundle + encrypt + upload.** `tar` → `zstd` → `age`, streamed straight into a
   multipart upload (no second full copy on disk).
6. **Local copy.** Keep the last `local.keep` encrypted bundles in `local.path`.
7. **Report** (§5), update `/healthz`, clean staging.

Staging needs free disk roughly equal to one uncompressed bundle. The agent checks free
space before collecting and fails early with a clear error.

### 4.2 Source types

| Type | What it does | Config fields | Notes |
|---|---|---|---|
| `postgres` | `pg_dump` over the network | `host`, `port` (5432), `database`, `user`, `password_env`, `pg_major` (client to use), `format` (`plain` default, or `custom`), `extra_args` | Connect as a **read-only role** (e.g. a role granted `pg_read_all_data`, PostgreSQL 14+). `pg_dump` refuses servers newer than its own major and can dump older servers (back to 9.2), so `pg_major` must be ≥ the server's major; the agent checks `server_version` first and fails with a clear message. The image ships several PGDG client majors side by side. |
| `sqlite` | Online backup via the SQLite backup API (`.backup`) | `path` (on a mount), `busy_timeout` | Mount must allow the SQLite lock/WAL files; read-only mounts may not work with WAL databases (**Unverified** — prototype). |
| `files` | Tar a directory from a **read-only** mount | `path`, `exclude` (globs), `one_file_system` (true), `follow_symlinks` (false) | Live copy, no app quiesce. Good for config and append-mostly data (git repos, attachments). A file changing mid-read is logged and retried once. |
| `dir` | Ship files an app already produced | `path`, `include` (glob), `select` (`newest` default, or `new_since_last`), `min_age` (seconds the file must be unchanged, default 120) | For app-native exports (e.g. Home Assistant's own backups). The app owns its local retention; the agent never deletes from `path`. |

Each source has a `name` (unique in the job) and optional `optional: true`. A Postgres
password comes from an env var named in `password_env`, never from the YAML.

**Why no `docker exec` source** (e.g. `forgejo dump`): it needs the Docker socket, which
is root on the host. Apps that have a native dump either schedule it themselves (then use
`dir`), or the agent reaches the same data via `postgres` + `files`.

### 4.3 Bundle and manifest

Object = `bundle.tar.zst.age`. Inside the tar:

```
manifest.json
sources/<source-name>/...        # as collected
```

`manifest.json`:

```json
{
  "format": 1,
  "job": "forgejo",
  "host": "app-host-1",
  "run_id": "6f1c…",
  "tier": "run",
  "created_at": "2026-12-14T03:00:12Z",
  "agent_version": "0.1.0",
  "api_revision": 1,
  "content_hash": "sha256:…",
  "sources": [
    {
      "name": "db", "type": "postgres",
      "meta": {"server_version": "17.2", "pg_dump_version": "17.2", "database": "forgejo", "format": "plain"},
      "files": [{"path": "sources/db/forgejo.sql", "size": 48211933, "sha256": "…"}]
    },
    {
      "name": "data", "type": "files",
      "meta": {"root": "/source/data", "excluded": ["log/**"]},
      "files": [{"path": "sources/data/…", "size": 1234, "sha256": "…"}]
    }
  ]
}
```

- **`content_hash`** = SHA-256 of the canonical JSON of the sorted list of
  `(source name, relative path, size, sha256)` over all collected files. Timestamps,
  host, run id and agent version are **not** part of it, so an unchanged dataset hashes
  the same on every run.
- **Determinism caveat:** a dump can differ byte-for-byte with no logical change (e.g.
  row order after `VACUUM`, or a custom-format dump's embedded timestamp — the reason
  `plain` is the default). A false "changed" only costs an extra upload; a false
  "unchanged" would be a real bug, and can't happen because the hash covers every byte.
  Whether `plain` dumps are stable run-to-run in practice is a prototype item.
- **Object key:** `<job>/<tier>/<YYYY>/<MM>/<YYYYMMDDTHHMMSSZ>-<content_hash[:12]>.tar.zst.age`.
  No hostnames, file names or other plaintext detail beyond job name and time — the
  object listing is visible to the server and to anyone holding a list key.

### 4.4 Encryption

- `age` with **one or more recipients** (`age1…` X25519 public keys; `age` also accepts
  SSH public keys as recipients). Every recipient can decrypt independently, so the
  operator can keep a primary identity plus a sealed break-glass identity.
- Recipients are public and live in the config (or a recipients file). The identity
  (private key) is **never** configured on the agent; the agent refuses to start if it
  finds an `AGE-SECRET-KEY-` string in its config or environment.
- Implementation (**Proposed — to confirm**): call the `age` binary shipped in the image
  via a pipe, rather than a Python reimplementation. The format is stable and the
  reference tool is the most reviewed code path.

### 4.5 Upload

- A plain **S3 `PutObject`** (multipart above a threshold, default 64 MiB parts) with a
  **write-only key** per tier. No `HeadBucket`, `ListObjects`, `HeadObject` or
  `GetObject` — the key can't do them, and the agent doesn't need them.
- Sends a checksum (`Content-MD5` or an `x-amz-checksum-*` header) on every upload:
  AWS requires one for uploads into object-locked buckets. **Unverified:** how each
  provider handles the newer SDK default checksums (prototype item for B2).
- **Why not rclone:** by default rclone checks whether the destination exists and
  lists/heads objects to decide what to copy. It can be told not to
  (`--no-check-dest`, `--s3-no-check-bucket`, `--s3-no-head`), but then it's a large,
  general tool configured to act like a single `PutObject`. A direct SDK call is smaller,
  has one failure mode, and makes the "no read, no list" property obvious in the code.
- Confirmation of the upload is the provider's 200 + ETag. Independent confirmation is
  the server's listing.
- Aborted multipart uploads are cleaned by a provider rule (B2:
  `daysFromStartingToCancelingUnfinishedLargeFiles`), not by the agent.

### 4.6 Tiers: `run` and `weekly`

- **`run`** — every run that isn't skipped. Short lock, short lifecycle.
- **`weekly`** — the first upload of each ISO week. Long lock, long lifecycle.
- Optional **`long`** — the first upload of each month, for data classes that need years
  (documents, metering). Off by default.

Default object lock is a **bucket** setting on B2 and S3 (not per prefix), so each tier
is its **own bucket** with its own default retention. See [§8](#8-retention) and
[providers](providers.md).

### 4.7 Local retention

`local.path` (default `/state/bundles`) keeps the last `local.keep` (default 3) encrypted
bundles. They are the fastest restore source and need no network. The agent prunes only
its own local copies, never anything remote.

### 4.8 `/healthz`

The agent serves `GET /healthz` on `HEALTH_PORT` (default 8080):

- `200 ok` when the last run succeeded (uploaded or skipped-unchanged) and is younger
  than `health.max_age` (default 2 × the schedule interval, computed from the cron
  expression).
- `503 <reason>` otherwise, e.g. `last run failed: postgres: connection refused`,
  `last success 31h ago`, `starting`.
- `GET /status` returns the same verdict plus last run, last upload, last error and
  report-queue depth as JSON.

This works with no server at all, so a plain HTTP monitor is enough for a minimal setup.

### 4.9 Scheduling and deployment modes

| Mode | How | Use when |
|---|---|---|
| **Sidecar** (primary) | Agent container in the app's compose stack, built-in scheduler (`schedule:` cron expression, `TZ`), sources reach the app over the stack network and read-only volume mounts | The app runs in compose |
| **Standalone scheduled** | Same container on its own, mounting the paths / reaching the DB over the network | Several apps on one host, or the app isn't in compose |
| **One-shot** | `backup-ledger-agent run --once` (exits non-zero on failure), triggered by cron or a systemd timer | The host already has a scheduler you trust |

The built-in scheduler adds a random start delay (`jitter`, default up to 10 minutes) so
many agents don't hit the provider at the same second.

Sidecar example (Forgejo-like stack; app and DB services elided):

```yaml
services:
  backup:
    image: ghcr.io/crzykidd/backup-ledger-agent:0
    restart: unless-stopped
    depends_on: [db]
    environment:
      TZ: Etc/UTC
      BL_CONFIG: /config/agent.yml
      PG_BACKUP_PASSWORD: ${PG_BACKUP_PASSWORD}
      BL_RUN_KEY_ID: ${BL_RUN_KEY_ID}
      BL_RUN_KEY: ${BL_RUN_KEY}
      BL_WEEKLY_KEY_ID: ${BL_WEEKLY_KEY_ID}
      BL_WEEKLY_KEY: ${BL_WEEKLY_KEY}
      BL_REPORT_TOKEN: ${BL_REPORT_TOKEN}
    volumes:
      - ./backup/agent.yml:/config/agent.yml:ro
      - ./data:/source/data:ro
      - backup-state:/state
    healthcheck:
      test: ["CMD", "backup-ledger-agent", "healthcheck"]
      interval: 5m
volumes:
  backup-state:
```

One-shot from a systemd timer:

```ini
# /etc/systemd/system/backup-ledger-app.service
[Service]
Type=oneshot
EnvironmentFile=/etc/backup-ledger/app.env
ExecStart=/usr/bin/docker run --rm --network app_default \
  --env-file /etc/backup-ledger/app.env \
  -v /etc/backup-ledger/app.yml:/config/agent.yml:ro \
  -v /srv/app/data:/source/data:ro -v backup-ledger-app:/state \
  ghcr.io/crzykidd/backup-ledger-agent:0 run --once
```

### 4.10 Config format

**Proposed — to confirm (decision 1):** one YAML file per agent, kept in git next to the
stack; **secrets only via environment variables**, referenced by name (`*_env` fields).
The agent rejects a config that contains a literal secret in a field that takes an env
name. Every field has an env override (`BL_…`) for env-only setups, but YAML is the
documented path.

Full annotated example, Forgejo-like stack (Postgres + files):

```yaml
# agent.yml — one job per agent
job: forgejo                      # unique job name; becomes the object key prefix
schedule: "30 3 * * *"            # cron, in TZ; omit for one-shot only
jitter: 10m                       # random start delay

sources:
  - name: db
    type: postgres
    host: db                      # compose service name
    database: forgejo
    user: backup_ro               # read-only role (pg_read_all_data)
    password_env: PG_BACKUP_PASSWORD
    pg_major: 17                  # must be >= server major
    format: plain
  - name: data
    type: files
    path: /source/data            # read-only mount of the app data dir
    exclude:
      - "log/**"
      - "queues/**"
      - "indexers/**"
      - "tmp/**"

encryption:
  recipients:                     # public keys only
    - age1examplexxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx   # primary
    - age1examplebreakglassxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx   # break-glass

destination:
  endpoint: https://s3.us-west-004.backblazeb2.com   # any S3-compatible endpoint
  region: us-west-004
  tiers:
    run:
      bucket: backups-example-run
      key_id_env: BL_RUN_KEY_ID   # write-only, prefix "forgejo/"
      key_env: BL_RUN_KEY
    weekly:
      bucket: backups-example-weekly
      key_id_env: BL_WEEKLY_KEY_ID
      key_env: BL_WEEKLY_KEY
  multipart_part_size: 64MiB

skip_unchanged:
  enabled: true
  max_skip_age: 3d                # always upload at least this often

local:
  path: /state/bundles
  keep: 3

report:                           # optional; omit to run without a server
  url: https://backup-ledger.example.com
  token_env: BL_REPORT_TOKEN
  timeout: 10s

health:
  port: 8080
  max_age: auto                   # 2 x schedule interval

log:
  level: info
```

Home Assistant-like stack (`dir`, shipping the app's own scheduled backups):

```yaml
job: home-assistant
schedule: "15 5 * * *"            # after the app's own nightly backup
sources:
  - name: ha-backups
    type: dir
    path: /source/backups         # read-only mount of the app's backup folder
    include: "*.tar"
    select: newest                # ship only the latest export; the app prunes its own
    min_age: 5m                   # file must be stable this long (still being written?)
encryption:
  recipients: [age1examplexxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx]
destination:
  endpoint: https://s3.us-west-004.backblazeb2.com
  region: us-west-004
  tiers:
    run:    {bucket: backups-example-run,    key_id_env: BL_RUN_KEY_ID,    key_env: BL_RUN_KEY}
    weekly: {bucket: backups-example-weekly, key_id_env: BL_WEEKLY_KEY_ID, key_env: BL_WEEKLY_KEY}
report:
  url: https://backup-ledger.example.com
  token_env: BL_REPORT_TOKEN
```

Home Assistant notes (**Unverified** — prototype): HA has scheduled automatic backups
configured in its UI since 2025.1, and they are encrypted with HA's own backup key by
default. In a container install the local backups are expected under the config dir's
`backups/` folder; confirm the path and that HA's schedule runs in a container install.
HA's encryption is kept (defence in depth); keep HA's emergency kit with the `age`
identity, or restore needs both.

---

## 5. Report API

Base path `/api/v1`. JSON. TLS terminated by the reverse proxy.

### 5.1 Endpoints

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `/api/v1/meta` | none | `{"version": "0.2.0", "api_revision": 1, "accepts": {"min": 1, "max": 1}}`; also sent as `X-Backup-Ledger-API-Revision` on every response |
| `POST` | `/api/v1/reports` | agent token | Create or update a run (idempotent on `run_id`) |
| `GET` | `/health` | health token (optional) | Overall health (§6.5) |
| `GET` | `/health/jobs/{job}` | health token (optional) | Per-job health |
| `GET` | `/healthz` | none | Server liveness only |

### 5.2 Auth

- Each job has **one report token**, generated by the server when the job is created and
  shown once. The server stores only its hash (SHA-256 of a 256-bit random token is
  enough; no slow hash needed for high-entropy tokens).
- The token is **bound to that job**: a report whose `job` doesn't match the token's job
  is rejected (`403`). A stolen token can only write reports for its own job.
- `Authorization: Bearer <token>`.

### 5.3 Payload

```json
{
  "api_revision": 1,
  "job": "forgejo",
  "run_id": "6f1c2c8e-…",
  "status": "success",            // running | success | skipped | failed
  "host": "app-host-1",
  "agent_version": "0.1.0",
  "tier": "run",                  // run | weekly | long | null (skipped/failed before upload)
  "started_at": "2026-12-14T03:00:12Z",
  "ended_at": "2026-12-14T03:02:40Z",
  "schedule": "30 3 * * *",
  "timezone": "Etc/UTC",
  "next_run_at": "2026-12-15T03:30:00Z",
  "sources": [
    {"name": "db", "type": "postgres", "status": "ok", "bytes": 48211933, "files": 1},
    {"name": "data", "type": "files", "status": "ok", "bytes": 912334112, "files": 18234}
  ],
  "bundle": {
    "bucket": "backups-example-run",
    "object_key": "forgejo/run/2026/12/20261214T030012Z-1a2b3c4d5e6f.tar.zst.age",
    "bytes": 301223344,           // encrypted size as uploaded
    "content_hash": "sha256:…",
    "etag": "…"
  },
  "error": null,                  // short string when status=failed
  "log_tail": "…"                 // redacted, see §6.8
}
```

### 5.4 Semantics

- **Idempotency:** `(job, run_id)` is unique. A repeat `POST` with the same `run_id`
  updates that run (e.g. `running` → `success`); a retried final report is a no-op.
  Responses: `201` created, `200` updated, `409` if a final status is replaced by a
  different final status.
- **Revision mismatch:** `426` with `{"accepts": {"min": …, "max": …}}`. The agent keeps
  the report queued.
- **Queue and retry on the agent:** every report is written to `/state/outbox/<run_id>.json`
  before sending. Delivery retries with exponential backoff (30 s → 1 h cap) for up to
  7 days; the outbox keeps at most 200 entries (oldest dropped first, logged). `running`
  reports are dropped if a final report for the same run is queued. A report failure
  never changes the run's result.
- **The report is a claim.** Nothing in it is trusted as proof of a backup. The server
  uses it to know *what to look for*; the listing decides whether it's verified.

---

## 6. Server

### 6.1 Auth model

- **Own user accounts** in v1: local users, passwords hashed with Argon2id, session
  cookie (`Secure`, `HttpOnly`, `SameSite=Lax`), CSRF on forms, login rate limit. First
  admin is created from env on first start (`BL_ADMIN_USER` / `BL_ADMIN_PASSWORD`) or a
  one-time setup URL printed in the log.
- Roles: `admin` (jobs, buckets, keys, users, alert channels) and `viewer` (read-only).
- Later (see decision 6): trusted forward-auth header from the proxy, then OIDC.

### 6.2 UI pages

| Page | Shows |
|---|---|
| **Jobs** (home) | One row per job: name, status badge, last success, last run (result), newest object size, next due, **verified** (✓ / ✗ / pending, with age), last error |
| **Job detail** | Config summary from the latest report (sources, schedule, tiers), run history (paged), verification history per tier, health endpoint URL, report token rotate |
| **Run detail** | Timeline, per-source sizes, object key, content hash, agent version, error, redacted log tail |
| **Buckets** | Endpoint, bucket, list-key id (secret never shown), last listing time/result |
| **Alerts** | Channels (webhook, ntfy), test button, recent alert events |
| **Users** | Admin only |

### 6.3 Bucket verification

- The server holds a **list-only key per bucket** (B2: `listFiles` only, bucket
  restricted; see [providers](providers.md)). Keys are stored encrypted at rest with a
  server secret from env (`BL_SECRET_KEY`).
- Every `verify_interval` (default 1 h) and shortly after each final report, for each
  job and tier it runs `ListObjectVersions` under `<job>/<tier>/` and records: newest
  object key, size, last-modified, and any **hide/delete markers**.
- A job/tier is **verified** when all of these hold:
  1. the object named in the newest successful report exists as the **current** (not
     hidden) version,
  2. its size equals the reported encrypted size,
  3. the newest object in the tier is younger than the tier's expected interval + grace
     (run: schedule interval × `max_skip_age` rules; weekly: 8 days).
- **Tamper signals** raise an alert even when the newest object is fine: a new
  hide/delete marker under the job's prefix (a write-only key on B2 can hide files by
  name — it can't delete locked versions, but hiding is a red flag), an object the agent
  never reported, or an object far larger than the job's recent sizes.
- What verification does **not** prove: that the ciphertext decrypts or that the dump is
  restorable. That's the restore test (§7.3).

### 6.4 Missed-run detection

- Expected schedule comes from the agent's reports (`schedule`, `timezone`,
  `next_run_at`); an admin can override it per job (useful before the first report).
- A run is **missed** when `now > next_run_at + grace` (default grace: 1 h + the
  agent's jitter) with no new report, **or** when verification shows no new object for
  longer than the tier allows. Either alone raises the alert: a silent agent and an
  agent that reports success without uploading are both caught.

### 6.5 Health endpoints

- `GET /health/jobs/{job}` → `200 ok` or `503 <reason>` (`missed run (due 03:30)`,
  `last run failed: …`, `not verified: newest object 3d old`, `tamper: hide marker`).
- `GET /health` → `200` if every enabled job is healthy, else `503` listing the failing
  jobs.
- Plain-text body, short, built for monitors that match on status or body text.
- Optional `BL_HEALTH_TOKEN`: when set, health endpoints need `?token=` or a bearer
  header; when unset they're open and reveal only job names and status (**Proposed — to
  confirm**: unset by default, documented as "set it if the server is reachable beyond
  your LAN").

### 6.6 Alerts

- Channels: generic **webhook** (JSON POST, optional HMAC signature header) and **ntfy**
  (topic URL + optional token). One alert on state change (ok → failing), one reminder
  per `realert_interval` (default 24 h), one recovery message.
- Events: run failed, run missed, not verified, tamper signal, agent revision outside
  range, verification itself failing (bad list key, provider error).

### 6.7 SQLite schema sketch

```
users(id, username UNIQUE, password_hash, role, created_at, last_login_at)
sessions(id, user_id, created_at, expires_at)
buckets(id, name, endpoint, region, key_id, key_secret_enc, created_at)
jobs(id, slug UNIQUE, name, enabled, token_hash, schedule, timezone, grace_s,
     schedule_override, created_at)
job_tiers(id, job_id, tier, bucket_id, expected_interval_s)
runs(id, job_id, run_id UNIQUE(job_id, run_id), status, tier, host, agent_version,
     api_revision, started_at, ended_at, next_run_at, bucket, object_key, bytes,
     content_hash, error, log_tail, received_at)
run_sources(id, run_pk, name, type, status, bytes, files)
verifications(id, job_id, tier, checked_at, newest_key, newest_bytes, newest_at,
              matched_run_pk, hide_markers, unknown_objects, status, detail)
alert_channels(id, type, url, secret_enc, enabled)
alert_events(id, job_id, kind, state, sent_at, channel_id, detail)
```

Migrations via Alembic from the first server release (the code-checkin standard's
migration check applies).

### 6.8 Log-tail redaction

**Proposed — to confirm (decision 7).** Redaction happens **on the agent**, before the
report is queued, so secrets never leave the host in a report:

- Keep at most the last 200 lines / 16 KiB.
- Replace the literal value of every secret the agent loaded (every `*_env` value) with
  `[REDACTED]`.
- Mask: URL userinfo (`scheme://user:pass@` → `scheme://[REDACTED]@`),
  `Authorization:` / `Bearer …` values, `AGE-SECRET-KEY-…`, PEM blocks, values of
  `KEY=…`/`TOKEN=…`/`SECRET=…`/`PASSWORD=…` pairs.
- Log lines never include file names from `files`/`dir` sources (only counts and
  sizes), so app content can't leak through the log tail.
- The server re-applies the generic patterns on receipt (defence in depth) and caps size.

### 6.9 The server's own backup

The server's SQLite is small and worth keeping (run history, job config). It runs an
`sqlite` source in its own agent (0.3), or, before then, writes a nightly
`VACUUM INTO` copy to an export dir that an agent ships with a `dir` source. The server
can verify its own job like any other; a separate external HTTP monitor on `/health`
covers "the server itself is down".

### 6.10 Deployment

- One container, one volume (`/data`: SQLite + server secret material), listens on
  HTTP 8080, meant to sit **behind a reverse proxy** (Traefik, Caddy, nginx) that does
  TLS. `BL_TRUSTED_PROXIES` sets which proxy addresses may supply `X-Forwarded-*`.
- Needs outbound HTTPS to the storage endpoint(s) and to alert targets; inbound only from
  agents, browsers and monitors.

---

## 7. Restore

### 7.1 `restore` command

```
backup-ledger-agent restore \
  --config agent.yml \
  --tier weekly --at latest            # or --object <key>, or --at 2026-12-01
  --identity /dev/stdin                # or a path; never read from config/env
  --to ./restore-out
```

- Needs a **read key** (`readFiles` + `listFiles`) supplied at run time
  (`BL_RESTORE_KEY_ID` / `BL_RESTORE_KEY` prompted or from env for that one command). It
  is never part of the agent's normal config. On B2 the operator can mint a short-lived
  key for the restore (`b2_create_key` takes a validity duration) and let it expire.
- Flow: list (if `--at`) → download → `age -d` with the supplied identity → verify every
  file against `manifest.json` → extract to `--to/<source-name>/` → print the
  per-source restore steps. With `--local` it restores from the local bundle copies
  instead (no network, no read key).
- Runs from the agent image or a workstation install; never needs the server.

### 7.2 Per-source steps it prints

| Source | Printed steps (shape) |
|---|---|
| `postgres` (`plain`) | create an empty DB owned by the app role → `psql -v ON_ERROR_STOP=1 -d <db> -f <dump>.sql` → start the app |
| `postgres` (`custom`) | `pg_restore --no-owner --role=<app role> -d <db> <dump>` |
| `sqlite` | stop the app → replace the DB file (remove stale `-wal`/`-shm`) → start |
| `files` | stop the app → copy the tree back over the data dir (or into a fresh volume) → fix ownership → start |
| `dir` | hand the file back to the app's own restore (e.g. upload the HA backup in its UI) |

The printed steps use the real names from the manifest (database, paths, versions,
`pg_dump` major used).

### 7.3 Restore-test procedure

Quarterly per job, and after any agent major upgrade:

1. Mint a short-lived read key; fetch the newest **weekly** object.
2. Restore into a throwaway stack (fresh volumes, no production network access).
3. Check the app starts and the data is recent (a known record, a recent commit).
4. Record the result; the server stores "last restore test" per job (set by an admin,
   0.3) and its health endpoint can warn when a test is overdue.
5. Delete the throwaway stack and let the read key expire.

---

## 8. Retention

All pruning is provider lifecycle, bounded below by object lock. On B2 and S3, default
retention is set **per bucket**, so each tier is a bucket.

### Worked example: 30 days of runs, 180 days of weeklies (B2)

| Bucket | Object Lock default | Lifecycle rule | Result |
|---|---|---|---|
| `backups-example-run` | 30 days, governance | prefix `""`: hide after 30 days, delete 1 day after hiding; cancel unfinished large files after 1 day | every run kept ≥ 30 days, gone around day 31–32 |
| `backups-example-weekly` | 180 days, compliance | prefix `""`: hide after 180 days, delete 1 day after hiding; cancel unfinished large files after 1 day | ~26 weeklies at any time |

- Lifecycle rules don't delete a locked version, so lock ≥ lifecycle age guarantees the
  floor even if a rule is misconfigured. (Whether B2 lifecycle **hides** a still-locked
  file early and then waits, or waits to hide, is **Unverified** — either way the version
  survives until the lock ends; prototype item.)
- Per-job retention in a shared bucket uses **per-prefix lifecycle rules**
  (`<job>/` prefix; on B2 overlapping rules take the smallest value per field, so don't
  combine a short bucket-wide rule with a longer job rule).
- **Lock mode:** governance on the run bucket (a break-glass key with
  `bypassGovernance` can clean up a garbage flood from a compromised host), compliance on
  weekly/long (nothing can shorten it, including a compromised provider account).
  **Proposed — to confirm.**

### A longer class (e.g. documents, 7 years)

- Enable the `long` tier for that job: first upload of each month → bucket
  `backups-example-long` with a default lock of 2557 days (7 years; B2 allows 1–3000
  days) and a lifecycle rule hiding at 2557 days.
- Cost check before enabling: monthly bundle size × 84 months stored.

### Cost sanity (B2 list price, verify at signup)

A 300 MB job: 30 runs + 26 weeklies ≈ 17 GB → well under a dollar a month. B2 has no
minimum storage duration (unlike providers that bill 90 days for every object).

---

## 9. Open decisions

Each is a proposed default for the maintainer to confirm or change.

| # | Decision | Proposed default | Why |
|---|---|---|---|
| 1 | YAML config + env secrets vs env-only | **YAML in git + secrets only via env** (`*_env` references); every field also has a `BL_…` env override | Source lists and excludes are structured and belong in review; secrets stay out of git. **Proposed — maintainer to confirm** |
| 2 | One bucket per job vs one bucket with prefix-restricted keys | **One bucket per tier** (run / weekly / long), **shared by all jobs**, with **per-job prefix-restricted write keys** (one per tier the job uses) and one list key per bucket for the server | Default lock is bucket-wide, so tiers must be buckets anyway. B2 prefix restriction limits `writeFiles` (and therefore hide) to the job's prefix, so one compromised host can't touch another job. Per-job buckets would multiply buckets and server keys for no extra isolation. **Proposed — maintainer to confirm** |
| 3 | Retention numbers per class | **Service state:** run 30 d (governance) + weekly 180 d (compliance). **Documents / long-horizon data:** add `long` monthly, 7 y (compliance). **Config-only jobs** (tiny): same as service state | Covers "noticed a problem a few weeks late" and half a year of history at negligible cost. **Proposed — maintainer to confirm** |
| 4 | Local copy beyond the last N | **v0.1: last 3 encrypted bundles in the agent's state volume only.** Later (0.3+): optional second destination `local_dir` (e.g. a NAS mount) with its own keep-N, still encrypted | The NAS copy is useful but is just another write target; keep 0.1 minimal. **Proposed — maintainer to confirm** |
| 5 | Agent schedule default | **No default — `schedule` is required for the scheduler; one-shot needs none.** Examples use a nightly time with `jitter: 10m` | A silent default would collide with hypervisor backup windows; forcing a choice is safer. **Proposed — maintainer to confirm** |
| 6 | Server auth beyond local accounts | **v1 local accounts only.** Later: trusted forward-auth header (opt-in, with trusted-proxy list), then OIDC | Local accounts are enough for a homelab and keep 0.2 small; header auth is easy to get wrong, so it's opt-in and later. **Proposed — maintainer to confirm** |
| 7 | Log-tail redaction rules | **Agent-side** redaction per §6.8 (last 200 lines / 16 KiB; literal secret values; URL userinfo, bearer/Authorization, age secret keys, PEM, `KEY=`-style pairs; no file names), re-applied on the server | Secrets must never leave the host in a report; the server pass is defence in depth. **Proposed — maintainer to confirm** |

---

## 10. Roadmap and prototype checks

### Prototype checks (before 0.1 code)

Run these by hand against a real B2 account (test buckets), with the exact key
capabilities the design uses. Record results in [decisions](decisions.md).

1. **Write-only upload over B2's S3 API.** Key: bucket-restricted, name-prefix
   restricted, `writeFiles` only. `PutObject` (single + multipart) succeeds;
   `ListObjectsV2`, `GetObject`, `HeadObject`, `HeadBucket`, `DeleteObject` with a
   version id all fail. Check whether the SDK (boto3 with current default checksums)
   needs `listAllBucketNames` or other extras just to start, and whether
   `DeleteObject` without a version id **hides** the file (B2 maps delete-by-name to
   `writeFiles`) — document it as a known agent capability.
2. **Lifecycle + default lock per bucket.** Bucket with Object Lock, default retention
   1 day (test), lifecycle hide after 1 day / delete 1 day after hide. Upload, watch it
   for 3–4 days: locked version can't be deleted with an admin key before expiry; it is
   gone after. Confirm what the lifecycle does to a still-locked file.
3. **List-only key.** `listFiles` only, bucket-restricted: `ListObjectVersions` works and
   shows hide markers; `GetObject` fails.
4. **Home Assistant scheduled backups in a container install.** Automatic backups
   configured in the UI run on schedule in a container install; where the files land;
   file naming; whether a read-only mount of that folder is enough for the `dir` source.
5. **pg_dump determinism.** Two `plain` dumps of an idle database a day apart hash the
   same.
6. **SQLite `.backup` from a read-only mount** of a WAL database (for 0.3).
7. **PVE notification webhook** (for "later"): the webhook target (added around PVE 8.3)
   can POST a vzdump job result to an arbitrary URL with a secret in a header.

### Phases (each becomes a build handoff prompt; not written yet)

| Version | Scope | First user |
|---|---|---|
| **0.1** | Agent: `postgres`, `files`, `dir` sources; manifest + skip-unchanged; `age`; S3 `PutObject` (B2 reference); run/weekly tiers; local keep-N; `/healthz` + `/status`; built-in scheduler + `run --once`; report outbox (sends if `report.url` is set, server not required). CI per the code-checkin standard for the agent image. | A Forgejo stack (Postgres + data dir) |
| **0.2** | Server: users, jobs + tokens, report API, bucket verification with list-only keys, missed-run detection, jobs/job/run UI, per-job + overall health endpoints. Server image + Alembic. | Same jobs, now reporting |
| **0.3** | `sqlite` source, webhook + ntfy alerts, `restore` command (+ `--local`), restore-test tracking, optional `local_dir` second destination, `long` tier | Home Assistant, Paperless-style document stacks |
| **Later** | PVE/PBS notification webhooks so guest backups show in the same table; more provider recipes tested (S3, R2, MinIO); forward-auth then OIDC; server-side anomaly checks on sizes | — |
