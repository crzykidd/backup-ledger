# Decisions

Non-obvious decisions (approach changes, rejected alternatives, workarounds), newest at
top. One entry per decision. The why and what was rejected, not the diff.

---

## 2026-12-13 — 0.1 foundation build: choices that weren't in the design

- **Env overrides.** Top-level scalars use `BL_<FIELD>` (`BL_JOB`, `BL_SCHEDULE`,
  `BL_JITTER`, `BL_RECIPE`) plus aliases `BL_LOG_LEVEL`, `BL_REPORT_URL`,
  `BL_HEALTH_PORT`. Any other scalar is `BL_<SECTION>__<FIELD>[__<FIELD>]`
  (`BL_DESTINATION__TIERS__DAILY__BUCKET`). Lists (`sources`, `recipients`, `exclude`)
  are YAML-only. Overrides apply before recipe expansion and before validation, so the
  secret rules still apply. Rejected: a per-field hand-written table (drifts from the
  schema). Consequence: an env var *named* `BL_X__Y` is read as an override, so don't
  use `__` in credential variable names.
- **Build backend: hatchling**, version read from `VERSION` with a regex pattern; recipes
  are force-included into the wheel and the image also copies them to
  `/usr/share/backup-ledger/recipes` (`BL_RECIPES_DIR` overrides).
- **PID 1 without tini.** `ENTRYPOINT ["backup-ledger-agent"]`, no wrapper (design
  §4.2.3). Zombie reaping and signals become the agent's job in part 3.
- **Checksum default `md5`** (`destination.checksum`), the safe choice for object-locked
  buckets until prototype check #1 settles `sdk-default` per provider.
- **Recipe `example_params`.** Required recipe params (`null`) have no default, so a
  recipe may carry `example_params` that CI uses to expand it. Used only for validation.
- **`max_upload_age` is raised, not rejected,** when shorter than the longest gap between
  ticks (a warning is shown); `jitter` >= the shortest gap is rejected. Gaps are sampled
  over 64 ticks in UTC.
- **Debian's `backup` user.** The image already ships a `backup` user/group (id 34); it
  is moved to uid/gid 10001 instead of adding a second one.
- **`http` source is not in the schema** (design: lands in 0.3); a config using it fails
  with "unknown source type".
- **Tiers must use distinct buckets** (config error), since default lock is per bucket.

## 2026-12-13 — Build 0.1 in parallel with the prototype checks

- **What.** Maintainer decision: the 0.1 build starts now instead of after the prototype
  checks (design §10). Gates: **before the first real (non-test-bucket) upload** by a 0.1
  build, checks #1 (write-only key), #2 (lock + lifecycle) and #9 (`command` isolation)
  must pass; **before the `v0.1.0` tag**, those plus #7 (`mysqldump` read-only user) and
  #8 (Forgejo recipe paths, with a restore of both the Postgres and MySQL/MariaDB
  variants). #3 (server), #4–6 (apps not in 0.1), #10 (later) and #11–13 (skip rates
  only) don't gate 0.1; the `sqlite` primitive ships but no recipe uses it until #5
  passes. A check that disproves something is fixed in the design and code before the
  tag, and its result is recorded here.
