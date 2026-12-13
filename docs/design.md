# backup-ledger — design

**Status:** planning, under review. No code. Version `0.0.0`.
Companion docs: [threat model](threat-model.md), [providers](providers.md),
[decisions](decisions.md).

Items marked **Proposed — to confirm** are defaults awaiting the maintainer's sign-off.
Items marked **Unverified** are provider, app or tool behaviour that has to be proven by
a prototype check (see [Prototype checks](#prototype-checks)) before code relies on it.

## Contents

1. [Goals and non-goals](#1-goals-and-non-goals)
2. [Architecture](#2-architecture)
3. [Repo layout and versioning](#3-repo-layout-and-versioning)
4. [Agent](#4-agent)
5. [Report API](#5-report-api)
6. [Server](#6-server)
7. [Operator tooling: restore and keys](#7-operator-tooling-restore-and-keys)
8. [Retention](#8-retention)
9. [Open decisions](#9-open-decisions)
10. [Roadmap and prototype checks](#10-roadmap-and-prototype-checks)

---

## 1. Goals and non-goals

### Goals

- **Off-site copies that survive a compromised host.** Whoever owns the backed-up host
  can stop new backups, but can't read, delete or overwrite the ones already shipped.
- **One agent image for every service**, deployed as one sidecar per service and
  configured per deployment. A small set of **source primitives** (Postgres, MySQL,
  SQLite, a directory tree, files an app already exports, an app's backup API) covers
  the common cases; **recipes** turn them into one-line presets per app; a **`command`
  source** covers everything else with an operator-provided script.
- **Know, don't hope.** A central server that shows the status of every job,
  independently checks the bucket, notices missed runs, alerts on failures, and exposes
  health endpoints any monitor can poll.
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
  admin/restore storage keys. backup-ledger only ever sees public keys and narrow keys
  at run time. (The operator-side key helper in §7.4 uses the admin key on the
  operator's workstation; nothing that runs in the lab ever holds it.)
- **Not bulk-media backup.** Photo libraries and multi-terabyte NAS shares belong to
  tools built for that (e.g. a NAS vendor's own cloud backup).
- **No orchestration of other containers.** No Docker socket, no `docker exec`, no
  stopping or pausing apps.

---

## 2. Architecture

```mermaid
flowchart LR
  subgraph host["Backed-up host (untrusted after compromise)"]
    app[(App data / DB / API)]
    agent["agent sidecar<br/>primitives + recipes<br/>age public key<br/>write-only key per tier<br/>report token"]
    script["command script (:ro)<br/>scrubbed env"]
    app -- "pg_dump / mysqldump / SQLite backup API / RO mount / app API" --> agent
    script -- "BL_OUTPUT_DIR" --> agent
  end
  subgraph provider["S3-compatible provider"]
    run[("bucket: run tier<br/>default lock short<br/>lifecycle")]
    weekly[("bucket: weekly tier<br/>default lock long<br/>lifecycle")]
  end
  subgraph srv["Server host"]
    proxy["reverse proxy<br/>TLS + forward-auth (UI only)"]
    server["server<br/>list-only keys<br/>token hashes<br/>SQLite (history only)"]
    proxy --> server
  end
  op(["Operator workstation<br/>age identity, restore key,<br/>admin key + key helper<br/>(offline)"])
  mon(["Monitor<br/>(Uptime Kuma, etc.)"])

  agent -- "PutObject every run" --> run
  agent -- "PutObject, same bundle, first run of week" --> weekly
  agent -- "POST /api/v1/reports" --> proxy
  server -- "ListObjectVersions" --> run
  server -- "ListObjectVersions" --> weekly
  mon -- "GET /health/jobs/{job}" --> proxy
  server -- "webhook / ntfy" --> op
  op -. "keys create: admin key, rare" .-> provider
  op -. "restore: read key + identity at run time" .-> provider
```

### Actors

| Actor | Runs where | Trust | Credentials it holds |
|---|---|---|---|
| Agent | one sidecar per service, next to the app | **untrusted after compromise** | `age` recipient(s) (public), write-only key per tier, report token |
| `command` script | inside the agent container, as the agent's user | as trusted as the operator who wrote it; untrusted output | only the env vars its source lists (§4.2.3) |
| Provider | off-site | trusted to honour object lock | — |
| Server | any host, behind a reverse proxy | trusted to report honestly, not trusted with data | list-only key per bucket, report-token hashes (both from its config/env) |
| Operator | a person, on a trusted workstation | root of trust | `age` identity, an admin key (bucket setup, key helper), a restore (read) key — all offline |

### Flows

- **Data:** app → agent (collect) → staging dir → bundle → `age` → `PutObject` → bucket.
  Data never passes through the server.
- **Control:** agent → server report (claim). Server → provider listing (evidence).
  Server → monitor (health) and → operator (alerts).
- **Provisioning:** operator workstation → provider (key helper mints per-job write
  keys) and → server config (report-token hash). Rare, manual, offline key.
- **Pruning:** provider lifecycle rules only, bounded below by object lock.

---

## 3. Repo layout and versioning

```
backup-ledger/
├── backup_ledger/
│   ├── common/        # config models, manifest + report schemas, API revision, redaction, version
│   ├── agent/         # bundle, crypto (age), upload (S3), scheduler, outbox, healthz, restore, cli
│   │   └── sources/   # primitive registry (entry-point group) + built-in primitives
│   ├── ops/           # operator CLI: token new, keys create (workstation only)
│   └── server/        # app, config, db + migrations, verify, missed-run, alerts, health, ui templates
├── recipes/           # <app>.yml presets, validated against the schema in CI
├── docker/
│   ├── agent.Dockerfile
│   └── server.Dockerfile
├── examples/          # compose snippets + annotated agent configs (validated in CI)
├── tests/
├── docs/
├── VERSION            # bare semver, shared by both images
└── pyproject.toml
```

- **One package, entry points per role**: `backup-ledger-agent`, `backup-ledger-server`
  (`python -m backup_ledger.agent` / `.server`) and the operator CLI `backup-ledger`
  (§7.4). `common/` holds everything the sides must agree on (report schema, manifest
  schema, API revision), so the wire contract lives in one file.
- **Two images, one version.** Both images are built from the same commit and tagged
  with the same `VERSION`. A release publishes both or neither. Recipes ship inside the
  agent image, so a recipe's version is the image version.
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
  A-)V: report status=running (best-effort, sent once, not queued)
  A->>A: collect each source into staging/
  A->>A: build manifest.json (per-file SHA-256)
  A->>A: tar + zstd + age into one local bundle file
  A->>P: PutObject to the run bucket (multipart if large)
  opt first upload of the ISO week (or month, if long is enabled)
    A->>P: PutObject of the same file to the weekly (long) bucket
  end
  A->>A: keep last N local bundles, clean staging/, update state.json, /healthz
  A->>V: report final status (queued, retried)
```

1. **Start.** Generate `run_id` (UUID). Take a file lock in the state dir so two runs
   never overlap. Decide the **tiers**: always `run`; plus `weekly` if no weekly upload
   has succeeded yet in this ISO week (from local state); plus `long` (if enabled) on
   the same rule per calendar month. If the state is lost, the agent uploads a weekly —
   an extra weekly is harmless; a missing one isn't.
2. **Collect.** Each source writes into `staging/<source-name>/`. A source failure fails
   the run (no partial bundles are shipped) unless that source has `optional: true`, in
   which case it's a warning.
3. **Manifest.** Hash every collected file (SHA-256) and build `manifest.json` (§4.3).
4. **Bundle + encrypt.** `tar` → `zstd` → `age`, streamed into one file in `local.path`.
   That file is the local copy and the upload source.
5. **Upload.** `PutObject` (multipart if large) of that file to every tier bucket chosen
   in step 1. **Every scheduled run uploads**; there's no skip-if-unchanged (storage is
   negligible, §8). The run succeeds only if every upload succeeds. The weekly (long)
   tier is marked done in state only after its upload returns 200, so a failed weekly
   upload is retried on the next run.
6. **Local copy.** Prune `local.path` to the last `local.keep` bundles.
7. **Report** (§5), update `/healthz`, clean staging.

Disk: staging needs free space roughly equal to one uncompressed bundle, plus one
compressed, encrypted bundle in `local.path`. The agent checks free space before
collecting and fails early with a clear error.

### 4.2 Sources

Sources have three layers. Operators should reach for them in this order: **a built-in
primitive if one fits, a recipe if one exists, and `command` for everything else.**

#### 4.2.1 Source primitives

Primitives are code and are kept few. Each one describes *how* data is reached, not
which app it belongs to.

| Primitive | Purpose | Config fields | Examples it covers |
|---|---|---|---|
| `postgres` | `pg_dump` over the network as a **read-only role** (e.g. a role granted `pg_read_all_data`, PostgreSQL 14+) | `host`, `port` (5432), `database`, `user`, `password_env`, `pg_major` (client to use), `format` (`plain` default, or `custom`), `extra_args` | Forgejo, Gitea, Immich, Paperless, *arr apps on Postgres |
| `mysql` | `mysqldump` / `mariadb-dump` over the network as a read-only user, `--single-transaction` | `host`, `port` (3306), `database`, `user`, `password_env`, `flavor` (`mysql` / `mariadb`), `extra_args` | Gitea and Nextcloud on MySQL/MariaDB |
| `sqlite` | online backup using the SQLite backup API from a mounted DB file | `path` (on a mount), `busy_timeout` | *arr apps (default DB), Gitea/Forgejo on SQLite, small apps |
| `files` | tar a directory from a **read-only** mount | `path`, `exclude` (globs), `one_file_system` (true), `follow_symlinks` (false) | config folders, data dirs |
| `dir` | ship files an app already produced | `path`, `include` (glob), `select` (`newest` default, or `new_since_last`), `min_age` (seconds the file must be unchanged, default 120) | HA backups, *arr scheduled backups |
| `http` | call an app API to trigger a backup (API key from env), wait for a stable file in a mounted folder, then ship it like `dir` | `url`, `method`, `body`, `headers`, `api_key_env`, `api_key_header`, plus the `dir` fields for the folder to watch, `timeout` | *arr `POST /api/v3/command {"name":"Backup"}` (**Unverified**) |
| `command` | run an operator-provided script mounted into the container; it writes into an output dir; on success the agent bundles that dir | `run`, `timeout`, `env`, `restore_notes` (§4.2.3) | anything the others don't cover |

Primitive notes:

- **`postgres`:** `pg_dump` refuses servers newer than its own major and can dump older
  servers (back to 9.2), so `pg_major` must be ≥ the server's major; the agent checks
  `server_version` first and fails with a clear message. The image ships several PGDG
  client majors side by side. `plain` is the default format because it restores with
  `psql` on any newer major.
- **`mysql`:** the read-only user needs at least `SELECT`, `SHOW VIEW`, `TRIGGER` and
  `EVENT`; `--single-transaction` gives a consistent InnoDB snapshot without
  `LOCK TABLES`, and `--no-tablespaces` avoids needing `PROCESS`. The exact grant set,
  and which client (`mysqldump` vs `mariadb-dump`) works against which server versions,
  are **Unverified** (prototype check 7).
- **`sqlite`:** the mount must allow the SQLite lock/WAL files; read-only mounts may not
  work with WAL databases (**Unverified** — prototype check 5).
- **`files`:** live copy, no app quiesce. Good for config and append-mostly data (git
  repos, attachments). A file changing mid-read is logged and retried once.
- **`dir`:** for app-native exports (e.g. Home Assistant's own backups). The app owns its
  local retention; the agent never deletes from `path`.
- **`http`:** the agent makes the one API call, then waits (up to `timeout`) for a new
  file in the watched folder that's been unchanged for `min_age`, and ships it. The API
  key comes from the env var in `api_key_env`. Endpoint, payload, where the file lands
  and how long it takes are app-specific and **Unverified** for every app until its
  prototype check passes (check 6 for the *arr apps).

Each source has a `name` (unique in the job) and optional `optional: true`. Passwords
and API keys come from env vars named in `*_env` fields, never from the YAML.

**Primitive interface (design contract, not code).** Each primitive provides:

- a config schema (validated at load time, so a bad config fails before the first run);
- `collect(staging_dir) -> files + meta` — writes into its own `staging/<source-name>/`
  and returns the file list and a small `meta` object that goes into the manifest
  (versions, database name, root path, …);
- `restore_steps(meta) -> text` — the steps `restore` prints for this source (§7.2),
  using the real names from `meta`.

Primitives are registered through a Python **entry-point group**
(`backup_ledger.sources`), so a third-party package can add a source without forking:
build `FROM backup-ledger-agent`, `pip install` the package, and its type name becomes
usable in config. A third-party primitive runs **inside the agent process with the
agent's full environment** (storage keys, report token); it is as trusted as the agent
itself. That's different from `command`, which gets a scrubbed environment.

**Why no `docker exec` source** (e.g. `forgejo dump`): it needs the Docker socket, which
is root on the host. Apps that have a native dump either schedule it themselves (then use
`dir`), expose it through an API (`http`), or the agent reaches the same data via
`postgres`/`mysql`/`sqlite` + `files`.

#### 4.2.2 Recipes

A **recipe** is a YAML preset shipped in the repo (planned path `recipes/<app>.yml`;
any helper scripts it needs live in the image under
`/usr/share/backup-ledger/scripts/`). A recipe expands into one or more sources with
app-appropriate paths, excludes and settings, and takes a small set of `params`.

- A job uses `recipe: <name>` plus `params`. Any field the recipe sets can be overridden
  in the job config under `overrides:`, keyed by source name (maps merge; lists, such as
  `exclude`, are replaced, not appended). A job can also list extra `sources:` next to
  the recipe; a name collision is a config error.
- Params are plain string substitution (`${param}`) into string fields. No conditionals
  or loops: if an app needs logic, that's a new primitive or a `command` script.
- `backup-ledger-agent config show` prints the fully expanded config, so what a recipe
  does is always reviewable.
- The manifest records the recipe name; the image version pins the recipe version.
- **Supporting a new app means adding a recipe and an example compose snippet, with no
  code change.** Build phase: CI validates every file in `recipes/` against the config
  schema, expanded with its default params, alongside the `examples/` validation.

Recipe file shape (illustrative; paths **Unverified**):

```yaml
# recipes/sonarr.yml
name: sonarr
description: Sonarr config dir with its SQLite database (default install).
params:
  config_path: /source/config      # read-only mount of Sonarr's config dir
sources:
  - name: db
    type: sqlite
    path: ${config_path}/sonarr.db
  - name: config
    type: files
    path: ${config_path}
    exclude: ["*.db", "*.db-wal", "*.db-shm", "logs/**", "MediaCover/**", "Backups/**"]
restore_notes: |
  Stop Sonarr, restore db/ and config/ into the config dir, start Sonarr.
```

Job usage, Sonarr:

```yaml
job: sonarr
schedule: "0 4 * * *"
recipe: sonarr
params:
  config_path: /source/config
# encryption / destination / report as in §4.10
```

Job usage, Forgejo on Postgres, with an override:

```yaml
job: forgejo
schedule: "30 3 * * *"
recipe: forgejo-postgres
params:
  db_host: db
  database: forgejo
  db_user: backup_ro
  password_env: PG_BACKUP_PASSWORD
  pg_major: "17"
  data_path: /source/data
overrides:
  data:
    exclude: ["log/**", "queues/**", "indexers/**", "tmp/**", "packages/**"]
```

**Planned 0.1 recipes:** `forgejo-postgres`, `gitea-postgres`, `home-assistant`,
`sonarr`, `radarr`. Every path, file name, exclude and app behaviour in them is
**Unverified** until the prototype checks (4, 5, 6, 8) pass; the recipes ship only once
their check is recorded in [decisions](decisions.md). When `http` lands (0.3), the
*arr recipes may gain an API-triggered variant that ships the app's own backup zip.

#### 4.2.3 The `command` source

For anything the primitives and recipes don't cover, the operator mounts a script and
the agent runs it.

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

- **Inputs the script gets:** `BL_OUTPUT_DIR` (an empty `staging/<source-name>/`, also
  the working directory), `BL_JOB`, `BL_RUN_ID`, and **only** the env vars listed in
  `env:` — plus a minimal fixed base (`PATH`, `HOME` pointing at a temp dir, `TZ`,
  `LANG`). stdin is `/dev/null`.
- **Success:** exit 0 **and** at least one file in `BL_OUTPUT_DIR`.
- **Failure:** a non-zero exit, a timeout (the whole process group is killed), or empty
  output. The run fails and nothing is uploaded; the last lines of stderr (at most 20
  lines / 2 KiB), after redaction (§5.5), become the reported error. `optional: true`
  downgrades the failure to a warning, as for any source.
- **Guardrails:**
  - **Scrubbed environment — the most important guardrail.** The script never sees the
    storage keys, the report token or other sources' secrets. The agent refuses a config
    whose `env:` lists one of its own credential variables (any `key_env`, `key_id_env`,
    `token_env` it uses) or an `AGE-SECRET-KEY-` value. Because the script runs as the
    same user, the scrub only holds if the script can't read the agent's process
    environment or memory: the agent runs as PID 1 itself (no wrapper shell holding the
    env) and marks itself non-dumpable (`PR_SET_DUMPABLE=0`) before starting any script,
    which makes `/proc/<agent>/environ` and `/proc/<agent>/mem` unreadable to same-uid
    processes. That this actually holds in the image is **Unverified** (prototype
    check 9). Even if it failed, the script would gain only the agent's own write-only
    rights — the compromised-host position in the threat model — never read, list or
    delete.
  - The script runs as the agent's **non-root user**, with the configured **timeout**.
  - The agent **warns** at startup if the script file (or its directory) is writable by
    the agent's user; mount it `:ro`.
  - stdout is discarded; stderr is kept only for the redacted error string.
- **Toolbox.** The script can use only what the image ships. The fixed toolbox is:
  `sh`, `bash`, `curl`, `jq`, `sqlite3`, `pg_dump` (several majors), `mysqldump`, `tar`,
  `gzip`, `zstd`. To add tools, build `FROM backup-ledger-agent` and install them;
  that's the supported extension route.
- **Restore.** `restore` extracts the output dir and prints `restore_notes` (or, if
  unset, "restore notes not provided for this source").

Rule of thumb, again: **primitive if one fits, recipe if one exists, `command` for
everything else.**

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
  "tiers": ["run", "weekly"],
  "created_at": "2026-12-14T03:00:12Z",
  "agent_version": "0.1.0",
  "api_revision": 1,
  "recipe": "forgejo-postgres",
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

- The per-file SHA-256 proves integrity at restore: `restore` checks every extracted
  file against it.
- **Object key:** `<job>/<tier>/<YYYY>/<MM>/<YYYYMMDDTHHMMSSZ>-<run_id[:8]>.tar.zst.age`.
  The short run id keeps two runs in the same second (a manual `run --once` next to a
  scheduled one) from colliding, and the run and weekly copies of one bundle share the
  same name under different tier prefixes. No content hash, hostnames, file names or
  other plaintext detail beyond job name and time — the object listing is visible to the
  server and to anyone holding a list key.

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
- Uploads come from the local bundle file (§4.1), so the same ciphertext can go to more
  than one tier bucket, and a failed upload can be retried without collecting again.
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

- **`run`** — every run. Short lock, short lifecycle.
- **`weekly`** — the first run of each ISO week **also** uploads the same bundle here.
  Long lock, long lifecycle.
- Optional **`long`** — the first run of each month also uploads here, for data classes
  that need years (documents, metering). Off by default.

Because the week's first bundle goes to **both** the run and weekly buckets, the run
tier never has a gap: its newest object is always one schedule interval old at most,
which keeps verification a single rule per tier (§6.3). The cost is one extra copy of
one bundle per week in the short-lived run bucket.

Default object lock is a **bucket** setting on B2 and S3 (not per prefix), so each tier
is its **own bucket** with its own default retention. See [§8](#8-retention) and
[providers](providers.md).

### 4.7 Local retention

`local.path` (default `/state/bundles`) keeps the last `local.keep` (default 3) encrypted
bundles. They are the fastest restore source and need no network. With `keep: 0` the
bundle is deleted after a successful upload. The agent prunes only its own local copies,
never anything remote.

### 4.8 `/healthz`

The agent serves `GET /healthz` on `HEALTH_PORT` (default 8080):

- `200 ok` when the last run succeeded and is younger than `health.max_age` (default 2 ×
  the schedule interval, computed from the cron expression).
- `503 <reason>` otherwise, e.g. `last run failed: postgres: connection refused`,
  `last success 31h ago`, `starting`.
- `GET /status` returns the same verdict plus last run, last upload, last error and
  report-queue depth as JSON.

This works with no server at all, so a plain HTTP monitor is enough for a minimal setup.

### 4.9 Scheduling and deployment modes

| Mode | How | Use when |
|---|---|---|
| **Sidecar** (primary) | One agent container in each app's compose stack, built-in scheduler (`schedule:` cron expression, `TZ`), sources reach the app over the stack network and read-only volume mounts | The app runs in compose |
| **Standalone scheduled** | Same container on its own, mounting the paths / reaching the DB over the network | The app isn't in compose |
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

The `BL_*_KEY*` and `BL_REPORT_TOKEN` values are what the key helper (§7.4) prints as an
`.env` block.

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

Full annotated example, Forgejo-like stack (Postgres + files, written out without a
recipe so every field is visible; `recipe: forgejo-postgres` in §4.2.2 expands to the
same sources):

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

Recipe-based job, Sonarr (the `encryption`, `destination` and `report` blocks are the
same shape as above and are omitted from the next examples):

```yaml
job: sonarr
schedule: "0 4 * * *"
recipe: sonarr
params:
  config_path: /source/config     # read-only mount of Sonarr's config dir
```

```yaml
# compose: next to the sonarr service
  backup:
    image: ghcr.io/crzykidd/backup-ledger-agent:0
    volumes:
      - ./backup/agent.yml:/config/agent.yml:ro
      - ./sonarr-config:/source/config:ro
      - backup-state:/state
```

Home Assistant-like stack (`recipe: home-assistant` wraps this `dir` source):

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
```

Home Assistant notes (**Unverified** — prototype check 4): HA has scheduled automatic
backups configured in its UI since 2025.1, and they are encrypted with HA's own backup
key by default. In a container install the local backups are expected under the config
dir's `backups/` folder; confirm the path and that HA's schedule runs in a container
install. HA's encryption is kept (defence in depth); keep HA's emergency kit with the
`age` identity, or restore needs both.

`command` source, an app with an export script:

```yaml
job: example-app
schedule: "45 2 * * *"
sources:
  - name: export
    type: command
    run: /scripts/backup.sh
    timeout: 30m
    env: [APP_API_KEY]
    restore_notes: |
      Upload export/*.zip in the app's Settings → Backup → Restore.
```

```yaml
# compose
  backup:
    image: ghcr.io/crzykidd/backup-ledger-agent:0
    environment:
      APP_API_KEY: ${APP_API_KEY}
      # storage keys and report token as in the sidecar example; the script never sees them
    volumes:
      - ./backup/agent.yml:/config/agent.yml:ro
      - ./backup/scripts:/scripts:ro      # read-only: the agent warns if the script is writable
      - backup-state:/state
```

```sh
#!/bin/sh
# backup/scripts/backup.sh — writes into $BL_OUTPUT_DIR, exits non-zero on failure
set -eu
curl -fsS -H "X-Api-Key: $APP_API_KEY" \
  -o "$BL_OUTPUT_DIR/export.zip" http://app:8080/api/export
```

---

## 5. Report API

Reports are the central status feed. Base path `/api/v1`. JSON. TLS terminated by the
reverse proxy.

### 5.1 Endpoints

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `/api/v1/meta` | none | `{"version": "0.2.0", "api_revision": 1, "accepts": {"min": 1, "max": 1}}`; also sent as `X-Backup-Ledger-API-Revision` on every response |
| `POST` | `/api/v1/reports` | agent token | Create or update a run (idempotent on `run_id`) |
| `GET` | `/health` | health token (optional) | Overall health (§6.5) |
| `GET` | `/health/jobs/{job}` | health token (optional) | Per-job health |
| `GET` | `/healthz` | none | Server liveness only |

These paths use their own auth and must **bypass** the proxy's forward-auth (§6.1).

### 5.2 Auth and token issuance

**Proposed — to confirm.**

- Each job has **one report token**: 256 random bits, minted **on the operator's side**
  by `backup-ledger token new --job <job>` (0.2) or as part of
  `backup-ledger keys create` (§7.4, 0.3). The command prints the token (for the
  sidecar's `.env`) and its SHA-256 hash (for the server config). No slow hash is needed
  for a high-entropy token.
- The **server only ever sees the hash**, in its config file (§6.1):
  `jobs: {forgejo: {token_sha256: "…"}}`. It never generates, stores or displays a
  plaintext token.
- The token is **bound to one job**: the hash entry is keyed by job name, and a report
  whose `job` doesn't match the token's job is rejected (`403`). A stolen token can only
  write reports for its own job.
- **Jobs self-register** on their first valid report: the server creates the job's
  record (schedule, tiers, buckets) from that report. The config entry only says "a job
  with this name and this token may report".
- Rotation: mint a new token, replace the hash in the server config, reload the server
  (`SIGHUP` or restart), update the sidecar's env.
- `Authorization: Bearer <token>`.

### 5.3 Payload

```json
{
  "api_revision": 1,
  "job": "forgejo",
  "run_id": "6f1c2c8e-…",
  "status": "success",            // running | success | failed
  "host": "app-host-1",
  "agent_version": "0.1.0",
  "recipe": "forgejo-postgres",   // or null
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
    "bytes": 301223344,           // encrypted size as uploaded
    "uploads": [                  // one per tier this run uploaded to; empty if it failed before upload
      {"tier": "run", "bucket": "backups-example-run",
       "object_key": "forgejo/run/2026/12/20261214T030012Z-6f1c2c8e.tar.zst.age", "etag": "…"},
      {"tier": "weekly", "bucket": "backups-example-weekly",
       "object_key": "forgejo/weekly/2026/12/20261214T030012Z-6f1c2c8e.tar.zst.age", "etag": "…"}
    ]
  },
  "error": null                   // short redacted string when status=failed or a source warned (§5.5)
}
```

Source `status` is `ok`, `warning` (an `optional: true` source failed) or `failed`.

### 5.4 Semantics

- **Idempotency:** `(job, run_id)` is unique. A repeat `POST` with the same `run_id`
  updates that run (`running` → final); a retried final report is a no-op. Responses:
  `201` created, `200` updated, `409` if a final status is replaced by a different final
  status.
- **Revision mismatch:** `426` with `{"accepts": {"min": …, "max": …}}`. The agent keeps
  the report queued.
- **Outbox on the agent:** only **final** reports are queued. The `running` report is
  sent once, best-effort, and dropped on any error. Each final report is written to
  `/state/outbox/<run_id>.json` before sending and deleted on `2xx`/`409`. Delivery
  retries with exponential backoff (30 s → 1 h cap) for up to 7 days; the outbox keeps
  at most 200 entries (oldest dropped first, logged).
- **A backup never fails because the server is down.** A report failure never changes
  the run's result, and the agent runs fine with no `report:` block at all.
- **The report is a claim.** Nothing in it is trusted as proof of a backup. The server
  uses it to know *what to look for*; the listing decides whether it's verified.

### 5.5 Error-string redaction

**Proposed — to confirm (decision 7).** Reports carry no log tail, only a short `error`
string (at most 2 KiB). It's redacted **on the agent**, before the report is queued, so
secrets never leave the host in a report. The same rules apply to `command` stderr and
to the agent's own logs:

- Replace the literal value of every secret the agent loaded (every `*_env` value) with
  `[REDACTED]`.
- Mask URL userinfo (`scheme://user:pass@` → `scheme://[REDACTED]@`),
  `Authorization:` / `Bearer …` values, `AGE-SECRET-KEY-…`, PEM blocks, and values of
  `KEY=…`/`TOKEN=…`/`SECRET=…`/`PASSWORD=…`-style pairs.
- Error strings never include file names from `files`/`dir` sources (only counts and
  sizes).
- The server re-applies the generic patterns on receipt (defence in depth) and caps size.

---

## 6. Server

The server is the central status page: one row per job, failure alerts, and health
endpoints. It's deliberately small in v1.

### 6.1 Access control and configuration

- **No user accounts in v1.** No users, sessions, password hashing, CSRF or roles. The
  web UI is **read-only** and is meant to sit **behind the reverse proxy's forward-auth**
  (Authelia, Authentik, oauth2-proxy, …) **or** be reachable only on the LAN. This is
  the server's access control; the docs and examples say so plainly. A read-only UI has
  no state-changing browser requests, so there's nothing for CSRF to abuse.
- Forward-auth covers the UI paths only. The agent and monitor paths (`/api/v1/*`,
  `/health*`, `/healthz`) carry their own tokens and must bypass it; the examples show
  this for Traefik and Caddy.
- **Admin actions are a config file and a CLI**, not UI buttons. `server.yml` (mounted
  read-only, reloaded on `SIGHUP` or restart) holds:

```yaml
buckets:                          # list-only keys, secrets from env
  - name: backups-example-run
    endpoint: https://s3.us-west-004.backblazeb2.com
    region: us-west-004
    key_id_env: BL_LIST_RUN_KEY_ID
    key_env: BL_LIST_RUN_KEY
  - name: backups-example-weekly
    endpoint: https://s3.us-west-004.backblazeb2.com
    region: us-west-004
    key_id_env: BL_LIST_WEEKLY_KEY_ID
    key_env: BL_LIST_WEEKLY_KEY
jobs:                             # who may report; jobs self-register on first report
  forgejo:
    token_sha256: "3b1f…"
  sonarr:
    token_sha256: "9c0a…"
    schedule_override: "0 4 * * *"   # optional, e.g. before the first report
    enabled: true
alerts:
  - type: ntfy
    url: https://ntfy.example.com/backups
    token_env: BL_NTFY_TOKEN
  - type: webhook
    url: https://hooks.example.com/backup-ledger
    secret_env: BL_WEBHOOK_SECRET    # HMAC signature header
health:
  token_env: BL_HEALTH_TOKEN         # optional, §6.5
```

- Rotate a token: edit its hash and reload (§5.2). Override a schedule: edit
  `schedule_override`. Test alerts: `backup-ledger-server alerts test`. Record a restore
  test (0.3): `backup-ledger-server restore-test record --job <job>`.
- Later: local accounts, then OIDC (§10).

### 6.2 UI pages

All read-only.

| Page | Shows |
|---|---|
| **Jobs** (home) | One row per job: name, status badge, last success, last run (result), newest object size, next due, **verified** (✓ / ✗ / pending, with age), last error |
| **Job detail** | Config summary from the latest report (recipe, sources, schedule, tiers), run history (paged), verification history per tier, health endpoint URL |
| **Run detail** | Timeline, per-source status and sizes, object keys per tier, agent version, redacted error |
| **Buckets** | Endpoint, bucket, list-key id (secret never shown), last listing time/result |
| **Alerts** | Configured channels (secrets never shown), recent alert events |

### 6.3 Bucket verification

- The server holds a **list-only key per bucket** (B2: `listFiles` only, bucket
  restricted; see [providers](providers.md)), from env vars named in `server.yml`. Keys
  are never written to the database.
- Every `verify_interval` (default 1 h) and shortly after each final report, for each
  job and tier it runs `ListObjectVersions` under `<job>/<tier>/` and records: newest
  object key, size, last-modified, and any **hide/delete markers**. It only lists
  buckets named in its config; a report naming another bucket is "not verified: no list
  key for bucket".
- A job/tier is **verified** when all of these hold:
  1. the object named in the newest successful report exists as the **current** (not
     hidden) version,
  2. its size equals the reported encrypted size,
  3. the newest object in the tier is younger than the tier's expected interval plus
     grace: `run` = the schedule interval + grace (§6.4); `weekly` = 8 days; `long` =
     32 days. Every run uploads to `run`, and the week's first bundle goes to both `run`
     and `weekly` (§4.6), so no tier has a planned gap.
- **Tamper signals** raise an alert even when the newest object is fine: a new
  hide/delete marker under the job's prefix (a write-only key on B2 can hide files by
  name — it can't delete locked versions, but hiding is a red flag), an object the agent
  never reported, or an object far larger than the job's recent sizes.
- What verification does **not** prove: that the ciphertext decrypts or that the dump is
  restorable. That's the restore test (§7.3).

### 6.4 Missed-run detection

- Expected schedule comes from the agent's reports (`schedule`, `timezone`,
  `next_run_at`); `schedule_override` in `server.yml` replaces it per job (useful before
  the first report).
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

- Channels (from `server.yml`): generic **webhook** (JSON POST, optional HMAC signature
  header) and **ntfy** (topic URL + optional token). One alert on state change (ok →
  failing), one reminder per `realert_interval` (default 24 h), one recovery message.
- Events: run failed, run missed, not verified, tamper signal, agent revision outside
  range, verification itself failing (bad list key, provider error).

### 6.7 SQLite schema sketch

The database holds history and derived state only; no secrets (list keys, token hashes
and alert secrets live in `server.yml` and env).

```
jobs(id, slug UNIQUE, enabled, schedule, timezone, grace_s, recipe,
     first_seen_at, last_report_at)
job_tiers(id, job_id, tier, bucket, expected_interval_s)
runs(id, job_id, run_id UNIQUE(job_id, run_id), status, host, agent_version,
     api_revision, started_at, ended_at, next_run_at, bytes, error, received_at)
run_uploads(id, run_pk, tier, bucket, object_key, etag)
run_sources(id, run_pk, name, type, status, bytes, files)
verifications(id, job_id, tier, checked_at, newest_key, newest_bytes, newest_at,
              matched_run_pk, hide_markers, unknown_objects, status, detail)
bucket_checks(id, bucket, checked_at, status, detail)
alert_events(id, job_id, kind, state, sent_at, channel, detail)
restore_tests(id, job_id, tested_at, result, note)          -- 0.3
```

Migrations via Alembic from the first server release (the code-checkin standard's
migration check applies).

### 6.8 The server's own backup

The server's SQLite is small (run history only; everything needed to rebuild the server
is in `server.yml` and env). A sidecar agent can ship it with the `sqlite` source from
the start, or the server writes a nightly `VACUUM INTO` copy to an export dir that an
agent ships with a `dir` source. The server can verify its own job like any other; a
separate external HTTP monitor on `/health` covers "the server itself is down".

### 6.9 Deployment

- One container, one volume (`/data`: SQLite), plus `server.yml` mounted read-only.
  Listens on HTTP 8080, meant to sit **behind a reverse proxy** (Traefik, Caddy, nginx)
  that does TLS and forward-auth for the UI. `BL_TRUSTED_PROXIES` sets which proxy
  addresses may supply `X-Forwarded-*`.
- Needs outbound HTTPS to the storage endpoint(s) and to alert targets; inbound only from
  agents, browsers (through the proxy) and monitors.

---

## 7. Operator tooling: restore and keys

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
| `mysql` | create an empty DB → `mysql <db> < <dump>.sql` (or `mariadb`) → start the app |
| `sqlite` | stop the app → replace the DB file (remove stale `-wal`/`-shm`) → start |
| `files` | stop the app → copy the tree back over the data dir (or into a fresh volume) → fix ownership → start |
| `dir`, `http` | hand the file back to the app's own restore (e.g. upload the HA backup in its UI) |
| `command` | the source's `restore_notes` |

The printed steps use the real names from the manifest (database, paths, versions,
`pg_dump` major used). A recipe's `restore_notes` are printed after its sources' steps.

### 7.3 Restore-test procedure

Quarterly per job, and after any agent major upgrade:

1. Mint a short-lived read key; fetch the newest **weekly** object.
2. Restore into a throwaway stack (fresh volumes, no production network access).
3. Check the app starts and the data is recent (a known record, a recent commit).
4. Record the result with `backup-ledger-server restore-test record` (0.3); the job's
   health endpoint can warn when a test is overdue.
5. Delete the throwaway stack and let the read key expire.

### 7.4 Key-provisioning helper

One sidecar per service means one write key per job per tier, plus a report token. The
operator CLI does this in one step:

```
backup-ledger keys create --job sonarr --tiers run,weekly
```

- Runs **only on the operator's workstation** (a `pipx` install of the package, or a
  throwaway `docker run --rm` of the agent image on the workstation). It is never
  deployed with, or run inside, the agent or server.
- Uses the **admin key**, supplied for that one command (prompt or env). The admin key
  stays offline and is never stored where the agent or server runs.
- For each tier it creates a key restricted to that tier's bucket and to the name prefix
  `<job>/`, with exactly the write-only capability set (B2: `writeFiles` only). It
  refuses to create anything broader, and never creates list, read, delete or
  `writeFileRetentions` capabilities for an agent.
- Mints the report token (§5.2).
- Prints an `.env` block for the sidecar (`BL_RUN_KEY_ID`, `BL_RUN_KEY`,
  `BL_WEEKLY_KEY_ID`, `BL_WEEKLY_KEY`, `BL_REPORT_TOKEN`) and the one-line `server.yml`
  entry with the token hash. It stores nothing itself.
- `backup-ledger keys revoke --job <job>` deletes that job's write keys (break-glass,
  [threat model](threat-model.md)).
- **B2 first** (0.3). Other providers follow the manual recipes in
  [providers](providers.md) until the helper supports them.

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

- Enable the `long` tier for that job: first upload of each month also goes to bucket
  `backups-example-long` with a default lock of 2557 days (7 years; B2 allows 1–3000
  days) and a lifecycle rule hiding at 2557 days.
- Cost check before enabling: monthly bundle size × 84 months stored.

### Cost sanity (B2 list price, verify at signup)

A 300 MB job, uploading every night: 30 runs + 26 weeklies ≈ 17 GB → well under a dollar
a month. That's why every run uploads (no skip-if-unchanged): the saving would be cents.
B2 has no minimum storage duration (unlike providers that bill 90 days for every
object).

---

## 9. Open decisions

Each is a proposed default for the maintainer to confirm or change.

| # | Decision | Proposed default | Why |
|---|---|---|---|
| 1 | YAML config + env secrets vs env-only | **YAML in git + secrets only via env** (`*_env` references); every field also has a `BL_…` env override | Source lists and excludes are structured and belong in review; secrets stay out of git. **Proposed — maintainer to confirm** |
| 2 | One bucket per job vs one bucket with prefix-restricted keys | **One bucket per tier** (run / weekly / long), **shared by all jobs**, with **per-job prefix-restricted write keys** (one per tier the job uses) and one list key per bucket for the server | Default lock is bucket-wide, so tiers must be buckets anyway. B2 prefix restriction limits `writeFiles` (and therefore hide) to the job's prefix, so one compromised host can't touch another job. Per-job buckets would multiply buckets and server keys for no extra isolation. **Proposed — maintainer to confirm** |
| 3 | Retention numbers per class | **Service state:** run 30 d (governance) + weekly 180 d (compliance). **Documents / long-horizon data:** add `long` monthly, 7 y (compliance). **Config-only jobs** (tiny): same as service state | Covers "noticed a problem a few weeks late" and half a year of history at negligible cost. **Proposed — maintainer to confirm** |
| 4 | Local copy beyond the last N | **v0.1: last 3 encrypted bundles in the agent's state volume only.** Later (0.3): optional second destination `local_dir` (e.g. a NAS mount) with its own keep-N, still encrypted | The NAS copy is useful but is just another write target; keep 0.1 minimal. **Proposed — maintainer to confirm** |
| 5 | Agent schedule default | **No default — `schedule` is required for the scheduler; one-shot needs none.** Examples use a nightly time with `jitter: 10m` | A silent default would collide with hypervisor backup windows; forcing a choice is safer. **Proposed — maintainer to confirm** |
| 6 | Server auth in v1 | **No in-app auth in v1.** Read-only UI behind the reverse proxy's forward-auth or on the LAN; agent/monitor paths use their own tokens and bypass forward-auth; admin actions in `server.yml` + CLI. Later: local accounts, then OIDC | Removes users, sessions, password hashing, CSRF and roles from 0.2. Most homelabs already run forward-auth; a read-only UI has little to protect beyond metadata. **Proposed — to confirm** |
| 7 | Error-string redaction (replaces log tails) | **No `log_tail` in reports.** A short `error` string (≤ 2 KiB), redacted on the agent per §5.5 (literal secret values; URL userinfo, bearer/Authorization, age secret keys, PEM, `KEY=`-style pairs; no file names), re-applied on the server; same rules for `command` stderr | Less data leaving the host, less to redact, smaller server. The agent's own logs stay local. **Proposed — to confirm** |
| 8 | Extension mechanism | **Source primitives (code, entry-point registry) + recipes (YAML presets in `recipes/`) + the `command` source** | New apps need a recipe, not code; primitives stay few and reviewable; third parties can add primitives without forking. **Proposed — to confirm** |
| 9 | `command` source contract | Per §4.2.3: scrubbed env (`BL_OUTPUT_DIR`, `BL_JOB`, `BL_RUN_ID` + listed `env:` only), success = exit 0 + non-empty output, process-group kill on timeout, non-root, non-dumpable agent, fixed toolbox, extend with `FROM backup-ledger-agent` | Covers the long tail without giving scripts the agent's credentials. **Proposed — to confirm** |
| 10 | Skip-unchanged | **Removed.** Every scheduled run uploads | Storage cost is cents (§8); removing it drops the content hash, `max_skip_age`, the `skipped` status, the determinism caveat and a verification special case. **Proposed — to confirm** |
| 11 | Report-token issuance | **Minted operator-side** (`backup-ledger token new`, later `keys create`); the server config holds only `job → token_sha256`; jobs self-register on first valid report | The server never sees a plaintext token, needs no admin UI to issue one, and the token stays bound to one job. **Proposed — to confirm** |
| 12 | Run-tier gap handling | **The week's first bundle is uploaded to both `run` and `weekly`** (same ciphertext, two `PutObject`s) | The run tier never has a planned gap, so verification is one rule per tier; costs one extra short-lived copy per week. **Proposed — to confirm** |

---

## 10. Roadmap and prototype checks

### Prototype checks (before 0.1 code)

Run these by hand against a real B2 account (test buckets) and real app containers,
with the exact key capabilities the design uses. Record results in
[decisions](decisions.md).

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
5. **SQLite online backup from a read-only mount**, for a WAL database while the app is
   running: a generic small app, and the *arr apps' default DB (`sonarr.db` /
   `radarr.db` in the config dir — file names **Unverified**). The copy opens and passes
   `PRAGMA integrity_check`. If read-only fails, document the narrowest mount that works.
6. ***arr API backup trigger and backup folder path** in a container install (Sonarr and
   Radarr): `POST /api/v3/command` with `{"name":"Backup"}` and the `X-Api-Key` header
   starts a backup; how to tell it finished; which folder the zip lands in
   (`Backups/manual`? `Backups/scheduled`?), its naming, and the apps' default
   scheduled-backup interval and retention. None of this is stated as fact until checked.
7. **`mysqldump` / `mariadb-dump` with a read-only user**: the minimal grants for
   `--single-transaction --no-tablespaces` (with triggers, views, events and routines),
   and which client works against current MySQL and MariaDB servers.
8. **Recipe paths for Forgejo and Gitea**: data-dir layout in the official images, which
   subfolders are safe to exclude (logs, queues, indexers, tmp), and that a Postgres dump
   + data dir restores into a working instance.
9. **`command` source isolation in the agent image**: from a test script, reading
   `/proc/1/environ`, `/proc/<agent pid>/environ` and `/proc/<agent pid>/mem` fails; the
   script's `env` shows only the allowed variables; a timeout kills grandchildren of the
   script (process group).
10. **PVE notification webhook** (for "later"): the webhook target (added around PVE
    8.3) can POST a vzdump job result to an arbitrary URL with a secret in a header.

### Phases (each becomes a build handoff prompt; not written yet)

| Version | Scope | First user |
|---|---|---|
| **0.1** | Agent: `postgres`, `sqlite`, `files`, `dir`, `command` sources; source registry (entry points); recipe loading and the 0.1 recipes (`forgejo-postgres`, `gitea-postgres`, `home-assistant`, `sonarr`, `radarr`); manifest; `age`; S3 `PutObject` (B2 reference); run/weekly tiers; local keep-N; `/healthz` + `/status`; built-in scheduler + `run --once`; report outbox (sends if `report.url` is set, server not required). CI per the code-checkin standard for the agent image, including recipe validation. | A Forgejo stack (Postgres + data dir), then *arr and Home Assistant sidecars |
| **0.2** | Server: report API, self-registering jobs (`server.yml` token hashes), bucket verification with list-only keys, missed-run detection, read-only jobs/job/run pages, `backup-ledger token new`, per-job + overall health endpoints, webhook + ntfy alerts. Server image + Alembic. | Same jobs, now reporting |
| **0.3** | `http` and `mysql` sources; `restore` command (+ `--local`); the key helper (`backup-ledger keys create`, B2); the `long` tier; optional `local_dir` second destination; restore-test tracking | Nextcloud/Gitea on MySQL, document stacks |
| **Later** | Local accounts, then OIDC; PVE/PBS notification webhooks so guest backups show in the same table; more provider recipes tested (S3, R2, MinIO) and in the key helper; server-side size-anomaly checks | — |
