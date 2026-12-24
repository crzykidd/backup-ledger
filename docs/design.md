# backup-ledger — design

**Status:** 0.1.0 — shipped (agent and server; very early, use with caution). Items still
marked *unverified* are pending prototype checks (§10).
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
- **Restore is documented and tested**, not an afterthought: a manual procedure in 0.1
  (§7.0), a `restore` command from 0.3.

### Non-goals

- **Not a file-sync or general backup tool.** No deduplicated repository, no
  incremental chains, no browsing of file history. Each upload is a self-contained,
  encrypted bundle; a run whose content hasn't changed uploads nothing rather than a
  delta. (Restic/kopia/borg do repositories well; see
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
- **Not continuous backup or point-in-time recovery.** The finest supported schedule is
  **hourly** (§4.9). To lose at most a few minutes of database writes, use the
  database's own continuous archiving / PITR tooling (WAL archiving, binlog shipping);
  backup-ledger can ship that tool's output off-site with a `dir` source.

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
    frequent[("bucket: frequent tier (optional)<br/>default lock days<br/>lifecycle")]
    daily[("bucket: daily tier<br/>default lock weeks<br/>lifecycle")]
    weekly[("bucket: weekly tier<br/>default lock months<br/>lifecycle")]
  end
  subgraph srv["Server host"]
    proxy["reverse proxy<br/>TLS"]
    server["server<br/>local logins<br/>list-only keys (env)<br/>SQLite: history, users,<br/>token hashes"]
    proxy --> server
  end
  op(["Operator workstation<br/>age identity, restore key,<br/>admin key + key helper<br/>(offline)"])
  mon(["Monitor<br/>(Uptime Kuma, etc.)"])

  agent -- "PutObject, every upload (sub-daily jobs)" --> frequent
  agent -- "PutObject, first upload of the day (every upload without frequent)" --> daily
  agent -- "PutObject, same bundle, first upload of the week" --> weekly
  agent -- "POST /api/v1/reports (uploaded / unchanged / failed)" --> proxy
  server -- "ListObjectVersions" --> frequent
  server -- "ListObjectVersions" --> daily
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
| Server | any host, behind a reverse proxy | trusted to report honestly, not trusted with data | list-only key per bucket (env), report-token hashes and user password hashes (database) |
| Operator | a person, on a trusted workstation | root of trust | `age` identity, an admin key (bucket setup, key helper), a restore (read) key — all offline |

### Flows

- **Data:** app → agent (collect) → staging dir → bundle → `age` → `PutObject` → bucket.
  Data never passes through the server. A run whose content hasn't changed since the
  last upload, and for which no tier is due, uploads nothing (§4.1).
- **Control:** agent → server report (claim). Server → provider listing (evidence).
  Server → monitor (health) and → operator (alerts).
- **Provisioning:** operator workstation → provider (key helper mints per-job write
  keys); admin → server UI or CLI (creates the job, mints its report token, §5.2).
  Rare, manual; the provider admin key stays offline.
- **Pruning:** provider lifecycle rules only, bounded below by object lock.

---

## 3. Repo layout and versioning

```
backup-ledger/
├── backup_ledger/
│   ├── common/        # config models, manifest + report schemas, API revision, redaction, version
│   ├── agent/         # bundle, crypto (age), upload (S3), scheduler, outbox, healthz, restore, cli
│   │   └── sources/   # primitive registry (entry-point group) + built-in primitives
│   ├── ops/           # operator CLI: keys create (workstation only)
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
- **Stack (confirmed 2026-12-13):** Python 3.12+, pydantic v2 for config and schemas,
  `croniter` for cron, hatchling for packaging, a Debian-slim agent image with PGDG
  `pg_dump` 15-17 and a MariaDB client,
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
  A->>A: run_id = uuid4, lock (one run at a time; a busy lock = overlap, §4.9)
  A-)V: report status=running (best-effort, sent once, not queued)
  A->>A: collect each source into staging/
  A->>A: build manifest.json (per-file SHA-256) and content_hash
  A->>A: decide from local state: unchanged? which tiers are due?
  alt changed, max_upload_age reached, or a tier is due
    A->>A: tar + zstd + age into one local bundle file
    A->>P: PutObject to the finest tier bucket (multipart if large)
    opt a coarser tier is due (daily / weekly / long)
      A->>P: PutObject of the same file to each due tier bucket
    end
  else unchanged and nothing due
    A->>A: upload nothing; result = unchanged
  end
  A->>A: keep last N local bundles, clean staging/, update state.json, /healthz
  A->>V: report final status: uploaded / unchanged / failed (queued, retried)
```

1. **Start.** Generate `run_id` (UUID). Take a file lock in the state dir so two runs
   never overlap; if the lock is held, the tick is not started and is recorded as an
   **overlap** (§4.9).
2. **Collect.** Each source writes into `staging/<source-name>/`. A source failure fails
   the run (no partial bundles are shipped) unless that source has `optional: true`, in
   which case it's a warning.
3. **Manifest and content hash.** Hash every collected file (SHA-256), build
   `manifest.json` (§4.3) and compute the run's `content_hash` (§4.3).
4. **Decide.** From **local state only** (`state.json`; the agent never lists or heads
   the bucket), work out:
   - **unchanged?** `content_hash` equals the hash of the last **successfully uploaded**
     bundle, that upload is younger than `upload.max_upload_age`, and the recipient set
     and tier set are the same as for that upload (a key rotation or a new tier forces an
     upload);
   - **due tiers:** each periodic tier (`daily`, `weekly`, `long`, §4.6) that has had no
     successful upload in its current period (day / ISO week / month, in the job's
     `TZ`).

   If the run is unchanged **and** no tier is due, skip to step 7 with result
   `unchanged`. Otherwise it uploads to the **finest tier** plus every due tier. The full
   decision table is in §4.6. With `upload.skip_unchanged: false` every run uploads.
5. **Bundle + encrypt.** `tar` → `zstd` → `age`, streamed into one file in `local.path`.
   That file is the local copy and the upload source for every tier.
6. **Upload.** `PutObject` (multipart if large) of that file to each target bucket. The
   run succeeds only if every upload succeeds. Each tier's period is marked done in
   state only after its upload returns 200, so a failed weekly upload is retried on the
   next run. The **last-upload record** (`run_id`, `content_hash`, time, object keys,
   encrypted size, recipient and tier sets) is replaced only when every upload of the run
   succeeded.
7. **Local copy.** Prune `local.path` to the last `local.keep` bundles. (An `unchanged`
   run builds no bundle, so the newest local bundle is still the one that matches.)
8. **Report** (§5), update `/healthz`, clean staging.

**Skip-unchanged, in short.** The hash is computed locally and compared with local
state, so the skip needs no read, list or head rights. The `content_hash` covers **collected content only**, not
tar metadata, timestamps, host, run id or agent version, which makes the failure mode
safe: a source that isn't byte-stable (a `pg_dump` whose row order shifts, an app export
with a timestamp inside) only causes a false "changed" and an extra upload. A false
"unchanged" can't happen for content. What the hash ignores (file mode, mtime) waits for
the next forced upload. If the state volume is lost there's no last hash, so the agent
uploads, and every periodic tier counts as due — an extra weekly is harmless; a missing
one isn't.