- **Why.** The lock/lifecycle check (#2) takes days of watching a bucket; waiting on it
  would stall the build for no gain on code that doesn't depend on its outcome.
- **Risk accepted.** Rework if a check fails. Bounded by the gates: nothing touches a
  real bucket before #1, #2 and #9 pass, and nothing is tagged before #7 and #8.
- **Rejected:** "all prototype checks before 0.1 code" (the earlier plan), as above.

## 2026-12-13 — No `restore` command in 0.1; a manual, tested procedure instead

- **What.** The `restore` command stays in 0.3. 0.1 documents a manual restore (design
  §7.0): get the bundle (local copy or a download with a short-lived read key),
  `age -d | zstd -d | tar -x`, check every file against `manifest.json` with
  `sha256sum -c`, then follow the per-source steps in §7.2. The 0.3 command automates
  exactly these steps.
- **Why.** Maintainer decision to keep 0.1 focused on making backups.
- **Risk accepted.** Restores are manual until 0.3. **Mitigation:** the procedure is
  tested as part of prototype check #8, for both Forgejo variants, before `v0.1.0` is
  tagged.
- **Also.** The manual verify step fixes one manifest detail: per-file `sha256` values
  are bare lowercase hex (the `content_hash` keeps its `sha256:` prefix), so the
  manifest feeds `sha256sum -c` directly.

## 2026-12-13 — 0.1 scope: Forgejo first, `mysql` pulled into 0.1, other recipes deferred

- **What.** The first supported app is Forgejo, on Postgres **and** MySQL/MariaDB. The
  `mysql` primitive moves from 0.3 into 0.1. The 0.1 recipes are `forgejo-postgres` and
  `forgejo-mysql` only. `gitea-postgres`, `home-assistant`, `sonarr` and `radarr` leave
  0.1; recipes for other apps are YAML-only additions in later minor releases (0.1.x or
  0.2.x), each shipping once its prototype check passes. `restore` stays in 0.3 and the
  `long` tier stays in 0.1. First user: a Forgejo stack on Postgres (hourly
  `forgejo-db` + nightly `forgejo`); a Forgejo-on-MySQL test stack validates the
  `mysql` recipe.
- **Why.** The first deployment is Forgejo. Supporting both of Forgejo's production
  databases from the start makes the recipe system prove itself on two variants of one
  app (same data dir, different database primitive) rather than on one.
- **Rejected:** shipping five recipes in 0.1 whose paths are all Unverified; recipe
  additions don't need code, so they can follow each check as it passes.

## 2026-12-13 — Proposed defaults confirmed

- **What.** The maintainer confirmed design §9 decisions 1, 2, 3, 4, 5, 7, 8, 9, 10, 12
  and 14 as proposed (13 was already confirmed). Decisions 6 (server auth) and 11
  (report-token issuance) stay proposed and are decided in the 0.2 phase. Lock modes
  (governance on `frequent`/`daily`, compliance on `weekly`/`long`) are confirmed as
  part of decision 3.
- **Why.** Both open ones only affect the server, which is 0.2; nothing in 0.1 depends
  on them.

---

## 2026-12-13 — Skip-unchanged reinstated, with `max_upload_age`

- **What.** Supersedes "Drop skip-unchanged; every scheduled run uploads" (below). Each
  run still collects and hashes everything and computes a `content_hash` over the
  collected content only (sorted source name, relative path, size, SHA-256; no tar
  metadata, timestamps, host, run id or agent version). If it equals the hash of the
  last **successfully uploaded** bundle, that upload is younger than `max_upload_age`
  (default 24 h), and no tier is due, nothing is uploaded and the run reports
  `unchanged`. `upload.skip_unchanged: true` by default. The decision uses local state
  only; the agent never lists or heads the bucket. Lost state means no last hash, so the
  agent uploads. A change of recipient set or tier set also forces an upload, so a key
  rotation takes effect on the next run rather than after `max_upload_age`. The hash
  goes in the manifest and the report, not in the object key.
- **Why.** The maintainer wants sub-daily (down to hourly) schedules that only store
  data when it changed. Every-run uploads at hourly cost ~216 GB for a 300 MB job with a
  30-day lock (design §8). The objection last time was that a skip makes "no new
  object" ambiguous; the server resolves that, because it holds both the reports and the
  listing (next entry). Hashing collected content makes the failure mode safe: a
  non-byte-stable dump only causes a false "changed" (an extra upload); a false
  "unchanged" can't happen for content, and `max_upload_age` bounds everything else.
- **Rejected:** true incrementals / per-file deltas — chain fragility (one lost or
  corrupt link breaks every later restore), lifecycle pruning a base object that later
  deltas still need, needing to read or list the remote to build a delta (the agent
  can't), and little gain for single-file DB dumps, which a per-file delta would
  re-ship whole on any change. Putting the hash in the object key — list-key holders
  would learn which objects hold identical data.

## 2026-12-13 — Server verifies `unchanged` runs; `stale` state

- **What.** An `unchanged` report carries `content_hash` and `unchanged_since` (the
  `run_id`, object keys and size of the upload it matches). The server checks that
  object is still the **current** version with the recorded size and that the earlier
  report's `content_hash` matches → verified-unchanged. Missing or hidden → an
  inconsistency alert. A job whose reports keep arriving but whose newest verified
  upload is older than the effective `max_upload_age` + one interval + grace is
  **`stale`**. The bucket-only age check per tier uses the tier's upload interval
  (`max_upload_age` for the finest tier), not the schedule interval. The effective
  `max_upload_age` is `min(reported, max_upload_age_limit)` from `server.yml` (default
  48 h), so an agent can't widen its own window. Status vocabulary defined once in
  design §6.3: `running`, `uploaded`, `unchanged`, `failed`, `overlap`, `missed`,
  `not verified`, `stale`. The report status `success` is renamed `uploaded` (nothing
  released yet, so `api_revision` stays 1).
- **Why.** This is what makes skips explainable: "nothing changed" (verified against an
  existing object) vs "didn't run" (`missed`) vs "says it ran but nothing is there"
  (`not verified` / inconsistency) vs "keeps saying unchanged but stopped uploading"
  (`stale`). The report stays a claim; `unchanged` is a claim checked against evidence,
  bounded in time.
- **Also.** Server-side run-history retention (`history.unchanged_days` 90,
  `history.keep_days` 730) because an hourly job writes ~8,760 runs a year;
  `unchanged` runs store no per-source rows.

## 2026-12-13 — Tier ladder: `frequent` / `daily` / `weekly` / `long`

- **What.** Supersedes "Run-tier gap: the week's first bundle goes to both buckets"
  (below), which it generalises. `frequent` (optional) gets every upload; `daily` the
  first upload of each day, or every upload when `frequent` isn't used; `weekly` the
  first of each ISO week; `long` (optional) the first of each month. Each tier is its
  own bucket. A periodic tier with no upload in its current period (job `TZ`, local
  state) is **due**, and a due tier forces an upload even if nothing changed; the same
  ciphertext goes to the finest tier and every due tier. Design §4.6 has the decision
  table.
- **Why.** Hourly uploads into a 30-day bucket multiply locked storage by 24. With a
  3-day `frequent` tier the same hourly job stores ~38 GB without skip and ~18 GB when
  idle (design §8). Forcing due tiers means every tier gets an object every period even
  for data that never changes, so the bucket-only check stays one rule per tier.
- **Rejected:** a separate sub-daily prefix in the daily bucket (lock is per bucket);
  letting due tiers receive only the due copy without the finest tier (the finest tier
  would then have gaps and the server's `unchanged` reference could live in different
  tiers).

## 2026-12-13 — Tier naming: rename `run` to `daily`, add `frequent` below it

- **What.** The finest always-present tier is now `daily` (was `run`); the optional
  sub-daily tier is `frequent`. Env vars follow (`BL_DAILY_KEY_ID`, `BL_FREQUENT_KEY_ID`).
- **Why.** Someone with only nightly jobs configures `daily` + `weekly` and never meets
  `frequent`; every tier name says what lands in it. Keeping `run` as the finest tier
  and adding `daily` between would make nightly-only users either carry a redundant
  `run` bucket or have `run` mean "daily" for them and "hourly" for others, and the
  names would describe nothing.
- **Rejected:** `run` + `daily` + `weekly` (above); `hourly` instead of `frequent` (the
  tier also serves every-4-hours or every-15-minutes schedules).

## 2026-12-13 — Interval-scaled jitter and grace; overlaps; hourly floor

- **What.** `jitter` default `min(10m, 10% of interval)`, rejected if ≥ the interval.
  Missed-run grace `max(5m, 25% of interval)` + jitter, capped at 1 h, overridable per
  job in `server.yml`. A tick that fires while a run is still going isn't started; the
  agent records an `overlap`, reports it next time, and the server alerts after 3 in a
  row. Hourly is the finest supported schedule; sub-hourly cron is accepted but
  unsupported for full dumps. Minute-level recovery points belong to the database's own
  PITR tooling, whose output a `dir` source can ship.
- **Why.** Fixed 10 min jitter and 1 h grace were sized for nightly jobs; on an hourly
  job they'd eat most of the interval. Queuing overlapped ticks would hide a schedule
  that's tighter than the job; skipping and reporting makes it visible.
- **Rejected:** queuing the overlapped tick to run right after (can snowball); a
  separate "continuous" mode in the agent (that's what PITR tools are for).

## 2026-12-13 — One sidecar = one job = one schedule (confirmed)

- **What.** Confirmed by the maintainer (2026-12-13). An agent config has one `job`
  and one `schedule`; there are no per-source schedules. An hourly database backup next
  to a nightly full backup is two sidecars (`forgejo-db`, `forgejo`), each with its own
  state, keys and token. Several jobs or schedules per agent is deferred to "Later".
- **Why.** Config, local state, `/healthz`, the report token and the write keys all stay
  one-to-one with a job; a second sidecar is cheap.
- **Rejected for now:** several jobs in one agent config (more config surface, shared
  state and health across jobs, keys per job inside one container); per-source
  schedules (same problems, plus a bundle that no longer matches one run).

## 2026-12-13 — Report tokens minted operator-side; server holds only hashes in config

- **What.** The report token is minted on the operator's workstation
  (`backup-ledger token new --job <job>`, later as part of `keys create`). The sidecar
  gets the token; the server's `server.yml` gets only `job → token_sha256`. Jobs
  self-register on their first valid report. The token stays bound to one job.
- **Why.** Fits the key helper (one command prints the sidecar's whole `.env` block and
  the server line), needs no admin UI, and the server never holds a plaintext token.
  With list keys also coming from env, the server database holds no secrets at all, so
  `BL_SECRET_KEY` and at-rest encryption of keys go away.
- **Rejected:** the server generating tokens and showing them once (needs an admin UI
  and accounts); a shared token for all jobs (breaks "token bound to one job").

## 2026-12-13 — Run-tier gap: the week's first bundle goes to both buckets

> Superseded by "Tier ladder: `frequent` / `daily` / `weekly` / `long`" (above); `run`
> is now `daily`.

- **What.** Every run uploads to the `run` bucket. The first run of the ISO week also
  uploads the same ciphertext to the `weekly` bucket (and the month's first to `long`,
  if enabled). The bundle is encrypted once into the local bundle file and uploaded
  from there to each bucket.
- **Why.** The run tier then never has a planned gap, so verification stays one rule per
  tier: newest object younger than its interval plus grace. The cost is one extra copy
  of one bundle per week in the short-lived run bucket.
- **Rejected:** weekly-only on that day (the run tier would have a one-day gap each week
  and verification would need a cross-tier special case); server-side copy between
  buckets (needs read rights).

## 2026-12-13 — Object key uses a short run id, not a content hash

> Partly superseded by "Skip-unchanged reinstated" (above): `content_hash` is back in the
> manifest and the report. It stays out of the object key, as decided here.

- **What.** `<job>/<tier>/<YYYY>/<MM>/<YYYYMMDDTHHMMSSZ>-<run_id[:8]>.tar.zst.age`.
  `content_hash` is gone from the key, the manifest and the report.
- **Why.** The hash only existed for skip-unchanged. A run id prefix still prevents
  same-second collisions and ties the run and weekly copies of one bundle together, and
  it leaks nothing about whether the data changed to list-key holders. Per-file SHA-256
  in `manifest.json` still proves integrity at restore.

## 2026-12-13 — Slimmer server: no `log_tail`, no local accounts in v1, self-registering jobs

- **What.** Reports carry a short redacted `error` string instead of a log tail. v1 has
  no users, sessions, Argon2, CSRF or roles: the UI is read-only and sits behind the
  reverse proxy's forward-auth or on the LAN. Admin actions (token rotation, schedule
  override, alert channels, list keys) live in `server.yml` and a CLI. Jobs appear on
  their first valid report.
- **Why.** The goal is a central status page with alerts. Log tails are the biggest
  secret-leak risk in a report and duplicate what the agent's own logs have. Accounts
  were most of the 0.2 surface and security risk; most homelabs already run
  forward-auth.
- **Rejected:** local accounts in v1 (moved to "Later", then OIDC); keeping log tails
  with stricter redaction (more to get wrong for little gain).

## 2026-12-13 — Key-provisioning helper on the operator's workstation

- **What.** `backup-ledger keys create --job <job>` (0.3, B2 first) uses the admin key
  on the operator's workstation to create the prefix-restricted write key per tier and
  the report token, then prints the sidecar's `.env` block and the server's token-hash
  line. It is never deployed with the agent or server.
- **Why.** One sidecar per service means many narrow keys; creating them by hand is
  where mistakes (an extra capability, a missing prefix) creep in. The helper only ever
  creates the write-only capability set.
- **Rejected:** a server-side key minting endpoint (would put the admin key on the
  server, the opposite of the security model).

## 2026-12-13 — Drop skip-unchanged; every scheduled run uploads

> Superseded by "Skip-unchanged reinstated, with `max_upload_age`" (above).

- **What.** No content-hash skip, no `max_skip_age`, no `skipped` status.
- **Why.** Storage is cents per month at the sizes involved (design §8). The skip cost a
  content hash, a determinism caveat (dumps can differ byte-for-byte with no logical
  change), a verification special case and a prototype check.
- **Rejected:** content-hash skip (complexity for trivial savings).

## 2026-12-13 — `command` source (reverses "no shell hooks")

- **What.** A `command` source runs an operator-provided script mounted `:ro`; the script
  writes into `BL_OUTPUT_DIR`; exit 0 with non-empty output is success. The script gets
  a **scrubbed environment** (`BL_OUTPUT_DIR`, `BL_JOB`, `BL_RUN_ID` and only the vars
  listed in `env:`), runs as the agent's non-root user with a timeout, and the agent is
  non-dumpable so the script can't read its environment from `/proc` (prototype check).
  Extra tools come from `FROM backup-ledger-agent`.
- **Why.** The primitives and recipes can't cover every app; without an escape hatch
  operators would fork or wrap the image anyway. Keeping the script away from the
  storage keys and report token is what makes it acceptable; even if that failed, a
  script would hold only the agent's write-only rights.
- **Rejected:** passing the full agent env to scripts (hands every script the write keys
  and token); running scripts in other containers (needs the Docker socket or
  `docker exec`).

## 2026-12-13 — Extensibility via source primitives + recipes + entry points

- **What.** A few code **primitives** (`postgres`, `mysql`, `sqlite`, `files`, `dir`,
  `http`, `command`) describe how data is reached. **Recipes** (`recipes/<app>.yml`)
  are YAML presets that expand into sources with params and overrides. Primitives
  register through a Python entry-point group so third-party packages can add sources.
- **Why.** The goal is one sidecar per service across many apps. A new app should need a
  recipe and a compose snippet, not code; primitives stay few enough to review.
- **Rejected:** one source type per app in code (grows without bound, every app a
  release); shell hooks around built-in sources (pre/post hooks with the agent's env and
  unclear failure semantics; `command` replaces them with a clear contract).

---

## 2026-12-13 — Tiers are buckets, not prefixes (on B2 and S3)

> Tier names updated by "Tier naming" (above): `run` is now `daily`, plus optional
> `frequent`.

- **What.** The run/weekly split was first planned as two prefixes in one bucket with
  different locks. Default object lock retention is a **bucket** setting on B2 and S3, so
  each tier (`run`, `weekly`, optional `long`) is its own bucket with its own default
  retention and lifecycle. Jobs share the tier buckets; each job's write key is
  prefix-restricted to `<job>/`.
- **Rejected:** one bucket with the agent setting per-object retention on weekly uploads
  — that needs `writeFileRetentions`, which also lets a compromised host extend locks on
  existing files (irreversible cost attack under compliance). One bucket per job per
  tier — more buckets and server keys, no extra isolation over prefix-restricted keys.

## 2026-12-13 — Server verifies independently with list-only keys

- **What.** A run report is a claim. The server lists each tier bucket with a list-only
  key and only marks a job verified when the reported object exists as the current
  version with the reported size and is recent enough. It also alerts on hide/delete
  markers and objects it was never told about.
- **Why.** A compromised or buggy agent can report success without uploading. Listing
  costs nothing in trust: the key can't read or delete.
- **Rejected:** trusting reports (one compromised host = false green forever); giving
  the server read access to test-decrypt (would put ciphertext access and, eventually,
  pressure to hold the identity on the server).

## 2026-12-13 — Upload with S3 `PutObject`, not rclone

- **What.** The agent uploads with a direct SDK `PutObject` / multipart upload.
- **Why.** rclone by default lists or heads the destination to decide what to copy; a
  write-only key can't. It can be configured around that (`--no-check-dest`,
  `--s3-no-check-bucket`, `--s3-no-head`), but then a large general tool is being bent
  into one call. A direct call has one failure mode and makes "no read, no list" visible
  in the code.

## 2026-12-13 — No Docker socket, no `docker exec`

- **What.** Sources reach data over the network (`pg_dump` as a read-only role) or via
  read-only mounts. App-native exports are shipped with the `dir` source.
- **Why.** Docker socket access is root on the host; it would make the agent the most
  dangerous container in every stack it joins.
- **Rejected:** a `docker exec` source for tools like `forgejo dump`.

## 2026-12-13 — Write-only keys + default object lock + provider lifecycle

- **What.** Agents get write-only keys into buckets with default object lock; pruning is
  done only by provider lifecycle rules, never by the agent or the server.
- **Why.** A compromised host must not be able to delete or overwrite what it already
  shipped. Anything that can prune can also destroy.
- **Rejected:** agent-side pruning (needs delete rights); server-side pruning (makes the
  server a high-value target).

## 2026-12-13 — Encrypt with `age` to public keys

- **What.** Bundles are encrypted with `age` to one or more recipients. The identity
  never touches a backed-up host or the server.
- **Why.** A compromised host can't read past backups even if it gets ciphertext. Multiple
  recipients give a break-glass identity for free. Small, well-reviewed format and tool.
- **Rejected:** restic / kopia / borg — each keeps a repository password (and repository
  access) on the host, and their pruning needs delete rights; a compromised host could
  read or destroy the repository. GPG — far more surface for the same job.

## 2026-12-13 — One repo, two images, one version, API revision window

- **What.** Agent and server live in one repo and one Python package, publish
  `backup-ledger-agent` and `backup-ledger-server` from the same commit with the same
  version. The report API carries an integer `api_revision`; the server accepts a stated
  range, so the two can be upgraded in either order.
- **Why.** The wire contract lives in one shared module; releases can't drift. The
  revision window avoids a lockstep upgrade where producer and server must move together
  before anything works.
- **Rejected:** two repos (contract duplicated, versions drift).

## 2026-12-13 — MIT, public, generic

- **What.** MIT licence, public GitHub repo. No site-specific names, hosts or paths in
  code, defaults or examples; deployments live in the operator's own infra repos.

## 2026-12-13 — Not a git mirror; not a sync-drive target

- **Rejected: git mirror** as the off-site copy of a git server — mirrors copy
  force-pushes and deletions, keep a live write credential on the host, put plaintext at
  the other end, and cover only git data (not issues, attachments, DB).
- **Rejected: consumer sync drives** (e.g. Proton Drive) as the target — no scoped or
  add-only credential, only a full-account session on the host.
- Hypervisor backups (vzdump/PBS) stay the local fast-restore layer; this project is the
  off-site, tamper-resistant layer for service state.