**Why `max_upload_age` (default `24h`).** It forces an upload even when nothing
changed, so the server never has to accept "unchanged" as evidence for longer than that.
A broken hash, a corrupted state file or a lying agent can claim "unchanged" for at most
`max_upload_age`; after that the server expects a new object and flags the job `stale`
if none appears (§6.3). It must be ≥ the schedule's longest gap between ticks, and well
below the finest tier's lock and lifecycle age, so the object an `unchanged` run points
to is still there to verify. (The `daily` tier being due once per calendar day already
forces about one upload a day; `max_upload_age` is the bound that doesn't depend on tier
configuration.)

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
| `mysql` | `mysqldump` / `mariadb-dump` over the network as a read-only user, `--single-transaction` | `host`, `port` (3306), `database`, `user`, `password_env`, `flavor` (`mysql` / `mariadb`), `extra_args` | Forgejo (0.1 recipe), Gitea and Nextcloud on MySQL/MariaDB |
| `sqlite` | online backup using the SQLite backup API from a mounted DB file | `path` (on a mount), `busy_timeout` | *arr apps (default DB), Gitea/Forgejo on SQLite, small apps |
| `files` | tar a directory from a **read-only** mount | `path`, `exclude` (globs), `extra_exclude` (globs, appended to `exclude`), `allow_unreadable` (globs), `one_file_system` (true), `follow_symlinks` (false) | config folders, data dirs |
| `dir` | ship files (or whole folders) an app already produced | `path`, `include` (glob), `select` (`newest` default, or `new_since_last`), `min_age` (seconds the file, or the folder's marker, must be unchanged, default 120), `select_type` (`file` default, or `dir`), `complete_marker` (folder mode: a file that must exist in the folder), `max_age` (fail when nothing eligible is newer) | HA backups, *arr scheduled backups, Komodo Core's DB export |
| `http` | call an app API to trigger a backup (API key from env), wait for a stable file in a mounted folder, then ship it like `dir` | `url`, `method`, `body`, `headers`, `api_key_env`, `api_key_header`, plus the `dir` fields for the folder to watch, `timeout` | *arr `POST /api/v3/command {"name":"Backup"}` (**Unverified**) |
| `command` | run an operator-provided script mounted into the container; it writes into an output dir; on success the agent bundles that dir | `run`, `timeout`, `env`, `restore_notes` (§4.2.3) | anything the others don't cover |

**In 0.1:** `postgres`, `mysql`, `sqlite`, `files`, `dir`, `command`. `http` lands in 0.3
(§10).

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
  are **Unverified** (prototype check 7, pending: §10).
- **`sqlite`:** the mount must allow the SQLite lock/WAL files; read-only mounts may not
  work with WAL databases (**Unverified** — prototype check 5).
- **`files`:** live copy, no app quiesce. Good for config and append-mostly data (git
  repos, attachments). A file changing mid-read is logged and retried once. **It must
  run as a uid that can read the source** (compose `user: "<app uid>:<app gid>"`, with a
  bind-mounted `/state` owned by that uid). A file or directory it cannot read **fails
  the run** (the error names the count and the first few relative paths), because a
  "successful" backup missing e.g. an app's mode-600 secrets restores to a different
  instance. Paths that are expected to be unreadable go in `allow_unreadable` (same glob
  matching as `exclude`); they are skipped with a warning. `extra_exclude` is merged into
  `exclude` at load, so `config show` prints one effective `exclude` list.
- **`dir`:** for app-native exports (e.g. Home Assistant's own backups). The app owns its
  local retention; the agent never deletes from `path`. With **`select_type: dir`** the
  units are the immediate subdirectories of `path` matching `include` (top-level files
  are never candidates). With `complete_marker`, a folder only counts once that file
  exists in it, and `min_age` and `new_since_last` use the marker's mtime (otherwise the
  folder's own mtime). The whole chosen folder, empty subdirectories included, ships
  under `sources/<name>/<folder>/`; a file in it the agent cannot read fails the source,
  as for `files`. Skip-unchanged compares folder content, so a day with no new run does
  not re-upload. `max_age` (either mode) fails the source with "the app's own backup has
  not run" when the newest eligible candidate is older, so a stopped app schedule shows
  up as a failed job, not a silently stale copy. `meta.folders` records the chosen
  folder name(s).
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
  `exclude`, are replaced, not appended; to add to a recipe's `files` excludes use
  `extra_exclude`, which is appended). A job can also list extra `sources:` next to
  the recipe; a name collision is a config error.
- Params are plain string substitution (`${param}`) into string fields. No conditionals
  or loops: if an app needs logic, that's a new primitive or a `command` script.
- `backup-ledger-agent config show` prints the fully expanded config, so what a recipe
  does is always reviewable.
- The manifest records the recipe name; the image version pins the recipe version.
- **Supporting a new app means adding a recipe and an example compose snippet, with no
  code change.** Build phase: CI validates every file in `recipes/` against the config
  schema, expanded with its default params, alongside the `examples/` validation.

Recipe file shape (illustrative; paths **Unverified**; Sonarr is a later recipe, not in
0.1):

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

Job usage, Sonarr (once its recipe ships):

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
    extra_exclude: ["packages/**"]   # appended to the recipe's excludes
```

Job usage, Forgejo on MySQL/MariaDB (same data dir, different database source):

```yaml
job: forgejo
schedule: "30 3 * * *"
recipe: forgejo-mysql
params:
  db_host: db
  database: forgejo
  db_user: backup_ro
  password_env: MYSQL_BACKUP_PASSWORD
  flavor: mariadb                  # or mysql
  data_path: /source/data
```

**0.1 recipes:** `forgejo-postgres`, `forgejo-mysql` and `komodo`. Forgejo is the first
supported app, on both of its production databases. `komodo` ships Komodo Core's own
nightly database export (the newest run folder holding a `COMPLETE` marker, via `dir` in
folder mode) plus Core's keys dir; its sidecar runs as root (Komodo writes the backups
0600 as root) with read-only mounts. Every path, file name, exclude and app behaviour in
them is **Unverified** until prototype checks 7, 8 and 14 pass (pending flags, not
gates: §10).

**Later recipes** (Gitea, Home Assistant, Sonarr, Radarr, …) are **YAML-only additions in
later minor releases** (0.1.x or 0.2.x), not tied to a phase. Each ships once its
prototype check (4, 5, 6 or 8) is recorded in [decisions](decisions.md). When `http`
lands (0.3), the *arr recipes may gain an API-triggered variant that ships the app's own
backup zip.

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
  "tiers": ["daily", "weekly"],
  "content_hash": "sha256:9a4e…",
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
      "meta": {"root": "/source/data", "excluded": ["gitea/log/**"]},
      "files": [{"path": "sources/data/…", "size": 1234, "sha256": "…"}],
      "empty_dirs": ["sources/data/git/repositories/alice/app.git/refs/heads"]
    }
  ]
}
```

- **`empty_dirs`** lists the directories that hold nothing (tar paths, like `files`),
  which the bundle carries as directory entries with their mode and mtime. Without them
  a restore loses directories an app needs to exist (a bare git repo whose only refs are
  in `packed-refs` has empty `refs/heads` and `refs/tags`, and git then says "not a git
  repository"). Only leaf-empty directories are listed; their parents come with the
  files below them. The key is always present from this version; a reader must treat a
  missing key (older bundles) as an empty list. Excluded directories are not listed.
- The per-file SHA-256 proves integrity at restore: `restore` checks every extracted
  file against it.
- **`content_hash`:** SHA-256 of the canonical JSON (sorted keys, no whitespace, UTF-8)
  of the list of `(source name, path relative to the source dir, size, sha256)` for
  every collected file, sorted by source name then path, plus one `(source name,
  "<dir>/", 0, "")` row per empty directory. A tree with no empty directories hashes as
  it did before, so upgrading does not force a re-upload; adding or removing an empty
  directory changes the hash. It covers **collected content
  only**: not tar metadata, timestamps, host, run id, agent version or the tier list.
  It goes in the manifest and in the report (§5.3), never in the object key. It's what
  skip-unchanged compares (§4.1).
- **Object key:** `<job>/<tier>/<YYYY>/<MM>/<YYYYMMDDTHHMMSSZ>-<run_id[:8]>.tar.zst.age`.
  The short run id keeps two runs in the same second (a manual `run --once` next to a
  scheduled one) from colliding, and the copies of one bundle in different tiers share
  the same name under different tier prefixes. No content hash, hostnames, file names
  or other plaintext detail beyond job name and time — the object listing is visible to
  the server and to anyone holding a list key. (With skip-unchanged on, *when* objects
  appear in the finest tier still hints at when the data changed; see the
  [threat model](threat-model.md).)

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
  `GetObject` — the key can't do them, and the agent doesn't need them. Skip-unchanged
  and due tiers are decided from local state (§4.1), never by looking at the bucket.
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

### 4.6 Tiers: the ladder

Each tier is its **own bucket**: default object lock is a bucket setting on B2 and S3
(not per prefix), so each tier gets its own default retention. See
[§8](#8-retention) and [providers](providers.md).

| Tier | Required? | Gets | Period ("due" when no upload yet in the current…) | Example lock / lifecycle |
|---|---|---|---|---|
| `frequent` | optional, for sub-daily jobs | every upload | — (never "due"; bounded by `max_upload_age`) | 3 days, governance |
| `daily` | yes | the first upload of each day, **plus every upload when `frequent` isn't used** | day | 30 days, governance |
| `weekly` | yes | the first upload of each ISO week | ISO week | 180 days, compliance |
| `long` | optional | the first upload of each calendar month | month | 7 years, compliance |

- The **finest tier** is `frequent` if the job configures it, otherwise `daily`. Every
  upload goes to the finest tier. A job with only nightly runs needs just `daily` +
  `weekly` and never hears about `frequent`.
- Periods are computed in the job's `TZ`, from local state (§4.1).
- **Due tiers force an upload.** If any periodic tier is due, the run uploads even if
  nothing changed, and the **same ciphertext** goes to the finest tier and every due
  tier (encrypted once, one `PutObject` per bucket). So `daily` and `weekly` get an
  object every period even for data that never changes, the finest tier never has a
  planned gap, and the bucket-only check per tier stays one simple rule (§6.3).
- **Upload interval per tier** (what the server checks, §6.3): the finest tier gets an
  object at least every `max_upload_age` (plus one schedule interval, since uploads
  happen on ticks); `daily` (when `frequent` is used) at least every day; `weekly` every
  ISO week; `long` every month.

**Decision table for one run** (`skip_unchanged: true`; "due" = a periodic tier with no
upload in its current period; a changed recipient or tier set counts as "changed";
lost state counts as "changed" with every periodic tier due):

| Content changed since last upload? | `max_upload_age` reached? | Tiers due? | `PutObject` to | Run result |
|---|---|---|---|---|
| yes | — | none | finest tier | `uploaded` |
| yes | — | some | finest tier + each due tier | `uploaded` |
| no | yes | none | finest tier | `uploaded` |
| no | yes | some | finest tier + each due tier | `uploaded` |
| no | no | some | finest tier + each due tier | `uploaded` |
| no | no | none | **nothing** | `unchanged` |

With `skip_unchanged: false` only the first two rows apply (every run is "changed").
When `frequent` isn't configured, `daily` is the finest tier and "finest tier + due"
just means `daily` plus `weekly`/`long` when they're due.

Examples, `frequent` + `daily` + `weekly`, hourly schedule:

- 00:00 Monday (first tick of the day and the ISO week), data unchanged since 23:00
  Sunday: `daily` and `weekly` are due → one bundle to `frequent`, `daily` and `weekly`.
- 01:00, unchanged → nothing (`unchanged`).
- 09:00, changed → `frequent` only.
- 00:00 Tuesday, unchanged → `daily` due → `frequent` + `daily`.

### 4.7 Local retention

`local.path` (default `/state/bundles`) keeps the last `local.keep` (default 3) encrypted
bundles. They are the fastest restore source and need no network. With `keep: 0` the
bundle is deleted after a successful upload. An `unchanged` run builds no bundle and
adds nothing here. The agent prunes only its own local copies, never anything remote.

### 4.8 `/healthz`

The agent serves `GET /healthz` on `health.port` (default 8080; `BL_HEALTH_PORT` also
overrides it):

- `200 ok` when the last run succeeded (`uploaded` or `unchanged`) and is younger than
  `health.max_age` (default 2 × the schedule interval, computed from the cron
  expression), and the last upload is younger than `max_upload_age` plus one schedule
  interval.
- `503 <reason>` otherwise, e.g. `last run failed: postgres: connection refused`,
  `last success 31h ago`, `last upload 2d ago`, `3 overlaps in a row`, `starting`.
- `GET /status` returns the same verdict plus last run (and its result), last change,
  last upload, last error, consecutive overlaps and report-queue depth as JSON.

This works with no server at all, so a plain HTTP monitor is enough for a minimal setup.
The endpoint listens on `0.0.0.0` inside the container's own network namespace and exists
for the image's Docker `HEALTHCHECK`: don't publish the port. The agent only makes
outbound connections (the bucket and the server's report URL); the server never connects
to it. Run outside Docker, set `health.port` or bind it behind your own firewall.

At startup, `run --once` and `serve` check that the state directory (`/state`,
`BL_STATE_DIR`) is writable and exit 1 with a message naming the agent's uid/gid if not
(a fresh bind mount is created root-owned by Docker). `config validate` does not check it.

`backup-ledger-agent healthcheck` (the image's `HEALTHCHECK`) GETs `/healthz` on
localhost and exits 0 only on `200`. Its port is `health.port` when the config loads,
else the `HEALTH_PORT` environment variable, else 8080.

### 4.9 Scheduling and deployment modes

| Mode | How | Use when |
|---|---|---|
| **Sidecar** (primary) | One agent container in each app's compose stack, built-in scheduler (`schedule:` cron expression, `TZ`), sources reach the app over the stack network and read-only volume mounts | The app runs in compose |
| **Standalone scheduled** | Same container on its own, mounting the paths / reaching the DB over the network | The app isn't in compose |
| **One-shot** | `backup-ledger-agent run --once` (exits non-zero on failure), triggered by cron or a systemd timer | The host already has a scheduler you trust |

**One job, one schedule.** An agent config has exactly one `job` and one `schedule`;
every source in it runs on that schedule. There are no per-source schedules. To back up
a database hourly and the rest of an app nightly, run **two sidecars** (two jobs), as in
the §4.10 example. Several jobs or schedules in one agent is a later option (decision
13).

**Schedule interval.** Where this doc says "the schedule interval", it means the gap
between consecutive cron ticks; for irregular expressions the agent uses the shortest
gap for jitter and the longest gap for `max_upload_age` validation.

**Jitter.** The built-in scheduler adds a random start delay so many agents don't hit
the provider at the same second. Default `jitter`: `min(10m, 10% of the schedule
interval)` (10 min for a nightly job, 6 min for an hourly one). A config with
`jitter` ≥ the schedule interval is rejected.

**Overlap.** If a run is still going when the next tick fires, that tick is not
started. The agent records an **`overlap`** (the tick time) in local state and includes
it in the next report (§5.3); `/healthz` turns `503` after N consecutive overlaps
(default 3), and the server shows overlaps and alerts on the same threshold (§6.4).
Overlaps mean the schedule is tighter than the job takes to run.

**Finest supported schedule: hourly.** Sub-hourly cron expressions are accepted but
**unsupported for full dumps**: each run collects and hashes everything, and the
overlap and cost rules above assume runs that finish well inside an hour. For a
recovery point of a few minutes, use the database's own continuous archiving / PITR
tooling and ship its output with a `dir` source (§1 non-goals).

**Process model.** The agent is PID 1 in its image (no `tini`, no wrapper; §4.2.3).

- *State directory.* Lock, `state.json`, scheduler state, the report outbox, staging and
  `dir` markers live under `BL_STATE_DIR` (default `/state`, a volume).
- *`run --once`* runs one backup, then makes one immediate best-effort attempt to send
  the queued reports (short timeout, never changes the result). It prints a one-line
  summary and exits `0` for `uploaded`/`unchanged`, `1` for `failed`, `75` when another
  run holds the lock, `2` for a config error.
- *`serve`* marks the process non-dumpable, runs the key self-check (§4.11) in the
  background and logs its warnings, serves `/healthz`, runs the scheduler and the report
  sender.
- *Reaping.* There is no `SIGCHLD` handler, because `subprocess` has to collect its own
  children. While no run is active, a periodic pass peeks at waitable children and
  reaps a PID only after it has been a zombie on two passes in a row, so only orphans
  reparented to PID 1 are collected.
- *Shutdown.* On `SIGTERM` or `SIGINT` the scheduler stops, a running backup gets up to
  **30 s** to finish, then the process exits (code 0) anyway. The orchestrator's stop
  timeout must be at least that long (Docker's default of 10 s is too short for a run in
  flight; set `stop_grace_period: 35s`). An interrupted run is simply redone at the next
  tick.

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
      BL_DAILY_KEY_ID: ${BL_DAILY_KEY_ID}
      BL_DAILY_KEY: ${BL_DAILY_KEY}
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

**Confirmed (decision 1):** one YAML file per agent, kept in git next to the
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
jitter: 10m                       # random start delay; default min(10m, 10% of interval)

upload:
  skip_unchanged: true            # default; upload nothing if content_hash matches the
                                  # last upload and no tier is due (§4.1, §4.6)
  max_upload_age: 24h             # default; force an upload at least this often.
                                  # Must be >= the longest gap between ticks (raised
                                  # automatically for schedules sparser than daily)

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
      - "gitea/log/**"
      - "gitea/queues/**"
      - "gitea/indexers/**"
      - "gitea/tmp/**"

encryption:
  recipients:                     # public keys only
    - age1examplexxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx   # primary
    - age1examplebreakglassxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx   # break-glass

destination:
  endpoint: https://s3.us-west-004.backblazeb2.com   # any S3-compatible endpoint
  region: us-west-004
  tiers:                          # daily + weekly required; frequent, long optional
    daily:
      bucket: backups-example-daily
      key_id_env: BL_DAILY_KEY_ID # write-only, prefix "forgejo/"
      key_env: BL_DAILY_KEY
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

Recipe-based job, Sonarr, once its recipe ships (a later YAML-only addition, not in
0.1; §4.2.2). The `encryption`, `destination` and `report` blocks are the same shape as
above and are omitted from the next examples:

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

Home Assistant-like stack, using the `dir` primitive directly (a later
`recipe: home-assistant` would wrap this source):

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

**Hourly database + nightly full backup: two sidecars.** One agent is one job with one
schedule (§4.9), so a tighter database schedule is a second job. `forgejo-db` dumps only
Postgres every hour into `frequent` + `daily` + `weekly`; `forgejo` keeps the nightly
full backup (database + data dir) into `daily` + `weekly`. Each sidecar has its own
config, state volume, write keys and report token, and shows up as its own job on the
server.

```yaml
# backup/agent-db.yml — hourly, database only
job: forgejo-db
schedule: "0 * * * *"             # hourly; jitter defaults to 6m (10% of 1h)
upload:
  skip_unchanged: true            # an idle database uploads about once a day
  max_upload_age: 24h
sources:
  - name: db
    type: postgres
    host: db
    database: forgejo
    user: backup_ro
    password_env: PG_BACKUP_PASSWORD
    pg_major: 17
    format: plain                 # byte-stable dumps of an idle DB skip (prototype check 11)
destination:
  endpoint: https://s3.us-west-004.backblazeb2.com
  region: us-west-004
  tiers:
    frequent:
      bucket: backups-example-frequent
      key_id_env: BL_FREQUENT_KEY_ID   # write-only, prefix "forgejo-db/"
      key_env: BL_FREQUENT_KEY
    daily:
      bucket: backups-example-daily
      key_id_env: BL_DAILY_KEY_ID
      key_env: BL_DAILY_KEY
    weekly:
      bucket: backups-example-weekly
      key_id_env: BL_WEEKLY_KEY_ID
      key_env: BL_WEEKLY_KEY
# encryption / report as in the full example
```

```yaml
# backup/agent.yml — nightly, full (as in the full example above)
job: forgejo
schedule: "30 3 * * *"
recipe: forgejo-postgres
# params: as in the Forgejo recipe example in §4.2.2
# daily + weekly tiers only; no frequent bucket needed
```

```yaml
# compose: two sidecars next to the forgejo service
  backup-db:
    image: ghcr.io/crzykidd/backup-ledger-agent:0
    env_file: ./backup/forgejo-db.env  # keys + token printed by `keys create --job forgejo-db`
    environment:
      BL_CONFIG: /config/agent.yml
    volumes:
      - ./backup/agent-db.yml:/config/agent.yml:ro
      - backup-db-state:/state
  backup:
    image: ghcr.io/crzykidd/backup-ledger-agent:0
    env_file: ./backup/forgejo.env     # keys + token printed by `keys create --job forgejo`
    environment:
      BL_CONFIG: /config/agent.yml
    volumes:
      - ./backup/agent.yml:/config/agent.yml:ro
      - ./data:/source/data:ro
      - backup-state:/state
```

Job names are key prefixes with a trailing slash (`forgejo/`, `forgejo-db/`), so the
two jobs' write keys can't touch each other's objects.

### 4.11 Key self-check

`backup-ledger-agent keycheck` (also run in the background by `serve`, which logs the
warnings) checks that each tier's write key really is write-only. For every configured
tier, using that tier's own key, it makes four **read-type** calls and expects each to be
refused: `ListObjectsV2` (prefix `<job>/`, one key), `GetObject` and `HeadObject` on
`<job>/keycheck-nonexistent`, and `HeadBucket`. It never writes, deletes or uploads.

- `403` / `AccessDenied` (and similar permission codes): **denied**, the wanted answer.
- The call succeeds: **allowed**, a warning.
- `GetObject` or `HeadObject` of the nonexistent key answers `404`/`NoSuchKey`:
  **allowed**, a warning. A write-only key should get `403` before the store looks for
  the key, so a `404` means the key was allowed to look.
- Anything else (network error, `NoSuchBucket`, bad credentials, a missing environment
  variable): **could not verify**, also a warning, so an empty result always means
  "every call was denied".

The command prints each warning and exits `3` if there were any, else prints
`all write keys are write-only (N tiers, M calls denied)` and exits `0`. It is evidence
about the key, not a substitute for the provider-side restriction (prototype check #1).

### 4.12 Source preflight (`check`)

`backup-ledger-agent check [--source NAME]` is `keycheck` for the sources: a read-only
preflight so a wrong host, role, password or grant, a too-old client, or files the
agent's uid can't read show up before the first `run --once` (or after a password
rotation) instead of in a failed or incomplete backup. It writes nothing: no staging, no
state, no uploads, no reports, no bucket calls. Per source it prints one line,
`OK|WARN|FAIL: <name> (<type>): <summary>`, plus indented detail lines, then a count line.
Exit `0` if every source is OK, `3` if there were only warnings (as `keycheck`), `1` if
any source failed, `2` for a bad config or an unknown `--source`. Secret values are
redacted from every line.

- **postgres.** One `psql` call with the source's own role, using the `psql` of the
  configured `pg_major`. It reports the server version, the selected `pg_dump` major
  (**FAIL** if older than the server), and counts the user tables, partitioned tables,
  materialized views and sequences the role cannot read (`has_table_privilege` /
  `has_sequence_privilege`, which already honour superuser and `pg_read_all_data`).
  Any unreadable object is a **FAIL**; the first five are named. `extra_args` schema
  filters are not applied, so a role limited to some schemas must be granted what the
  check reads or the check will fail; an empty database is a **WARN**.
- **mysql / mariadb.** Connects with the `mysql`/`mariadb` client and reads
  `SELECT VERSION()`, then runs the *real* dump command line with `--where=1=0` to
  `/dev/null`: the same flags (`--single-transaction --routines --triggers --events`) and
  `extra_args`, with every row filtered out. That proves the SELECT, SHOW VIEW, TRIGGER,
  EVENT and routine access a dump needs without reading data. A failed dump is a
  **FAIL** with its redacted stderr. A dump tool of an older major than the server is a
  **FAIL**; an older minor, or MySQL and MariaDB mixed, is a **WARN**.
- **sqlite.** The file exists and is readable, opens through a read-only URI, and passes
  `PRAGMA quick_check`.
- **files.** Walks the tree with the same traversal and exclude logic as the source
  (`exclude`, plus `extra_exclude` when the source has it), opening each file without
  reading it. It reports the readable file and byte counts and lists unreadable paths
  (the first 20, then a count). An unreadable path is a **FAIL** unless it matches
  `allow_unreadable` (when the source has it), which makes it a **WARN**. Paths are
  printed to the terminal only; they never go to logs or reports.
- **dir.** The path exists, at least one file matches `include` and is older than
  `min_age`, and the file(s) the next run would ship are readable (for `new_since_last`
  this reads, never writes, the source's marker). In folder mode (`select_type: dir`) it
  reports the folder a run would pick, whether its `complete_marker` is present, its age
  against `max_age` (a **FAIL** when older), how many folders were skipped for lacking
  the marker, and lists unreadable files inside the folder.
- **command.** The script must exist and be executable and every `env` name must be set
  (**FAIL** otherwise). The script is never run, so a passing command source is still a
  **WARN**: "not checked: command sources are only exercised by a real run".

`check` is evidence about access, not a substitute for a real run and a restore test
(§7.0).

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

These paths use their own auth: no session cookie, no CSRF token. If an operator puts
forward-auth in front of the UI anyway, these paths must **bypass** it (§6.1).

### 5.2 Auth and token issuance

**Confirmed by the maintainer (2026-12-13)** (decision 11).

- Each job has **one active report token**: 256 random bits (`blr_` + 43 URL-safe
  characters), minted **by the server** when an admin creates the job in the UI (Jobs →
  New job) or with `backup-ledger-server token new --job <job>`. The token is shown
  **once**, as a copy-ready `.env` line `BL_REPORT_TOKEN=…`; the server keeps only its
  SHA-256, in the `job_tokens` table. No slow hash is needed for a high-entropy token,
  and a hash grants nothing, so it may live in the database (list keys, alert secrets
  and the health token still never do).
- The token is **bound to one job**: a report whose `job` doesn't match the token's job
  is rejected (`403`). A stolen token can only write reports for its own job. Lookup is
  by SHA-256 with a constant-time compare.
- **A job exists from the moment its token is minted.** Until the agent's first report
  it shows as *awaiting first report*; the first valid report fills in its schedule,
  tiers and buckets. A report with an unknown token is `401`.
- Rotation: **Rotate token** in the UI (or `token new --job <job> --rotate`). The old
  token stops working immediately; put the new one in the sidecar's env. Revoke without
  replacement: `token revoke --job <job>`.
- `Authorization: Bearer <token>`. Request bodies are capped at 256 KiB (`413`).
- *Superseded (proposed default before 2026-12-13):* tokens minted on the operator's
  workstation by `backup-ledger token new`, hashes in `server.yml` `jobs:`, jobs
  self-registering on their first report.

### 5.3 Payload

```json
{
  "api_revision": 1,
  "job": "forgejo",
  "run_id": "6f1c2c8e-…",
  "status": "uploaded",           // running | uploaded | unchanged | failed (§6.3)
  "host": "app-host-1",
  "agent_version": "0.1.0",
  "recipe": "forgejo-postgres",   // or null
  "started_at": "2026-12-14T03:00:12Z",
  "ended_at": "2026-12-14T03:02:40Z",
  "schedule": "30 3 * * *",
  "timezone": "Etc/UTC",
  "next_run_at": "2026-12-15T03:30:00Z",
  "tiers": ["daily", "weekly"],   // tiers the job is configured with
  "upload": {"skip_unchanged": true, "max_upload_age": "24h"},
  "overlaps": 0,                  // count of ticks skipped since the previous report (§4.9)
  "content_hash": "sha256:9a4e…", // of collected content (§4.3); null if it failed before hashing
  "sources": [
    {"name": "db", "type": "postgres", "status": "ok", "bytes": 48211933, "files": 1},
    {"name": "data", "type": "files", "status": "ok", "bytes": 912334112, "files": 18234}
  ],
  "bundle": {
    "bytes": 301223344,           // encrypted size as uploaded
    "uploads": [                  // one per tier this run uploaded to; empty if it failed before upload
      {"tier": "daily", "bucket": "backups-example-daily",
       "object_key": "forgejo/daily/2026/12/20261214T030012Z-6f1c2c8e.tar.zst.age", "etag": "…"},
      {"tier": "weekly", "bucket": "backups-example-weekly",
       "object_key": "forgejo/weekly/2026/12/20261214T030012Z-6f1c2c8e.tar.zst.age", "etag": "…"}
    ]
  },
  "unchanged_since": null,        // set only when status=unchanged, see below
  "error": null                   // short redacted string when status=failed or a source warned (§5.5)
}
```

Source `status` is `ok`, `warning` (an `optional: true` source failed) or `failed`.

An **`unchanged`** report has `bundle: null` and points at the upload whose content it
matches:

```json
{
  "status": "unchanged",
  "content_hash": "sha256:9a4e…",
  "unchanged_since": {
    "run_id": "6f1c2c8e-…",                    // the last successful upload
    "uploaded_at": "2026-12-14T03:02:40Z",
    "bytes": 301223344,                        // its encrypted size
    "uploads": [
      {"tier": "daily", "bucket": "backups-example-daily",
       "object_key": "forgejo/daily/2026/12/20261214T030012Z-6f1c2c8e.tar.zst.age"}
    ]
  }
}
```

(Other fields as above.) Every run that gets as far as hashing carries `content_hash`,
so the server can tell when a job's data last changed.

The server's schema lives in `backup_ledger/common/report_schema.py`. It ignores
unknown fields (additive fields don't bump `api_revision`, §3) and, for forward
compatibility, also accepts `overlaps` as a list of tick times (counted). A CI test
feeds the agent's `build_report` output through it.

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
  uses it to know *what to look for*; the listing decides whether it's verified. An
  `unchanged` report is a claim too: it's checked against the object it points to
  (§6.3), and `max_upload_age` plus the `stale` state bound how long a false
  "unchanged" can hold.

### 5.5 Error-string redaction

**Confirmed (decision 7).** Reports carry no log tail, only a short `error`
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

**Confirmed by the maintainer (2026-12-13)** (decision 6): the server has **local user
accounts in v1**. Forward-auth is no longer the access control (an operator may still
put a proxy or forward-auth in front; the report and health paths must then bypass it).

**First-run setup.** While no user exists:

- The server generates a 256-bit one-time **setup token**, writes it to
  `/data/setup-token` (mode 600) and logs one line: `first-run setup: open
  <BL_BASE_URL>/setup and paste the token from /data/setup-token`. The token itself is
  never logged. A new token is written on each start until setup is done.
- `/setup` needs the token, a username, a password and its confirmation. It creates the
  first **admin**, deletes the token file and returns `404` from then on. Every other UI
  path redirects to `/setup` meanwhile. The token is what defeats the "first visitor
  becomes admin" race: reaching the page isn't enough, you need a file only the
  server's user can read.
- Alternatives: `BL_ADMIN_USER` + `BL_ADMIN_PASSWORD_FILE` (a file path; a password in
  env is refused) create the admin on start, only when no user exists; or the CLI
  `backup-ledger-server user create --admin <name>` (prompts for the password).

**Passwords.** Argon2id (`argon2-cffi`) with explicit parameters (t=3, m=64 MiB, p=4),
rehashed on login when the parameters change. Unicode NFKC before hashing and checks.
Policy: 12-1024 characters; not equal to or containing the username; not in a bundled
list of the 10,000 most common passwords (also with trailing digits or symbols
stripped). No `zxcvbn`.

**Login.** Unknown and disabled users are verified against a dummy hash, so timing
doesn't reveal which usernames exist; the error is always "invalid username or
password". Failures are counted in `login_attempts` per username **and** per client IP
(the real IP is taken from `X-Forwarded-For` only when the peer is in
`BL_TRUSTED_PROXIES`). Five failures in 15 minutes lock that key for 15 minutes,
doubling with each further lockout up to 24 h; a day without failures resets the
ladder. Lockouts are audited.

**Sessions.** Server-side rows in `sessions`; the 256-bit session ID lives only in the
cookie and the database stores its SHA-256. Cookie `__Host-bl_session`: `Secure`,
`HttpOnly`, `SameSite=Strict`, `Path=/`, no `Domain`. Idle timeout 12 h, absolute 7
days. A new session is issued on login, on setup and after a password change; logout
deletes it; a password change, role change, disable or forced password change revokes
all of that user's sessions, and an admin can revoke them explicitly.
`BL_INSECURE_COOKIES=true` (development over plain HTTP only, logged as a warning)
drops `Secure`, which also means dropping the `__Host-` prefix (`bl_session`).

**CSRF and headers.** Every state change is a `POST` with a per-session CSRF token (a
double-submit cookie before login), and its `Origin` (or `Referer`) must match
`BL_BASE_URL`; a request with neither is refused. No state changes on `GET`. Every
response carries `Content-Security-Policy: default-src 'self'; frame-ancestors 'none';
form-action 'self'; base-uri 'none'` (no inline script or style anywhere),
`X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`, HSTS over HTTPS, and
`Cache-Control: no-store` on pages.

**Roles.** `admin` (users, jobs, tokens) and `viewer` (read-only). Admins create,
disable, delete and change the role of users and can force a password change (new
users must change their initial password at first login). The last active admin can't
be deleted, disabled or demoted.

**Audit log** (`audit_log`): login success and failure, lockouts, setup and bootstrap,
user changes, token mint/rotate/revoke and job changes, with actor, client IP and time.
Never passwords, session IDs or tokens.

**API paths.** `/api/v1/*` (bearer report token), `/health*` (optional health token)
and `/healthz` (open) use no session and no CSRF.

**Settings from env:** `BL_DATA_DIR` (default `/data`), `BL_SERVER_CONFIG` (default
`/config/server.yml`, optional), `BL_BASE_URL`, `BL_TRUSTED_PROXIES` (IPs or CIDRs),
`BL_INSECURE_COOKIES`, `BL_ADMIN_USER`, `BL_ADMIN_PASSWORD_FILE`. The server refuses to
start if an `age` identity appears in its config or environment.

**`server.yml`** (mounted read-only, read on start) holds everything that is either a
secret reference or infrastructure. Token hashes are no longer here; a leftover
`token_sha256` line is an error that says how to mint a token instead.

```yaml
buckets:                          # list-only keys, secrets from env
  - name: backups-example-frequent
    endpoint: https://s3.us-west-004.backblazeb2.com
    region: us-west-004
    key_id_env: BL_LIST_FREQUENT_KEY_ID
    key_env: BL_LIST_FREQUENT_KEY
    lifecycle_hide_after: 3d      # = the bucket's lifecycle hide age (§6.3, §8); optional
  - name: backups-example-daily
    endpoint: https://s3.us-west-004.backblazeb2.com
    region: us-west-004
    key_id_env: BL_LIST_DAILY_KEY_ID
    key_env: BL_LIST_DAILY_KEY
    lifecycle_hide_after: 30d
    lifecycle_slack: 2d           # how late the provider may run the rule (default 2d)
  - name: backups-example-weekly
    endpoint: https://s3.us-west-004.backblazeb2.com
    region: us-west-004
    key_id_env: BL_LIST_WEEKLY_KEY_ID
    key_env: BL_LIST_WEEKLY_KEY
    lifecycle_hide_after: 180d
defaults:
  max_upload_age_limit: 48h       # the server uses min(reported max_upload_age, this)
  overlap_alert_after: 3          # consecutive overlaps before an alert
  size_anomaly_factor: 3          # size warning factor (§6.3): a number above 1, or off
history:                          # server-side run-history retention (§6.7)
  unchanged_days: 90              # unchanged runs
  keep_days: 730                  # uploaded and failed runs, alert events
jobs:                             # optional per-job overrides; jobs are created in the UI/CLI
  forgejo-db:
    grace: 15m                    # override of the default missed-run grace (§6.4)
  sonarr:
    schedule_override: "0 4 * * *"   # e.g. before the first report
    enabled: true
    lifecycle_hide_after:            # per-prefix lifecycle rule in a shared bucket (§8)
      daily: 60d                     # overrides that bucket's lifecycle_hide_after
    size_anomaly_factor: off         # or a number above 1; unset: the default
alerts:
  - type: ntfy
    url: https://ntfy.example.com/backups
    token_env: BL_NTFY_TOKEN
  - type: webhook
    url: https://hooks.example.com/backup-ledger
    secret_env: BL_WEBHOOK_SECRET    # signs "<timestamp>.<body>" (§6.6)
health:
  token_env: BL_HEALTH_TOKEN         # optional, §6.5
```

- **`lifecycle_hide_after`** (per bucket, optional; per job and tier under `jobs:` for a
  per-prefix rule) tells verification the provider's lifecycle hide age, so markers the
  rule places on schedule are not tamper (§6.3). Whole days, at least `1d`. Unset keeps
  every marker a finding. A value at or below `defaults.max_upload_age_limit` loads but
  logs a warning on start (§8: the lifecycle age must stay well above `max_upload_age`).
  `lifecycle_slack` (per bucket, default `2d`) is how late the rule may run.
- **`size_anomaly_factor`** (`defaults:`, default `3`; per job under `jobs:`) sets the
  size warning (§6.3): growth above `factor` times the largest of the previous 10
  objects, shrink below `1/factor` of their median. A number above 1, or `off` (YAML
  reads an unquoted `off` as false; both work) to turn the check off; `1`, `0` and
  other values are refused at load.
- **CLI** (`backup-ledger-server`): `serve`, `db upgrade`, `db check`,
  `token new --job <job> [--rotate]`, `token revoke --job <job>`,
  `user create [--admin] <name>`, `user reset-password <name>`, `alerts test` (sends a
  test alert on every configured channel; exit 1 if none is configured or one fails),
  `version`. Later: `restore-test record --job <job>` (0.3).
- Later: a TOTP second factor, then OIDC (§10).
- *Superseded (proposed default before 2026-12-13):* no accounts, a read-only UI behind
  forward-auth or on the LAN, admin actions only in `server.yml` + CLI.

### 6.2 UI pages

Server-rendered HTML, one small stylesheet, no JavaScript. Viewers see the status pages;
admins also see the admin pages.

| Page | Who | Shows |
|---|---|---|
| **Setup** (`/setup`) | first run only | Setup token, first admin's username and password; `404` afterwards |
| **Login** (`/login`) | anyone | Username and password; generic error; lockout message |
| **Change password** | every user | Current + new password; forced after an admin reset or for new users |
| **Jobs** (home) | all | One row per job: name, status badge (§6.3) or *awaiting first report*, **last run** result (`uploaded` / `unchanged` / `failed` / `missed`) and time, **last change** (time of the last upload whose `content_hash` differed from the one before), **last upload**, newest object size, next due, **verified** (✓ / ✗ / pending, with age), last error, overlaps if any, and a subtle **size warning** tag next to the badge while a size warning (§6.3) is active. Admins: **New job**, **Rotate token**, **Disable / Enable**, **Delete** (typed confirmation; deletes the job's history, never storage) |
| **New job** / **token shown once** | admin | Job name (same rules as the agent's `job`); the minted token as `BL_REPORT_TOKEN=…`, shown once |
| **Job detail** | all | Config summary from the latest report (recipe, sources, schedule, tiers and buckets, `skip_unchanged`), run history (paged, 50 rows a page), verification history per tier (with hide markers and expected **lifecycle hides**), current size **warnings** (§6.3; nothing to acknowledge), current findings (admins get **Acknowledge hide markers**, audit-logged), the health endpoint URL (without any token). Admins also get rotate / revoke token, disable / enable, delete |
| **Run detail** | all | Timeline, per-source status and sizes, `content_hash`, object keys per tier (or, for `unchanged`, the upload it matches, with a link), agent version, redacted error |
| **Buckets** | all | Endpoint, bucket, list-key id (last 4 characters only; the key is never shown), last listing time and result |
| **Alerts** | all | Configured channels (the URL's host only, never a path, topic or secret), recent alert events. Admins: **Send test alert** (POST + CSRF, audit-logged) |
| **Users** | admin | Users, roles, state, last login; create, change role, disable/enable, force password change, revoke sessions, delete |
| **Release notes** (`/release-notes`) | all | The running version's `CHANGELOG.md` section, the build channel and revision. Dev and main builds show `[Unreleased]` plus the latest release instead |

**Version badge and upgrade notice.** Every page, including login and setup, carries a
badge top right. The images take a `CHANNEL` build arg (`BL_BUILD_CHANNEL`): `release` for
a GitHub release, `main` for a push to `main`, `dev` for a push to `dev` (and anything built
without the arg). A release build shows `v0.1.0` linked to its GitHub release; a `main` or
`dev` build shows `0.1.0 · dev · 1a2b3c4` in a different colour, linked to the commit. The
hover text is `version_string()`. Logged-out pages show the version and the channel word
only (no revision, no commit link, no hover text), so they disclose no more than
`/api/v1/meta`'s version. The wheel bundles `CHANGELOG.md` as `backup_ledger/_CHANGELOG.md`.
On a `release` build, a logged-in user whose `users.last_seen_version` differs from the
running version gets a "What's new in v<version>" panel (a no-JS `<dialog open>`) on any GET
page, with that version's changelog section and a link to the GitHub release; **Got it**
(POST + CSRF) records the version. Users created on a version start with it recorded, so a
fresh install shows nothing. Dev and main builds never show the panel (their version does
not change per build). The changelog's small Markdown subset (headings, bullets, `code`,
bold, `http(s)` links) is rendered with everything else escaped; no raw HTML passes
through.

Run history collapses consecutive `unchanged` runs into one row ("unchanged ×23, from
2026-12-14 01:00 UTC to 2026-12-14 23:00 UTC, against run 6f1c2c8e"), so an hourly job
stays readable: a day of an idle hourly job reads as one upload row and one collapsed
row. The Jobs page sorts failing jobs first (by the status precedence of §6.3), then jobs
pending their first verification, then awaiting, ok jobs with a size warning, ok and
disabled ones. No page renders a
secret, a token, a list key or an object's content; a test renders every page with known
secret values in the environment and asserts that none appears.

### 6.3 Bucket verification and job status

The server holds both the reports (claims) and the listing (evidence). That's what lets
it say *why* there's no new object: looking at the bucket alone, "nothing changed" and
"the backup didn't run" look the same.

- The server holds a **list-only key per bucket** (B2: `listFiles` only, bucket
  restricted; see [providers](providers.md)), from env vars named in `server.yml`. Keys
  are never written to the database.
- Every `verify_interval` (default 1 h) and shortly after each final report, for each
  job and tier it runs `ListObjectVersions` under `<job>/<tier>/` and records: newest
  object key, size, last-modified, and any **hide/delete markers**. It only lists
  buckets named in its config; a report naming another bucket is "not verified: no list
  key for bucket".

**Which runs are verified.** Recent ones: runs received in the last 3 days (at most 500),
plus the run the newest `unchanged` run points at and the last `uploaded` run, so a long
idle streak still has its reference. A run outside that window keeps the verdict it had.
Older objects are not re-checked, because lifecycle rules legitimately expire them.

**Verifying an `uploaded` run.** Verified when every object it reports exists as the
**current** (not hidden) version in its tier, with the reported encrypted size. A
reported object that is **missing** from the listing is `not verified`; one that is
**hidden** (a delete marker is now the latest version) is **tamper**.

**Verifying an `unchanged` run.** The server looks up the run named in
`unchanged_since` (it has that run's earlier report) and checks:

1. the referenced object in the finest tier (and any other object `unchanged_since`
   lists) still exists as the **current**, not hidden, version;
2. its size equals the size recorded when that upload was reported;
3. the `content_hash` of the referenced run's report equals this report's
   `content_hash`.

If all hold, the run is **verified-unchanged**. If the referenced object is missing or
hidden, or the size or hash disagrees, that's an **inconsistency** alert: the agent
claims nothing changed since an object that isn't there (or isn't what it was). An
inconsistency is raised for the **newest** `unchanged` run only, so an old reference that
a lifecycle rule has since expired never reads as tampering; older `unchanged` runs just
show their own verdict. If the
server never received the referenced run's report (e.g. the outbox gave up during a
long outage), it checks the key and size from `unchanged_since` against the listing and
marks the run `not verified: reference not previously reported` without a tamper alert;
the next forced upload settles it.

**Bucket-only age check, per tier.** Independently of reports, the newest object in
each tier must be younger than that tier's **upload interval** plus grace (§6.4). The
upload interval is not the schedule interval, because skips are expected:

| Tier | Upload interval |
|---|---|
| finest (`frequent`, or `daily` without `frequent`) | effective `max_upload_age` + one schedule interval |
| `daily` (when `frequent` is used) | 1 day + one schedule interval |
| `weekly` | 7 days + one schedule interval |
| `long` | 31 days + one schedule interval |

Every upload goes to the finest tier and due tiers force an upload each period (§4.6),
so no tier has a planned gap and one rule per tier is enough. A tier with **no current
object at all** is `not verified: no object in <tier>`. When the exceeded tier's latest
claim is `unchanged` the result is `stale` (the agent keeps saying nothing changed but no
upload happened); when it is `uploaded` the result is `not verified`. If the **latest
final run `failed`** no age verdict is made: the failure is the explanation (and the
`failed` status already alerts); the ages are still recorded. The **effective
`max_upload_age`** is `min(reported max_upload_age, max_upload_age_limit)` from
`server.yml`, so an agent can't widen its own window by reporting a huge value.

**Status values.** This is the one place the statuses are defined; the rest of the doc
uses these names.

| Status | Kind | Meaning | Healthy? |
|---|---|---|---|
| `running` | run, reported | the agent started a run (best-effort report) | — |
| `uploaded` | run, reported | a new object; **verified** once the listing shows it | yes, once verified |
| `unchanged` | run, reported | nothing changed and no tier due, so nothing uploaded; **verified** against the object it points to | yes, once verified |
| `failed` | run, reported | the agent reported failure, with the redacted reason | no |
| `overlap` | event, reported | a tick was not started because the previous run was still going (§4.9); carried in the next report | no after N in a row (default 3) |
| `missed` | job, derived | no final report by `next_run_at + grace` (§6.4) | no |
| `not verified` | job, derived | reported, but the listing disagrees (missing, hidden, wrong size, or the bucket-only age check fails) | no |
| `stale` | job, derived | reports keep arriving (typically `unchanged`), but the newest verified upload is older than the effective `max_upload_age` + one schedule interval + grace | no |

Four states are added beyond the table: `verification_failing` (a listing itself failed:
bad or missing list key, provider error, a bucket not in `server.yml`; ranks just after
`not verified`), `revision` (the agent's `api_revision` is outside the accepted range;
ranks between `failed` and overlaps), and the healthy `awaiting` (no report yet) and
`disabled`, which never alert.

`stale` is what catches an agent that keeps saying "unchanged" but never uploads: the
claims are well-formed, the referenced object may even be fine, but the forced upload
didn't happen. `missed` is the silent agent; `not verified` is the agent whose claim
the listing contradicts. A job's badge shows the worst current state; precedence:
inconsistency/tamper > `not verified` > `stale` > `missed` > `failed` > overlaps > ok.
**Warnings** (the size check below, issue #15) sit outside this chain: they never set
the badge or fail health. A job whose only issue is a warning is `ok`
(`/health/jobs/<job>` 200, runs stay `verified`), with a *size warning* marker on the
Jobs page and the warning listed on the job page; alongside a real problem the problem
sets the badge and the warning is still listed.

- **Tamper signals** raise an alert even when the newest object is fine: a new
  hide/delete marker under the job's prefix that isn't the lifecycle rule's own
  scheduled hide (a write-only key on B2 can hide files by name — it can't delete
  locked versions, but hiding is a red flag), an `unchanged`
  run pointing at a missing or hidden object (inconsistency, above), or an object the
  agent never reported. An object far larger or smaller than the job's recent sizes is a
  **warning**, not a tamper signal (below). Details:
  - **Lifecycle hides are expected, not tamper** (issue #14). The bucket setup (§8)
    *requires* lifecycle rules that hide every object after N days, so without this rule
    every job would go permanently red once its finest tier passed its lifecycle age.
    When `lifecycle_hide_after` is set for the tier's bucket (or the job's prefix, §6.1),
    a marker is **expected pruning** and raises no finding when the version it hid was
    uploaded `hide_after` earlier, within `[hide_after − 1 h, hide_after + slack]`
    (slack default 2 d: B2 runs rules once a day and was seen about half a day late;
    S3 rounds to midnight UTC and runs asynchronously). The hidden version is the newest
    version of the same key modified at or before the marker; whether the marker is
    still the latest version doesn't matter. If **no version of the key is left**
    (lifecycle deletes the hidden version a day after hiding, and the marker may outlive
    it for a while), the upload time in the agent's object name
    (`<YYYYMMDDTHHMMSSZ>-…`, §4.3) stands in. A key with versions but none older than
    the marker, a name without a time, a marker outside the window, or a tier without
    `lifecycle_hide_after` keeps today's rule: `tamper: hide marker`. S3 delete markers
    are treated the same way. Why this is safe: a stolen write-only key can only fake a
    "lifecycle-aged" hide of an object that is already as old as the lifecycle age, which
    the provider is about to hide anyway, and lock ≥ lifecycle age keeps the version
    restorable either way; a hide earlier than that still alerts
    ([threat model](threat-model.md), position 1). The `object hidden` finding on the
    latest claim and the `unchanged` inconsistency check don't look at this rule at all:
    a lifecycle hide of the newest claim still alerts, because it means `max_upload_age`
    or the lifecycle age is set wrong. The job page shows expected hides per
    verification as **Lifecycle hides** (`verifications.lifecycle_hides`), so they stay
    visible without being findings.
  - **Hide markers and acknowledgement.** A marker that is not expected pruning is a
    finding until an admin **acknowledges** it on the job page. Acknowledging stores the
    version IDs of the markers that are current findings in `known_markers` (lifecycle
    hides are left alone) and is audit-logged (`finding.acknowledged`); from then on the
    marker is passed to verification as known. Only acknowledged markers are known:
    merely having *alerted* does not hide a marker, so a tamper status stays failing
    (with reminders) until someone looks. A reported object that is hidden *now* stays a
    tamper finding (`object hidden`) after acknowledgement until a newer upload
    replaces it as the latest claim.
  - **Unreported objects.** A current object under the job's prefix that no report
    in the verified window names, modified since the window began, is flagged once it
    is older than 15 minutes (the report may still be in flight: agents upload, then
    report). Findings clear on their own when the object leaves the window.
  - **Size anomaly (a warning).** Over the **current version of each key** in a tier
    (hidden or superseded versions, e.g. lifecycle hides before deletion, don't count),
    the newest object is flagged when it is more than `factor` times the **largest** of
    the previous up to 10 objects (*growth*), or less than `1/factor` of their
    **median** (*shrink*: a host emptied or wiped before backup); at least 3 earlier
    objects are needed. `factor` is `defaults.size_anomaly_factor` (default 3),
    overridable per job with `jobs.<job>.size_anomaly_factor`, and `off` turns the check
    off (§6.1). Comparing to the maximum lets a steady ramp through (each step stays
    under 3x the largest so far) while a sudden spike still fires; the median on the
    shrink side means one small object doesn't lower the baseline. Reasons:
    `anomaly: newest object 4.2x the recent maximum size`,
    `anomaly: newest object 0.2x the recent median size`. Severity is **warning**: it
    is stored with the findings (`job_findings.kind = anomaly`) and shown, it alerts once
    when it appears as kind `warning` (ntfy priority `low`, no reminders, a recovery
    when it clears), and it never fails health or makes a run `not verified`. It clears
    on its own with the next in-range object, or when a new size becomes the norm (the
    next same-size upload is no longer above the maximum). There is nothing to
    acknowledge. Why a warning is enough: a write-only key can't destroy older locked
    versions, so a planted or garbage object costs storage, not restorability, and the
    other tamper signals (markers, unreported objects, inconsistencies) are unchanged.
- What verification does **not** prove: that the ciphertext decrypts or that the dump is
  restorable. That's the restore test (§7.3).

### 6.4 Missed-run detection, grace and overlaps

- Expected schedule comes from the agent's reports (`schedule`, `timezone`,
  `next_run_at`); `schedule_override` in `server.yml` replaces it per job (useful before
  the first report). With an override the next expected run is the first cron tick after
  the latest final report (or after the job was first seen or created, when there is
  none), evaluated in the job's timezone; the override always wins over the report.
- **Grace** scales with the interval: default `max(5m, 25% of the schedule interval)`
  plus the agent's jitter, capped at 1 h in total (hourly job: 15 min + 6 min = 21 min;
  nightly job: 1 h). An admin can override it per job (`grace:` in `server.yml`).
- A job is **`missed`** when `now > next_run_at + grace` with no new final report.
  Separately, the bucket-only age check (§6.3) flags a tier with no new object for
  longer than it allows: `not verified` if the reports say `uploaded`, `stale` if they
  say `unchanged`. Either alone raises an alert: a silent agent and an agent that
  reports success (or "unchanged") without uploading are both caught. An `unchanged`
  report counts as a report: it resets the missed timer (and is then verified on its
  own terms).
- **Overlaps.** Ticks the agent skipped because a run was still going arrive in the
  next report's `overlaps` list. They're shown on the job and don't count as `missed`;
  after `overlap_alert_after` (default 3) consecutive overlaps the server alerts. If a
  long run's `running` report was lost, the server may flag `missed` before the final
  report arrives; the final report then clears it.

### 6.5 Health endpoints

- `GET /health/jobs/{job}` → `200 ok` or `503 <reason>` (`missed run (due 03:30)`,
  `last run failed: …`, `not verified: newest object 3d old`, `stale: last upload 49h
  ago, 48 unchanged reports since`, `inconsistent: unchanged since a hidden object`,
  `tamper: hide marker`, `3 overlaps in a row`). `uploaded` and `unchanged` runs that
  are verified are healthy.
- `GET /health` → `200` if every enabled job is healthy, else `503` listing the failing
  jobs, one `<job>: <reason>` line each. A disabled job is left out; an unknown job is
  `404 unknown job`; a disabled job answers `200 disabled`; a job awaiting its first
  report answers `200 awaiting first report`; a job that has reported but not been
  verified yet answers `503 pending first verification` (a monitor sees it for under a
  minute after the first report).
- Plain-text body, short, built for monitors that match on status or body text. They
  read the status the background worker stored (§6.10) and do no listing themselves, and
  they are exempt from session auth: `BL_HEALTH_TOKEN` is their only guard.
- Optional `BL_HEALTH_TOKEN`: when set, health endpoints need `?token=` or a bearer
  header; when unset they're open and reveal only job names and status (**Proposed — to
  confirm**: unset by default, documented as "set it if the server is reachable beyond
  your LAN").

### 6.6 Alerts

- Channels (from `server.yml`): generic **webhook** (JSON POST, optional HMAC signature
  header) and **ntfy** (topic URL + optional token). One alert on state change (ok →
  failing), one reminder per `realert_interval` (default 24 h), one recovery message.
  The state is kept per (job, kind) in `alert_states`, so a restart neither repeats nor
  loses an alert. If **every** channel fails to deliver, the state is not advanced and
  the send is retried five minutes later; failures are stored as `alert_events` (error
  class or HTTP status only, never the URL or a secret).
- **Webhook signature.** With `secret_env` set each request carries
  `X-Backup-Ledger-Timestamp` (Unix seconds at send time) and
  `X-Backup-Ledger-Signature: sha256=<hex>`, the HMAC-SHA256 of the ASCII string
  `"<timestamp>.<raw request body>"` keyed with the secret. The timestamp is inside the
  signed message, so a captured request cannot be replayed with a fresh one. A receiver
  recomputes the HMAC over the header's timestamp, the dot and the exact body bytes,
  compares in constant time, and **rejects a timestamp more than 5 minutes from its own
  clock** (the replay window). Python:
  `ok = hmac.compare_digest(sig, "sha256=" + hmac.new(secret, ts.encode() + b"." + body,
  "sha256").hexdigest()) and abs(time.time() - int(ts)) <= 300`. The body is
  `{"event","job","kind","state","reason","at","server_url"}` (`event`: `alert`,
  `reminder`, `recovery` or `test`). Without a secret the request is unsigned.
- **ntfy** alerts and reminders for `tamper`, `failed` and `missed` use priority `high`;
  `warning` (size anomaly) alerts and recoveries use `low`; everything else, recoveries
  and tests included, `default`.
- **Warnings alert once.** Kind `warning` sends one alert when it appears and one
  recovery when it clears, but no reminders: it is not a health failure.
- A job that is **disabled**, or goes back to *awaiting*, recovers: its failing kinds
  send one recovery message and stop.
- **`alerts test`** (CLI) and the admin **Send test alert** button send an `event: test`
  message on every channel; neither touches any job's alert state.
- Events: run `failed`, run `missed`, `not verified`, `stale`, inconsistency (an
  `unchanged` run pointing at a missing, hidden or different object), tamper signal,
  consecutive overlaps, agent revision outside range, verification itself failing (bad
  list key, provider error), and size warnings (lower priority). `unchanged` on its own
  never alerts.

### 6.7 SQLite schema sketch

The database (`/data/backup-ledger.db`, SQLite with WAL, `foreign_keys=ON` and a busy
timeout) holds history, derived state, accounts and **hashes**: report-token SHA-256s,
session-ID SHA-256s and Argon2id password hashes. It holds no usable secret: list keys,
alert secrets and the health token live only in env (named from `server.yml`), and no
plaintext password, session ID or token is ever stored. Models:
`backup_ledger/server/models.py`; timestamps are UTC.

```
jobs(id, slug UNIQUE, enabled, created_at, created_by, schedule, timezone, grace_s,
     recipe, host, agent_version, api_revision, skip_unchanged, max_upload_age_s,
     next_run_at, first_seen_at, last_report_at, last_final_report_at, last_run_pk,
     last_upload_run_pk, last_change_run_pk, consecutive_overlaps,
     status, status_detail, status_changed_at)       -- first_seen_at NULL = awaiting first report
job_tiers(id, job_id, tier, bucket, expected_interval_s, is_finest)
runs(id, job_id, run_id UNIQUE(job_id, run_id), status, host, agent_version,
     api_revision, recipe, started_at, ended_at, next_run_at, bytes, content_hash,
     overlaps, unchanged_since_run_pk, unchanged_since_run_id,
     unchanged_since_uploaded_at, unchanged_since_bytes, verify_status, verify_detail,
     verified_at, error, received_at, updated_at)
run_uploads(id, run_pk, tier, bucket, object_key, etag, bytes, is_reference)
run_sources(id, run_pk, name, type, status, bytes, files)   -- uploaded/failed runs only
run_overlaps(id, job_id, tick_at, reported_in_run_pk)       -- only if an agent sends tick times
verifications(id, job_id, tier, checked_at, newest_key, newest_bytes, newest_at,
              matched_run_pk, hide_markers, lifecycle_hides, unknown_objects, status,
              detail)
bucket_checks(id, bucket, checked_at, status, detail)
alert_events(id, job_id, kind, state, sent_at, channel, detail)   -- job_id NULL for tests
alert_states(id, job_id, kind, failing, last_sent_at, reason)      -- UNIQUE(job_id, kind)
known_markers(id, job_id, tier, object_key, version_id, marker_at, first_seen_at,
              acknowledged_at, acknowledged_by)      -- UNIQUE(job_id, tier, version_id)
job_findings(id, job_id, kind, reason, tier, object_key, found_at, recorded_at)
restore_tests(id, job_id, tested_at, result, note)          -- 0.3
job_tokens(id, job_id, token_sha256 UNIQUE, created_at, created_by, revoked_at,
           last_used_at)                            -- one row with revoked_at NULL per job
users(id, username UNIQUE, password_hash, role, disabled, must_change_password,
      created_at, password_changed_at, last_login_at,
      last_seen_version)               -- last release notes dismissed; NULL = never
sessions(id, id_sha256 UNIQUE, user_id, csrf_token, created_at, last_seen_at, ip)
login_attempts(id, kind, key, failures, window_started_at, last_failure_at, lockouts,
               locked_until)                        -- UNIQUE(kind, key); kind = user | ip
audit_log(id, at, actor, ip, action, target, detail)
```

- `unchanged_since_run_pk` points at the run whose objects an `unchanged` run was
  verified against; `unchanged_since_run_id`, `_uploaded_at` and `_bytes` keep what the
  agent said, for when that run was never reported. The objects an `unchanged` run
  points at are `run_uploads` rows with `is_reference = true`. `last_change_run_pk` is
  the newest `uploaded` run whose `content_hash` differs from the previous upload's; it
  drives "last change" in the UI.
- `runs.overlaps` is the reported count; `jobs.consecutive_overlaps` is the count from
  the latest final report.
- **Row growth.** An hourly job writes about 8,760 runs a year. `unchanged` runs store
  no `run_sources` rows. **Run-history retention** (`history:` in `server.yml`):
  `unchanged` runs are kept `unchanged_days` (default 90), `uploaded` and `failed` runs
  and alert events `keep_days` (default 730), and a run referenced by a kept
  `unchanged` run is kept as long as that run is. A nightly pruning pass deletes older
  rows; it touches only the server's own database, never storage. The newest run of
  each kind that a job's "last run / upload / change" names is also kept. `verifications`
  and `bucket_checks` rows go after `unchanged_days`. With the defaults an idle hourly
  job holds about 2,200 `unchanged` rows plus its uploads.

Migrations via Alembic from the first server release (the code-checkin standard's
migration check applies): `0001` is the initial schema, `0002` adds `alert_states`,
`known_markers` and `job_findings`. `job_findings` is the tamper-level findings and size
warnings (`kind = anomaly`) of a job's latest verification, replaced each time;
`verifications` has one row per tier per verification.

### 6.8 The server's own backup

The server's SQLite is small (run history only; everything needed to rebuild the server
is in `server.yml` and env). A sidecar agent can ship it with the `sqlite` source from
the start, or the server writes a nightly `VACUUM INTO` copy to an export dir that an
agent ships with a `dir` source. The server can verify its own job like any other; a
separate external HTTP monitor on `/health` covers "the server itself is down".

### 6.9 Deployment

- One container, one volume (`/data`: SQLite), plus `server.yml` mounted read-only.
  Listens on HTTP 8080, meant to sit **behind a reverse proxy** (Traefik, Caddy, nginx)
  that does TLS; the UI's access control is the server's own logins (§6.1).
  `BL_TRUSTED_PROXIES` sets which proxy addresses may supply `X-Forwarded-For` and
  `X-Forwarded-Proto`; `BL_BASE_URL` is the public URL (used for Origin checks and the
  setup message).
- `ghcr.io/crzykidd/backup-ledger-server`: Python 3.12 slim, non-root uid 10002, `/data`
  volume, `ENTRYPOINT ["backup-ledger-server"]`, `CMD ["serve"]`, `HEALTHCHECK` on
  `/healthz`. Migrations run on every start (and with `db upgrade`). `serve` uses
  **waitress**, single process with threads: the in-process verification queue and
  background loops need one process, SQLite has one writer anyway, and waitress is pure
  Python with no fork model to tune.
- Needs outbound HTTPS to the storage endpoint(s) and to alert targets; inbound only from
  agents, browsers (through the proxy) and monitors.

### 6.10 The background worker

One daemon thread (`backup_ledger/server/worker.py`) in the server process does all the
work that isn't a request. **The server runs exactly one process**, so there is exactly
one worker: there is no lock file, and running several server processes against one
`/data` is unsupported (SQLite has one writer, and two workers would double-send alerts).
Requests only *enqueue* (`hooks.on_report`, after a final report commits); they never
list a bucket.

- **Verification** of every job every `verify_interval` (default 1 h; `defaults:` in
  `server.yml`), a few seconds after start, and again about **30 s after a final report**
  (debounced per job: later reports inside the window share one verification). For an
  enabled job with a report it lists each tier's bucket under `<job>/<tier>/` with that
  bucket's list-only key, builds the verification input from the recent runs (§6.3), runs
  the pure logic (`backup_ledger/server/logic/`), and stores a `verifications` row per
  tier, a `bucket_checks` row per bucket, the per-run verdicts, the findings and the
  job's status. The database is not held open while listing.
- **Status evaluation without listing** every minute for every job: it recomputes the
  status from the latest verification result, the run history and the clock, which is
  what notices a **missed run** between hourly listings. A job whose newest final report
  has not been verified yet keeps its last verified status until the debounced
  verification runs.
- **Alerts** are evaluated after every status computation (§6.6).
- **Errors.** A listing error (bad key, provider outage, a bucket missing from
  `server.yml`) becomes `verification_failing` for the job and a failed `bucket_checks`
  row; error text is redacted of every secret the server holds before it is stored.
  An unexpected exception is logged and the loop continues; the worker never crashes the
  server.
- **History pruning** once a day (about 03:00 UTC) per `history:` (§6.7); it deletes only
  rows in the server's own database.

---

## 7. Operator tooling: restore and keys

### 7.0 Manual restore (0.1)

0.1 ships no `restore` command (it lands in 0.3). Until then a restore is a short manual
procedure using standard tools. Decrypt on the operator's workstation, never on the
backed-up host or the server: the `age` identity never goes where the agent or server
runs. The unpacked files then go to the target (or throwaway) stack.

1. **Get the bundle.** Either copy a local bundle out of the agent's state volume
   (`local.path`, default `/state/bundles`), or download an object from the bucket with a
   short-lived read key the operator mints for this restore (B2: `listFiles` +
   `readFiles`, restricted to the bucket and `<job>/`; [providers](providers.md)). Any S3
   client works, e.g.:

   ```sh
   aws s3 cp --endpoint-url https://s3.us-west-004.backblazeb2.com \
     s3://backups-example-weekly/forgejo/weekly/2026/12/20261214T033012Z-6f1c0a2b.tar.zst.age \
     bundle.tar.zst.age
   ```

2. **Decrypt and unpack.**

   ```sh
   mkdir restore-out
   age -d -i <identity> bundle.tar.zst.age | zstd -d | tar -x -C restore-out
   # or: age -d -i <identity> bundle.tar.zst.age | tar --zstd -x -C restore-out
   ```

3. **Verify every file against `manifest.json`.** Paths in the manifest are relative to
   the bundle root and each file's `sha256` is bare lowercase hex, so from inside
   `restore-out`:

   ```sh
   cd restore-out
   jq -r '.sources[].files[] | "\(.sha256)  \(.path)"' manifest.json | sha256sum -c --strict -
   ```

   Any `FAILED` line means the bundle is not to be trusted; try an older object.
   Empty directories (`.sources[].empty_dirs`) are in the tar and `tar -x` recreates
   them with their modes; check them with
   `jq -r '.sources[].empty_dirs[]?' manifest.json | xargs -d '\n' -I{} test -d {}`.
   Bundles made by agents older than this change lack empty directories: for a restored
   bare git repository that says "not a git repository", run
   `mkdir -p refs/heads refs/tags` inside each `*.git`.
4. **Restore each source** with the §7.2 steps for its `type`, using the names in its
   `meta` (database, root path, `pg_dump` version). For a recipe-based job, then follow
   the recipe's `restore_notes`. Start the app last.

This procedure is exercised end to end by the agent's Docker e2e test (a real bundle,
`age`, `zstd`, the manifest check and a restore into a fresh Postgres), and by prototype
check 8 (a restore of both the Postgres and the MySQL/MariaDB Forgejo variants). The 0.3 `restore`
command automates exactly these steps.

### 7.1 `restore` command (0.3)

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

The same steps are followed by hand in a 0.1 manual restore (§7.0).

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
2. Restore into a throwaway stack (fresh volumes, no production network access), with
   the manual procedure (§7.0) in 0.1 and `restore` from 0.3.
3. Check the app starts and the data is recent (a known record, a recent commit).
4. Record the result with `backup-ledger-server restore-test record` (0.3); the job's
   health endpoint can warn when a test is overdue.
5. Delete the throwaway stack and let the read key expire.

### 7.4 Key-provisioning helper

One sidecar per job means one write key per job per tier the job uses, plus a report
token. The operator CLI does this in one step:

```
backup-ledger keys create --job sonarr                                   # daily,weekly (default)
backup-ledger keys create --job forgejo-db --tiers frequent,daily,weekly # hourly job
backup-ledger keys create --job documents --tiers daily,weekly,long
```

`--tiers` defaults to `daily,weekly` (the required tiers); `frequent` and `long` are
added only when the job uses them, and the helper refuses a set without `daily` and
`weekly`.

- Runs **only on the operator's workstation** (a `pipx` install of the package, or a
  throwaway `docker run --rm` of the agent image on the workstation). It is never
  deployed with, or run inside, the agent or server.
- Uses the **admin key**, supplied for that one command (prompt or env). The admin key
  stays offline and is never stored where the agent or server runs.
- For each tier it creates a key restricted to that tier's bucket and to the name prefix
  `<job>/`, with exactly the write-only capability set (B2: `writeFiles` only). It
  refuses to create anything broader, and never creates list, read, delete or
  `writeFileRetentions` capabilities for an agent.
- Prints an `.env` block for the sidecar with one key pair per requested tier
  (`BL_FREQUENT_KEY_ID`/`BL_FREQUENT_KEY`, `BL_DAILY_KEY_ID`/`BL_DAILY_KEY`,
  `BL_WEEKLY_KEY_ID`/`BL_WEEKLY_KEY`, `BL_LONG_KEY_ID`/`BL_LONG_KEY`). It stores nothing
  itself. The report token is not part of it: it's minted on the server (UI or
  `backup-ledger-server token new`, §5.2) and added as `BL_REPORT_TOKEN`.
- `backup-ledger keys revoke --job <job>` deletes that job's write keys (break-glass,
  [threat model](threat-model.md)).
- **B2 first** (0.3). Other providers follow the manual recipes in
  [providers](providers.md) until the helper supports them.

---

## 8. Retention

All pruning is provider lifecycle, bounded below by object lock. On B2 and S3, default
retention is set **per bucket**, so each tier is a bucket (§4.6).

### Worked example: the tier ladder (B2)

| Bucket | Object Lock default | Lifecycle rule | Result |
|---|---|---|---|
| `backups-example-frequent` (optional) | 3 days, governance | prefix `""`: hide after 3 days, delete 1 day after hiding; cancel unfinished large files after 1 day | every upload of a sub-daily job kept ≥ 3 days |
| `backups-example-daily` | 30 days, governance | prefix `""`: hide after 30 days, delete 1 day after hiding; cancel unfinished large files after 1 day | one object per day (every upload for jobs without `frequent`) kept ≥ 30 days |
| `backups-example-weekly` | 180 days, compliance | prefix `""`: hide after 180 days, delete 1 day after hiding; cancel unfinished large files after 1 day | ~26 weeklies at any time |

- A job with only nightly runs uses `daily` + `weekly` and needs no `frequent` bucket.
- `max_upload_age` (default 24 h) must stay well below the finest tier's lock and
  lifecycle age (3 days here), so the object an `unchanged` run points to still exists
  when the server verifies it (§6.3).
- Set `lifecycle_hide_after` on each bucket in `server.yml` to the bucket's lifecycle
  hide age (3d / 30d / 180d / 2557d here), so the markers the rule creates read as
  expected pruning rather than tamper (§6.3). For a per-prefix rule in a shared bucket,
  set it per job and tier under `jobs:` (§6.1). If the two disagree, every lifecycle
  hide is a `tamper: hide marker` finding again, which is loud but safe.
- Lifecycle rules don't delete a locked version, so lock ≥ lifecycle age guarantees the
  floor even if a rule is misconfigured. (Whether B2 lifecycle **hides** a still-locked
  file early and then waits, or waits to hide, is **Unverified** — either way the version
  survives until the lock ends; prototype check 2.)
- Per-job retention in a shared bucket uses **per-prefix lifecycle rules**
  (`<job>/` prefix; on B2 overlapping rules take the smallest value per field, so don't
  combine a short bucket-wide rule with a longer job rule).
- **Lock mode:** governance on the `frequent` and `daily` buckets (a break-glass key
  with `bypassGovernance` can clean up a garbage flood from a compromised host),
  compliance on `weekly`/`long` (nothing can shorten it, including a compromised
  provider account). **Confirmed (decision 3).**

### A longer class (e.g. documents, 7 years)

- Enable the `long` tier for that job: first upload of each month also goes to bucket
  `backups-example-long` with a default lock of 2557 days (7 years; B2 allows 1–3000
  days) and a lifecycle rule hiding at 2557 days.
- Cost check before enabling: monthly bundle size × 84 months stored.

### Cost sanity (B2 list price, verify at signup)

A 300 MB job, nightly: 30 dailies + 26 weeklies ≈ 17 GB → well under a dollar a month.

The same 300 MB job **hourly** (storage at steady state; lifecycle's extra day before
deletion ignored):

| Setup | Objects kept | Stored |
|---|---|---|
| Earlier design: every run uploads, one 30-day bucket (+ weekly) | 720 + 26 | ≈ 224 GB (216 GB of it in the 30-day bucket) |
| Ladder, **no** skip-unchanged: `frequent` 3 d + `daily` 30 d + `weekly` 180 d | 72 + 30 + 26 | ≈ 38 GB |
| Ladder + skip-unchanged, data changes in ~6 hours a day | ~21 + 30 + 26 | ≈ 23 GB |
| Ladder + skip-unchanged, idle data (only the daily forced upload) | 3 + 30 + 26 | ≈ 18 GB |

The ladder does most of the work: frequent copies live 3 days instead of 30. Skip-
unchanged then makes an idle hourly job cost about the same as a nightly one, and keeps
the run history quiet. B2 has no minimum storage duration (unlike providers that bill
90 days for every object), so the short `frequent` lock costs what it says. At B2's
list price per TB-month all of these are a few dollars a month at most; verify current
prices at signup.

---

## 9. Open decisions

The maintainer confirmed the proposed defaults on 2026-12-13. Decisions 6 and 11 were
decided at the start of the 0.2 phase (also 2026-12-13): both changed from their
proposed defaults, which are noted as superseded.

| # | Decision | Default | Why |
|---|---|---|---|
| 1 | YAML config + env secrets vs env-only | **YAML in git + secrets only via env** (`*_env` references); every field also has a `BL_…` env override | Source lists and excludes are structured and belong in review; secrets stay out of git. **Confirmed by the maintainer (2026-12-13)** |
| 2 | One bucket per job vs one bucket with prefix-restricted keys | **One bucket per tier** (frequent / daily / weekly / long), **shared by all jobs**, with **per-job prefix-restricted write keys** (one per tier the job uses) and one list key per bucket for the server | Default lock is bucket-wide, so tiers must be buckets anyway. B2 prefix restriction limits `writeFiles` (and therefore hide) to the job's prefix, so one compromised host can't touch another job. Per-job buckets would multiply buckets and server keys for no extra isolation. **Confirmed by the maintainer (2026-12-13)** |
| 3 | Retention numbers per class | **Service state:** `daily` 30 d (governance) + `weekly` 180 d (compliance). **Sub-daily jobs** (e.g. an hourly database job): add `frequent` 3 d (governance). **Documents / long-horizon data:** add `long` monthly, 7 y (compliance). **Config-only jobs** (tiny): same as service state | Covers "noticed a problem a few weeks late" and half a year of history at negligible cost; `frequent` keeps hourly copies only as long as they're useful (§8). **Confirmed by the maintainer (2026-12-13)** |
| 4 | Local copy beyond the last N | **v0.1: last 3 encrypted bundles in the agent's state volume only.** Later (0.3): optional second destination `local_dir` (e.g. a NAS mount) with its own keep-N, still encrypted | The NAS copy is useful but is just another write target; keep 0.1 minimal. **Confirmed by the maintainer (2026-12-13)** |
| 5 | Agent schedule default | **No default — `schedule` is required for the scheduler; one-shot needs none.** Examples use a nightly time (or hourly for the database-only job) and the default jitter | A silent default would collide with hypervisor backup windows; forcing a choice is safer. **Confirmed by the maintainer (2026-12-13)** |
| 6 | Server auth in v1 | **Local user accounts in v1** with a hardened first-run setup (one-time setup token in `/data/setup-token`), Argon2id passwords, rate-limited login, server-side sessions, CSRF + Origin checks, strict security headers, `admin`/`viewer` roles and an audit log (§6.1). Agent and monitor paths keep their own tokens. Later: TOTP, then OIDC. *Superseded default: no in-app auth, a read-only UI behind forward-auth or on the LAN, admin actions in `server.yml` + CLI* | The server now has admin actions in the UI (jobs, tokens, users), which need real access control; relying on every operator's forward-auth being correct was the weakest link, and a LAN-only UI is still reachable by anything on the LAN. **Confirmed by the maintainer (2026-12-13)** |
| 7 | Error-string redaction (replaces log tails) | **No `log_tail` in reports.** A short `error` string (≤ 2 KiB), redacted on the agent per §5.5 (literal secret values; URL userinfo, bearer/Authorization, age secret keys, PEM, `KEY=`-style pairs; no file names), re-applied on the server; same rules for `command` stderr | Less data leaving the host, less to redact, smaller server. The agent's own logs stay local. **Confirmed by the maintainer (2026-12-13)** |
| 8 | Extension mechanism | **Source primitives (code, entry-point registry) + recipes (YAML presets in `recipes/`) + the `command` source** | New apps need a recipe, not code; primitives stay few and reviewable; third parties can add primitives without forking. **Confirmed by the maintainer (2026-12-13)** |
| 9 | `command` source contract | Per §4.2.3: scrubbed env (`BL_OUTPUT_DIR`, `BL_JOB`, `BL_RUN_ID` + listed `env:` only), success = exit 0 + non-empty output, process-group kill on timeout, non-root, non-dumpable agent, fixed toolbox, extend with `FROM backup-ledger-agent` | Covers the long tail without giving scripts the agent's credentials. **Confirmed by the maintainer (2026-12-13)** |
| 10 | Skip-unchanged | **Reinstated** (reverses the earlier "removed"). `upload.skip_unchanged: true` by default: a run whose `content_hash` matches the last successful upload, with no tier due, uploads nothing and reports `unchanged`; `upload.max_upload_age` (default 24 h) forces an upload anyway. The skip is decided from local state only. The server verifies `unchanged` runs against the object they point to and flags `stale` when uploads stop (§6.3) | Sub-daily schedules make "every run uploads" costly and noisy; the server turns "no new object" into an explained, verified state instead of a gap. A false "changed" costs one upload; a false "unchanged" is bounded by `max_upload_age` and `stale`. **Confirmed by the maintainer (2026-12-13)** |
| 11 | Report-token issuance | **An admin creates the job and mints its token in the UI** (or `backup-ledger-server token new --job <job>`); the token is shown once, only its SHA-256 is stored, in the database; one active token per job, bound to that job; rotation invalidates the old token immediately. A job exists from minting and shows *awaiting first report* until the agent reports (§5.2). `server.yml` `jobs:` entries are optional overrides only. *Superseded default: minted operator-side by `backup-ledger token new`, hashes in `server.yml`, jobs self-register on first report* | With an admin UI, minting where the hash is stored is simpler and rotation needs no config edit or reload. The server briefly sees the plaintext at minting, which grants nothing it doesn't already have: a compromised server can already fake any status. A hash in the database grants nothing. **Confirmed by the maintainer (2026-12-13)** |
| 12 | Tier ladder (was: run-tier gap handling) | **`frequent` (optional) / `daily` / `weekly` / `long` (optional)**, one bucket each (§4.6). Every upload goes to the finest tier; a periodic tier with no upload in its current day / ISO week / month is **due** and forces an upload, and the same ciphertext goes to the finest tier and every due tier. Generalises the earlier "week's first bundle goes to both `run` and `weekly`" rule; `run` is renamed `daily` | Frequent schedules don't multiply long-locked storage; every tier still gets an object every period, so verification stays one rule per tier. A nightly-only job needs just `daily` + `weekly`. **Confirmed by the maintainer (2026-12-13)** |
| 13 | One job per agent vs several jobs in one agent config | **One sidecar = one job = one schedule** for 0.1. To back up a database hourly and a file tree nightly, run two sidecars (§4.10 example). No per-source schedules. Several jobs (or schedules) per agent is deferred to "Later" (§10) | Keeps config, local state, `/healthz`, report token and write keys one-to-one with a job; a second sidecar costs little. **Confirmed by the maintainer (2026-12-13)** |
| 14 | Interval-scaled scheduling | **`jitter`** default `min(10m, 10% of interval)`, rejected if ≥ interval; **grace** default `max(5m, 25% of interval)` + jitter, capped at 1 h, overridable per job in `server.yml`; a tick that fires while a run is still going is skipped and reported as an **`overlap`**, alert after 3 in a row; **hourly** is the finest supported schedule (§4.9) | Fixed 10 min jitter and 1 h grace don't fit an hourly job; overlaps must be visible rather than silently queued; sub-hourly full dumps belong to PITR tooling. **Confirmed by the maintainer (2026-12-13)** |

---

## 10. Roadmap and prototype checks

### Prototype checks

The 0.1 build runs **in parallel** with these checks (maintainer decision, 2026-12-13).
They are **pending flags, not gates**: an unverified item stays marked *unverified* in
[providers](providers.md) and in the docs, nothing is blocked on it, and the operator
decides when to trust a deployment with real data. Suggested order of attention:

- **Before relying on a deployment for real data:** #1 (write-only key), #2 (lock +
  lifecycle), #9 (`command` isolation), #7 (`mysqldump` read-only user) and #8 (Forgejo
  recipe paths, including a restore of the Postgres and MySQL/MariaDB variants).
- **Not needed for 0.1:** #3 (server, 0.2); #4, #5, #6 (recipes for apps not in 0.1; the
  `sqlite` primitive ships in 0.1, but no recipe depends on it until #5 passes); #10
  (later); #11–13 (only affect how often skip-unchanged skips).

`keycheck` output (§4.11) from real deployments is accepted evidence for check #1.

If a check disproves something, the design and the code are fixed, and the result goes
in [decisions](decisions.md).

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
   gone after. Confirm what the lifecycle does to a still-locked file, and whether the
   hide marker is removed together with the hidden version after
   `daysFromHidingToDeleting` or lingers alone for a while (the lifecycle-hide rule, §6.3,
   falls back to the time in the object name for a lone marker). Partial real-world
   evidence (issue #14, see decisions 2026-12-24): lifecycle hides land about 3.5 days
   after upload on a 3-day rule.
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
7. **`mysqldump` / `mariadb-dump` with a read-only user** (pending): the minimal
   grants for `--single-transaction --no-tablespaces` (with triggers, views, events and
   routines), and which client works against current MySQL and MariaDB servers.
8. **Forgejo recipe paths, on Postgres and on MySQL/MariaDB** (pending): data-dir
   layout in the official image, which subfolders are safe to exclude (logs, queues,
   indexers, tmp), and that each variant (`forgejo-postgres`: `pg_dump` + data dir;
   `forgejo-mysql`: `mysqldump`/`mariadb-dump` + data dir) restores into a working
   instance by following the manual restore procedure (§7.0), including the mode-600
   files (`gitea/conf/app.ini`, `gitea/jwt/`): run the files sidecar as Forgejo's uid,
   confirm `backup-ledger-agent check` reports no unreadable paths, and confirm `ssh/**`
   is the only exclusion needed for a non-root sidecar. Repeat for Gitea before a later
   `gitea-*` recipe ships.
9. **`command` source isolation in the agent image**: from a test script, reading
   `/proc/1/environ`, `/proc/<agent pid>/environ` and `/proc/<agent pid>/mem` fails; the
   script's `env` shows only the allowed variables; a timeout kills grandchildren of the
   script (process group).
10. **PVE notification webhook** (for "later"): the webhook target (added around PVE
    8.3) can POST a vzdump job result to an arbitrary URL with a secret in a header.
11. **`pg_dump` determinism.** Two `plain` `pg_dump`s of an idle database, a few
    minutes apart, hash the same (same `content_hash`). If they don't, find out what
    varies and whether a `pg_dump` flag fixes it; if nothing does, skip-unchanged
    simply never skips for that job (a false "changed" only costs an upload).
12. **SQLite determinism.** Two SQLite backup-API copies of an idle database hash the
    same (WAL checkpoint state, page reuse and the file change counter may differ).
13. **`dir` re-export stability.** For a `dir` source over an app's own export folder
    (Home Assistant backups, *arr scheduled backups): does an unchanged app re-export
    identical bytes, or does every export differ (timestamps, archive metadata)? This
    decides whether skip-unchanged ever skips for those jobs; with `select: newest` an
    app that hasn't written a new export does hash the same.
14. **Komodo Core recipe** (pending): Core's `/backups` layout (run folders named
    `YYYY-MM-DD_HH-MM-SS` with `STARTED` and `COMPLETE` markers; the stray top-level
    `Stats.gz`), the keys dir (`/config/keys`: `core.key`, `encryption.key`), that a
    root sidecar with `:ro` mounts reads them, that "Rotate server keys" leaves
    `core.key` and `encryption.key` alone (source reading only so far, see decisions),
    and that restoring the keys and then `km database restore` against a restored run
    folder brings up a Core whose Stacks' secrets decrypt.

### Phases (each becomes a build handoff prompt; not written yet)

| Version | Scope | First user |
|---|---|---|
| **0.1** | Agent: `postgres`, `mysql`, `sqlite`, `files`, `dir`, `command` sources; source registry (entry points); recipe loading and the 0.1 recipes (`forgejo-postgres`, `forgejo-mysql`, `komodo`); manifest + `content_hash`; **skip-unchanged** with `max_upload_age`; the **tier ladder** (`frequent` / `daily` / `weekly` / `long`) with due tiers; `age`; S3 `PutObject` (B2 reference); local keep-N; `keycheck` (§4.11) and the `check` source preflight (§4.12); state-dir startup check; `/healthz` + `/status`; built-in scheduler (interval-scaled jitter, overlap recording) + `run --once`; report outbox (sends if `report.url` is set, server not required). CI per the code-checkin standard for the agent image, including recipe validation. No `restore` command: restores follow the manual procedure (§7.0). | A Forgejo stack on Postgres (an hourly `forgejo-db` job plus a nightly full `forgejo` job); a Forgejo-on-MySQL test stack validates the `mysql` recipe; a Komodo Core stack validates `dir` folder mode |
| **0.2** | Server: local accounts with a hardened first-run setup (§6.1), report API, jobs and report tokens minted in the UI/CLI (hashes in the database), bucket verification with list-only keys, **accounting for `unchanged` runs** (verified-unchanged, inconsistency alert, `stale`, per-tier upload-interval checks), missed-run detection with interval-scaled grace and overlap alerts, read-only jobs/job/run pages (last change / last upload, collapsed `unchanged` history), run-history retention, `backup-ledger-server token new`, per-job + overall health endpoints, webhook + ntfy alerts. Server image + Alembic. | Same jobs, now reporting |
| **0.3** | `http` source; `restore` command (+ `--local`); the key helper (`backup-ledger keys create`, B2); optional `local_dir` second destination; restore-test tracking | Apps that need `http` (e.g. *arr API-triggered backups), document stacks |
| **Later** | Several jobs (or schedules) in one agent config (decision 13); a TOTP second factor, then OIDC; PVE/PBS notification webhooks so guest backups show in the same table; more provider recipes tested (S3, R2, MinIO) and in the key helper; server-side size-anomaly checks | — |

**Recipes beyond Forgejo** (Gitea, Home Assistant, Sonarr, Radarr, and others) aren't
tied to a phase. Each is a YAML-only addition in a later minor release (0.1.x or 0.2.x)
and ships once its prototype check passes and is recorded in [decisions](decisions.md).
