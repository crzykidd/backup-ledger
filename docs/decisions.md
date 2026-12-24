# Decisions

Non-obvious decisions (approach changes, rejected alternatives, workarounds), newest at
top. One entry per decision. The why and what was rejected, not the diff.

---

## 2026-12-24 — Size anomaly is a warning, against the recent maximum (issue #15)

- **Problem.** The size check (newest object > 3x the *median* of the previous 10, kind
  `tamper`) fired on legitimate steady growth: a repo bundle went 1.17 MB (x4) → 1.39 →
  2.0 → 4.45 → 11.6 MB, the median lagged at about 1.2 MB, and the job read `503` and
  alerted as tamper for about four days. This supersedes the 0.2 server-core decision
  "Size anomaly is a tamper-level alert" below.
- **Growth rule: compare to the max of the previous 10.** Flag when the newest is more
  than `factor` (default 3) times the largest earlier object, at least 3 earlier. On the
  #15 sizes the ratios are 1.2x, 1.4x, 2.2x, 2.6x: nothing fires (the median rule fired
  at 3.8x and 9.9x). A 1.2 → 12 MB jump (10x) still fires, and once one object at the
  new size is in the window the next same-size one no longer exceeds the max, so a step
  clears by itself. **Rejected:** a 2x step against the previous object (the issue's
  option 1); it would still have fired on both observed steps (2.2x, 2.6x). Rejected
  too: an acknowledge flow (option 3); with warning severity there is nothing to clear.
- **Shrink rule (new): below `1/factor` of the previous 10's median.** Catches a host
  wiped or emptied before backup. The median, not the minimum, so one small object
  doesn't lower the baseline. Same `factor`: a separate shrink factor wasn't needed for
  the observed cases, and one knob is easier to explain.
- **Severity: warning.** `VerifyResult.warnings` is kept apart from `findings`, so
  `verified`, `tamper_findings` and the health logic exclude it without special cases.
  In status it is a `warning` condition placed after the whole precedence chain and never
  the state: a job whose only issue is a warning stays `ok` (health 200); with a real
  problem the problem wins and the warning still rides along in `conditions`. In the UI
  it's a *size warning* tag beside the badge (ok jobs with a warning sort just before
  plain ok) and a **Warnings** list on the job page; it is stored in `job_findings` with
  `kind = anomaly` (no migration). Alerts: kind `warning`, one alert when it appears and
  a recovery when it clears, **no reminders** (every other kind is a health failure, so
  there's no existing "non-health reminder" behaviour to copy), ntfy priority `low`. A
  different anomaly while one is still active doesn't re-alert (same per-kind state
  machine as everything else).
- **Why a warning is acceptable (threat model position 1).** A write-only key can't
  delete or overwrite older locked versions, so a planted or garbage object costs
  storage, not restorability; markers, unreported objects and `unchanged`
  inconsistencies stay tamper level, unchanged.
- **Config.** `defaults.size_anomaly_factor` (default `3`) in `DefaultsConfig` rather
  than a constant, so an operator can tune or disable it globally, and
  `jobs.<job>.size_anomaly_factor` overrides it per job. Off is the value `off`, not a
  separate boolean: one key, and YAML 1.1 reads an unquoted `off` as `false`, so both
  spellings work. `0`, `1` and other values ≤ 1 are refused at load with a hint to use
  `off` (`0` would otherwise silently mean off). The window (10) and minimum (3) stay
  constants.
- **History is the current version per key.** Only `is_latest` versions count, so
  superseded versions and hidden ones (lifecycle hides before deletion, #14) neither
  join the window nor stand in as the newest object.
- **No security-model change.** No new rights for the agent or the server.

---

## 2026-12-24 — Lifecycle hides are expected pruning, not tamper (issue #14)

- **Problem.** Every unacknowledged hide marker was `tamper: hide marker`, but the bucket
  setup we document (§8, providers §2) requires lifecycle rules that hide every object
  after N days. A real deployment's `frequent` tier (3-day hide) went red with 47 markers
  after five days; every `daily` tier would follow at 30 days, `weekly` at 180.
- **Where the hide age lives.** `buckets[].lifecycle_hide_after` (optional Duration,
  whole days, ≥ `1d`) plus `buckets[].lifecycle_slack` (default `2d`), and a per-job,
  per-tier override `jobs.<job>.lifecycle_hide_after.<tier>` for the per-prefix rules in a
  shared bucket that §8 already allows. The bucket value covers the documented ladder
  (one rule per bucket); the override is one dict, because without it an operator with a
  longer per-job rule would have to leave the bucket unset (red) or set it wrong for
  that job. Slack stays per bucket: it describes the provider's timing, not the job's.
  Unset = today's behaviour, so nothing changes silently for existing configs.
- **Matching rule.** A marker is expected when the version it hid was uploaded
  `hide_after` earlier, within `[hide_after − 1 h, hide_after + slack]`. 1 h is clock
  skew (fixed, not configurable); 2 d slack covers B2's once-a-day runs (seen ~0.5 day
  late) and S3's round-to-midnight plus async expiry. The hidden version is the newest
  version of the key with `last_modified ≤ marker` (with several versions, the one that
  was current when the marker landed; a re-upload after the hide doesn't matter, so
  `is_latest` on the marker is ignored). S3 delete markers use the same rule.
  - **Lone marker** (no version of the key left): the upload time comes from the
    agent's object name (`…/<YYYYMMDDTHHMMSSZ>-<run>.tar.zst.age`). The issue proposed
    "no version → tamper"; rejected as the only rule, because lifecycle deletes the
    hidden version a day after hiding and, at least on S3, the expired delete marker is
    removed by a later pass, so a lone marker is a normal transient that would flap the
    alert. A name without a parseable time stays tamper, and so does a key whose
    versions are all newer than the marker.
  - **Rejected:** a marker-age-only rule ("marker older than hide_after + delete days is
    pruned"; it says nothing about when the object was uploaded), and auto-acknowledging
    lifecycle markers (it would survive a later config fix and blur the audit log).
- **Security argument.** A stolen write-only key (threat model position 1) can hide its
  own files by name. Under the rule it can do so silently only for an object already at
  the lifecycle age, which the provider is about to hide anyway, and lock ≥ lifecycle age
  keeps that version restorable either way. Any earlier hide still alerts. `object
  hidden` on the latest claim and the `unchanged` inconsistency check don't consult the
  rule, so hiding what matters (the newest objects) is caught exactly as before. Key-name
  times are written by the agent, but a host can only backdate names of objects it
  uploads itself; for a legitimate object the version stays listed until its lock ends,
  so the version rule (not the name) decides any early hide. Residual: a hide inside the
  window (at most about an hour before the provider's own run) and an operator setting
  `lifecycle_hide_after` shorter than the real rule (then real early hides go silent).
  Recorded in the threat model.
- **Cross-check.** A hide age at or below `defaults.max_upload_age_limit` loads but logs
  a warning on start (§8 already says it must stay well above `max_upload_age`). A
  warning, not an error, because the effective `max_upload_age` per job is
  `min(reported, cap)` and is only known from reports; a per-job check at verify time
  was rejected as noise in the verification path.
- **UI and acknowledgement.** Expected hides raise no finding; each `verifications` row
  gets `lifecycle_hides` (migration `0004`), shown as a column next to hide markers, and
  `hide_markers` now counts only markers that are findings. **Acknowledge hide markers**
  acknowledges only the markers listed as findings (before, every unacknowledged marker
  of the job, which would have swept in dozens of lifecycle hides).
- **Prototype check 2 evidence.** The deployment in #14 (B2, 3-day default lock, lifecycle
  hide after 3 days, delete 1 day after hiding) shows: B2 lifecycle hides land about 3.5
  days after upload on a 3-day rule (rules run once a day, about half a day of lag), and
  they appear to the server's list-only key as delete markers in `ListObjectVersions`
  (consistent with check 3). It does **not** show what lifecycle does to a still-locked
  file, because lock equals the hide age here (the lock had just ended when the hide
  landed), and it doesn't show whether the marker is removed with the hidden version
  after `daysFromHidingToDeleting`: 47 markers after five days of an hourly job is
  consistent with markers going away about a day after hiding, but skip-unchanged makes
  the upload count unknown, so it isn't conclusive. The *unverified* markers in
  providers §2 and design §8 stay; check 2 now also asks the lone-marker question.
- **No security-model change.** No new rights for the agent or the server; the server
  still only lists.

---

## 2026-12-24 — Commit and push to `dev` without the per-commit y/n

- **What.** Deviation from `handoff-prompt-workflow` 2.0.0 step 6 ("ask `y/n`, never
  auto-commit, never push"). Once a prompt's work is done, reviewed and `ruff` + `pytest`
  pass, the orchestrating session commits it and pushes to `dev`, then reports. Decided
  by the maintainer on 2026-12-13 ("you are just building the code"); this repo only
  writes code, and deployment is a separate infra session.
- **Still holds.** One commit per handoff prompt (the prompt file and its move into
  `prompts/done/` bundle in); stage named paths only, never `git add -A`; never push to
  `main`; no tag or release cut unless asked. The `CLAUDE.md` snippet stays verbatim from
  the standard; this entry and the note in `standards.md` are the override.
- **Why recorded now.** The rule lived only in one agent's private memory, so fresh
  sessions and spawned agents following the snippet would ask `y/n` again, and readers
  saw a rule the repo didn't follow. An audit on 2026-12-24 also found two commits that
  bundled several prompts (`d4c4267`, `de28d8f`) and one 4-file fix done without a
  prompt (`4b7183b`); those are history, and from now on it's one prompt per commit.
- **Rejected.** Editing the `CLAUDE.md` snippet (the standard says paste it verbatim;
  the override belongs here and in `standards.md`).

---

## 2026-12-13 — Server UI version badge and a per-user "what's new" notice

- **What.**
  - Build channel: both Dockerfiles take `ARG CHANNEL=dev` -> `BL_BUILD_CHANNEL`
    (`release` | `main` | `dev`); `publish.yml` sets it from the trigger (release event,
    push to `main`, push to `dev`). Agent image gets it too, to keep the Dockerfiles in
    step. `ci.yml` is untouched, so CI builds report `dev`. Unset means `dev`.
  - The notice is per user: `users.last_seen_version` (nullable, migration `0003`). It is
    compared with the running version on `release` builds only; users are created with
    the current version recorded, so a fresh install or a new account sees nothing, and
    existing users see the first release's notes after upgrading.
  - No JavaScript: the notice is a server-rendered `<dialog open>` (non-modal, styled as a
    fixed panel) with a POST "Got it" form, which fits the strict CSP. It is rendered on
    GET responses only (a page produced by a POST, such as the one-time token page, must
    not be left through a redirect), and not during a forced password change.
  - Release notes come from `CHANGELOG.md`, bundled in the wheel as
    `backup_ledger/_CHANGELOG.md` (hatch `force-include`, plus sdist include, plus a
    `COPY` in both build stages). One parser; a hand-rolled renderer for the changelog's
    Markdown subset that escapes first and only emits `http(s)` links, rather than adding
    a Markdown dependency whose raw-HTML options would need locking down.
  - Logged-out pages show the version and the channel word, never the revision or the
    commit link, to stay within what `/api/v1/meta` already discloses (the version).
- **Rejected.** A `dev` badge based on `VERSION` containing a pre-release suffix (all
  `dev` builds share the release's number, so it cannot tell them apart); a single
  site-wide "seen" flag (a viewer would never see what an admin dismissed); a JS modal.
- **No security-model change.** No new rights for the agent or the server.

---

## 2026-12-13 — Komodo Core joins 0.1: folder mode for `dir`, a root sidecar, a 05:30 schedule

- **What.**
  - Scope: `recipe: komodo` (Core's own nightly DB export plus its keys dir) ships in 0.1
    next to Forgejo (maintainer decision; issue #10). It is a scope addition, not a
    security-model change: the agent still only reads `:ro` mounts and holds write-only
    bucket keys.
  - `dir` gets `select_type: dir`, `complete_marker` and `max_age` (design §4.2.1,
    §4.12). A folder counts once the marker file exists; `min_age` and `new_since_last`
    use the marker's mtime. The chosen folder is copied with the `files` copier (so empty
    subdirectories and unreadable-file failures behave as for `files`) to
    `sources/<name>/<folder>/`. Top-level files such as Komodo's `Stats.gz` are never
    candidates. `max_age` also applies to file mode.
  - Root sidecar: Komodo writes the backups root, 0600, so the example runs the sidecar
    as `user: "0:0"`, all source mounts `:ro`, no capabilities added. Root only lets it
    read Core's files; it still cannot read, list or delete the bucket. The state dir is
    root-owned (the example says so). Same trade-off as running the Forgejo `files`
    sidecar as root for `ssh/**`.
  - One job, `30 5 * * *`, covering `db` and `keys`: Core's DB backup runs at midnight
    and its "Rotate server keys" procedure at 05:00 on the reference install.
  - Key-rotation finding (Komodo source at commit 92fd75d, 2026-12-11): "Rotate server
    keys" (`RotateAllServerKeys` / `RotateServerKeys`, `bin/core/src/resource/server.rs`
    `rotate_server_keys` / `rotate_keys`, `client/core/rs/src/api/execute/maintenance.rs`)
    rotates each Periphery's key pair and stores the new public key in Core's Server
    records, i.e. in the database. Nothing in it writes `core.key` or `encryption.key`.
    Those change only through separate executions: `RotateCoreKeys` (writes
    `<core key file>.next` then switches) and `RotateEncryptionKey` (writes a new
    `encryption.key`, keeps the old one as `encryption.key.old`, re-encrypts stored
    secrets), neither of which runs by default. So the keys source need not follow
    "Rotate server keys", and the 05:30 slot matters only for the DB records and for
    anyone who schedules those two executions (run the job after them). `encryption.key.old`
    is inside the keys dir and so is shipped, which is what restoring an older DB backup
    after an encryption-key rotation needs. **This is from reading the source and docs, not
    from running Komodo**; it stays flagged pending (design §10, check 14).
    https://github.com/moghtech/komodo/blob/main/client/core/rs/src/api/execute/maintenance.rs
    https://github.com/moghtech/komodo/blob/main/bin/core/src/resource/server.rs
    https://github.com/moghtech/komodo/blob/main/docsite/docs/configuration/encryption.md
    https://github.com/moghtech/komodo/blob/main/docsite/docs/setup/backup.md
- **Why.** Komodo's unit of backup is a folder with a completion marker, not a file;
  shipping a half-written or failed run would look like a backup and not restore. `max_age`
  makes a stopped Komodo schedule a failed job.
- **Rejected.** Two jobs (a `db` job after the DB backup, a `keys` job after rotation):
  rotation does not touch the keys, so it only adds a sidecar. A `command` script that
  picks the folder: it would need the same logic in every operator's repo and loses
  `check`. A new `komodo` source type: `dir` plus `files` already cover it.
- **Noted, not decided.** Komodo's backup docs say the bundled compose files already mount
  `/backups` (from `COMPOSE_KOMODO_BACKUPS_PATH`); the issue saw a compose file without
  it. The recipe header and README tell the operator to verify the mount either way.
  Komodo's docs also advise keeping the DB backup and encryption key apart; here both sit
  in one age-encrypted bundle, so the age identity (kept offline) is what protects stored
  secrets. The issue's `max_age` default of 36h is kept.

---

## 2026-12-13 — Empty directories ship in bundles; Forgejo excludes use the real layout

- **What.**
  - `CollectResult.empty_dirs` (additive, default empty) lists directories with nothing in
    them. `files` and `command` fill it by walking staging; the pipeline checks each path
    like a file path, `BundleFile(is_dir=True)` writes a tar directory entry (mode and
    mtime, uid/gid 0), and the manifest gets `sources[].empty_dirs` (tar paths, always
    present; readers treat a missing key as empty). `dir` ships single files, so it is
    unchanged.
  - Only leaf-empty directories are listed; parents of files are recreated by `tar`.
    Excluded directories stay out; a directory emptied only by excludes is kept, because
    it exists in the source.
  - `content_hash` gets one row `[source, "<dir>/", 0, ""]` per empty directory. A tree
    with none hashes byte-for-byte as before, so the first run after upgrade does not
    re-upload; adding or removing an empty directory changes the hash, since a restore
    would differ.
  - Both Forgejo recipes exclude `gitea/log/**`, `gitea/queues/**`, `gitea/indexers/**`,
    `gitea/tmp/**` (and `ssh/**`). A recipe test runs them against the official data-dir
    layout. The recipes stay UNVERIFIED (prototype check #8 is not closed by this).
- **Why.** A restore test of a real Forgejo backup found `refs/heads` missing in a bare
  repo whose refs were all packed; git then refuses the repo. The old excludes matched
  nothing, so logs and queues were being backed up.
- **Rejected.** Listing every directory in the manifest and the hash (changes every
  existing hash, forces a re-upload for no restore benefit). Having the restorer
  recreate git dirs (a git-specific patch; the generic fix is to ship what exists).

---

## 2026-12-13 — Unreadable files fail the run; `extra_exclude`; Forgejo `ssh/**` excluded

- **What.**
  - A `files` source that cannot read a file or directory raises `SourceError` (run
    `failed`, exit 1) naming the count and the first five relative paths. Paths matching
    the new `allow_unreadable` globs (same matching as `exclude`) are skipped with a
    warning. The other warnings (changed, special, other filesystem) stay warnings.
    Broken symlinks and files that vanish mid-copy count as "changed", not unreadable.
  - Lists in recipe `overrides:` still replace. To add to a `files` exclude list there is
    a new `extra_exclude` field, folded into `exclude` when the config loads, so
    `config show` prints one effective list.
  - `forgejo-postgres` and `forgejo-mysql` exclude `ssh/**` by default; the restore notes
    say a restore regenerates the host keys. `git/.ssh` stays (readable by Forgejo's uid;
    `authorized_keys` can also be rebuilt from the database).
  - Startup (`run --once`, `serve`) checks the state dir is writable; `config validate`
    does not, since it may run elsewhere.
- **Why.** The first deployment ran as uid 10001, could not read Forgejo's mode-600
  `app.ini` and signing keys, and still reported success: a plausible bundle that cannot
  decrypt stored secrets. Failing loudly is the safe default; an operator who really
  wants to skip a path says so. Copying root-owned private host keys off-site is rarely
  wanted, and the keys regenerate harmlessly.
- **Rejected.** A `partial` run status (new status across the report API, server UI and
  alerts for a case a plain failure already covers). `exclude+:` suffix keys (a second
  config syntax, awkward in YAML and for the schema) and a `${recipe}` placeholder
  (substitution inside lists). Recipe `required_paths` (#2 proposal) and a
  `sourcecheck` preflight are left to the `check` subcommand work (#7).
- **Not changed.** `dir` has no `exclude` and its read path is unchanged (it ships files
  by name; an unreadable selected file already errors the run); the security model is
  unchanged: no new agent rights.

## 2026-12-13 — `check` preflight: how each source is probed

- **What.** `backup-ledger-agent check` (design §4.12) probes sources read-only.
  - **Postgres: `psql`, one query.** The image already ships `psql` beside `pg_dump` in
    `/usr/lib/postgresql/<major>/bin/`, and the source already runs it for the version
    check, so no Dockerfile change. One `psql` call returns the server version and the
    count (and first five names) of user tables and sequences the role cannot `SELECT`,
    using `has_table_privilege` / `has_sequence_privilege`. Those honour superuser and
    `pg_read_all_data`, work on every supported server version (the role-membership test
    needs PostgreSQL 14+), and exercise exactly the privilege `pg_dump` reads data with.
    Rejected: `pg_dump --schema-only`, which needs only catalog access and passes for a
    role that can't read any row.
  - **MySQL/MariaDB: the real dump with `--where=1=0` to `/dev/null`.** Parsing
    `SHOW GRANTS` is fragile (roles, wildcards, partial revokes); running the actual
    command (same flags, `extra_args`, connection file) with every row filtered out asks
    the server the only question that matters, and covers SELECT, SHOW VIEW, TRIGGER,
    EVENT and routines. Rejected: grant parsing.
  - **Shared setup.** `postgres.py` and `mysql.py` expose `pg_connection` /
    `mysql_connection` (tools, env, connection args) used by both `collect` and `check`;
    dump behaviour is unchanged.
  - **Optional parallel fields.** `allow_unreadable` and `extra_exclude` (issues #2-#6)
    are read with `getattr(..., [])`, so `check` works before and after those land.
  - **Exit codes.** `0` OK, `3` warnings only (as `keycheck`), `1` any FAIL, `2` bad
    config or unknown `--source`.
- **Known limit.** The Postgres check ignores `extra_args` schema/table filters, so a
  role deliberately limited to some schemas must be granted what the check reads, or the
  check will report a FAIL the real dump would not hit.

---

## 2026-12-13 — Server verification and alerting: acknowledgement, windows and the worker

- **What.** The server's verification (0.2, S3) makes these calls; details are in design
  §6.3–§6.6 and §6.10.
  - **Marker acknowledgement.** Hide markers are findings until an admin acknowledges
    them (`known_markers`, audit action `finding.acknowledged`). Only *acknowledged*
    markers are passed to verification as known. A marker does not stop being a finding
    because an alert was sent: otherwise the next hourly verification would see "no
    findings" and send a recovery for something nobody looked at. Alert state lives in
    `alert_states`, separate from markers.
  - **Unreported-object window.** An object is "unreported" only if it was modified at
    or after the oldest verified run was received, and is older than 15 minutes. Agents
    upload, then report, so a fresh object without a report is normal for a moment;
    objects older than the window (earlier history, lifecycle leftovers) are ignored.
  - **Size anomaly is a tamper-level alert** (superseded 2026-12-24, issue #15: now a
    warning, see the entry at the top). More than 3x the median of the previous 10
    objects (at least 3 earlier) alerts as kind `tamper`, `anomaly:` in the reason,
    high ntfy priority. Rejected: a separate soft "warning" kind. It would need its own
    severity, channel routing and UI for a signal whose whole purpose is catching a
    poisoned or runaway dump; a false positive costs one acknowledgement-free clear
    (the next normal object).
  - **Only recent runs are verified.** Runs from the last 3 days (max 500), plus the run
    the newest `unchanged` run references and the last `uploaded` run. Verifying old
    runs would turn every lifecycle-expired object into a `not verified` or a false
    inconsistency; the newest-unchanged-only rule for inconsistencies has the same
    reason.
  - **One process, one worker thread.** In-process queue and loops, no file lock. The
    server is already single-process (waitress threads, SQLite single writer). Rejected:
    gunicorn workers plus a `/data` file lock (complexity for no gain at this size).
  - **Webhook signature is HMAC-SHA256 over `"<timestamp>.<body>"`**, with the timestamp
    in `X-Backup-Ledger-Timestamp` (send time). S2's first version signed the body only,
    which allows replay of a captured request; receivers now check a 5 minute window.
    Nothing had shipped, so there is no compatibility shim.
  - **A send that fails everywhere is retried.** If every channel fails, `alert_states`
    is left as it was and the send is retried after 5 minutes, so a short outage of the
    alert target does not swallow an alert. Partial success counts as delivered.
  - **Missed runs are evaluated every minute from cached verification results**, not
    from fresh listings; a job whose newest report is not verified yet keeps its last
    verified status until the debounced (30 s) verification runs. A job that has
    reported but never been verified answers `503 pending first verification`.

---

## 2026-12-13 — Images publish for linux/amd64 only; one workflow, matrix over both images

- **What.** `publish.yml` builds `agent` and `server` with a matrix (fail-fast, so a
  failure in one stops the other), tags both identically from the one `VERSION`, and
  smoke-tests each image (load, test, then push from cache) before it is pushed.
  Retention is a separate workflow, run after each successful publish and weekly, with a
  matrix over both packages.
- **Why amd64 only.** The reference project is single-arch and arm64 packages for the
  agent toolbox (PGDG, MariaDB client) and the server's native wheels are unverified
  here. Adding `linux/arm64` needs a prototype build and a QEMU or native runner, and
  the smoke test would then run on one arch only. Revisit when someone needs arm64.
- **Retention caveat.** `GITHUB_TOKEN` can delete versions only if the repo has Admin
  access to each package (set in the package settings after the first push). Untagged
  versions are never deleted because tagged manifests may reference them.
- **Dependabot.** Docker updates watch `/docker` only; pip updates are grouped
  (minor/patch), majors arrive as their own PRs.

## 2026-12-13 — Server has local logins in v1 (reverses forward-auth-only)

- **What.** Maintainer decision, reversing design decision 6's proposed default: the
  server has local username/password accounts in v1 with a hardened first-run setup
  (design §6.1). Decision 11 changes with it: an admin creates a job and mints its
  report token in the UI (or `backup-ledger-server token new --job <job>`); the token
  is shown once and only its SHA-256 is stored, in the database. `server.yml` `jobs:`
  entries are optional overrides; a leftover `token_sha256` is a config error that
  says how to mint a token instead.
- **Why.** Once jobs, tokens and users are managed in the UI, the UI needs its own
  access control. "Put it behind forward-auth or keep it on the LAN" made every
  operator's proxy config the security boundary, and a LAN is not a boundary.
- **Rejected:** forward-auth only (above); trusting a proxy-supplied user header
  (spoofable whenever the proxy is bypassed); a setup page that makes the first visitor
  admin (race), replaced by a 256-bit one-time token in `/data/setup-token`, never
  logged; passwords in env (`BL_ADMIN_PASSWORD`), refused in favour of
  `BL_ADMIN_PASSWORD_FILE`; `zxcvbn` (a large dependency for marginal gain over length +
  a common-password list).
- **Choices inside the design:**
  - **Argon2id t=3, m=64 MiB, p=4** (RFC 9106's second recommended set), rehashed on
    login when the parameters change.
  - **Common-password list:** SecLists `10k-most-common.txt` (MIT), shipped as
    package data with attribution; also checked with trailing digits/symbols stripped,
    so `password1234` is refused.
  - **Lockout ladder** 15 min, doubling to 24 h, per username and per client IP; it
    resets after a day with no failures (measured from the end of the last lock, so the
    ladder doesn't reset while a 24 h lock runs out). Accepted: a known username can be
    kept locked; `user reset-password` clears it.
  - **Login CSRF:** before login there's no session, so the login and setup forms use a
    double-submit cookie (`__Host-bl_csrf`); after login a per-session token. Plus an
    `Origin`/`Referer` check against `BL_BASE_URL` (or the request host when unset);
    a POST with neither header is refused.
  - **`BL_INSECURE_COOKIES`** drops `Secure`, which browsers require for the `__Host-`
    prefix, so the dev cookie is named `bl_session`.
  - **New users must change the initial password** an admin set for them.
  - **Report tokens** are `blr_` + 43 URL-safe characters (256 bits); the prefix makes
    them easy to spot in leaked text. `token new` on a job with an active token needs
    `--rotate`, so a typo doesn't silently break a running agent.
  - **`serve` uses waitress, single process.** S3's verification queue is in-process and
    SQLite has one writer; gunicorn's worker model would need cross-process
    coordination for no gain at this size. Waitress is pure Python and needs no fork
    tuning.
  - **Server dependencies are an optional extra** (`backup-ledger[server]`: Flask,
    SQLAlchemy, Alembic, argon2-cffi, waitress). The agent image installs the plain
    wheel and stays free of the web stack; the server image installs `[server]`. CI's
    Lint/Test/Config jobs install `.[dev,server]`.
  - **Migration check** = `db upgrade` on an empty SQLite plus `db check`, which runs
    Alembic's `compare_metadata` against the models (the `alembic check` equivalent
    without an `alembic.ini`). The first migration was autogenerated and reviewed.
  - **Reports accept unknown fields** and `overlaps` as either the agent's count or a
    list of tick times (forward compatibility, §3).
  - **A report for a disabled job is still accepted** (stored, `2xx`): the agent's
    outbox would otherwise retry it for 7 days. Disabled only affects status and alerts.

## 2026-12-13 — 0.1 integration: wiring and what the end-to-end test found

- **Prototype checks are pending flags, not gates** (maintainer decision). Supersedes the
  gates in "Build 0.1 in parallel with the prototype checks" below: an unverified item
  stays marked *unverified* and nothing is blocked on it. Design §10 and `CLAUDE.md`
  say so. Rejected: keeping gates before the first real upload, since the operator, not
  the build, decides when to trust a deployment.
- **`keycheck`** (design §4.11). With each tier's own write key it makes four read-type
  calls (`ListObjectsV2`, `GetObject`, `HeadObject`, `HeadBucket`) and expects `403` for
  each. A success is a warning; a `404` on the nonexistent key is a warning too (a
  write-only key should be refused before the store looks); anything else (network,
  `NoSuchBucket`, bad credentials) is "could not verify", also a warning, so no warnings
  always means "all denied". Exit `3` on warnings. `serve` runs it in a background thread
  at startup and only logs. Output from real deployments is accepted evidence for check
  #1. Not a substitute for the provider-side key restriction.
- **`dir` marker commit point.** `new_since_last` used to write its marker during
  `collect`, so a failed upload lost files for good. Now `collect` returns the new marker
  in `CollectResult.pending` and the optional `SourcePrimitive.commit(config, result,
  ctx)` hook writes it; `run_once` calls it only after `uploaded` or `unchanged`. The
  marker also moved out of `staging/`, which each run deletes, into
  `<state_dir>/source-state/` (`SourceContext.state_dir`); the old location would have
  been wiped on every run. Rejected: a pending file next to the marker (two files to
  keep consistent).
- **First `new_since_last` run ships only the newest file.** With no marker there is no
  way to know which older files were already shipped by other means, and shipping a whole
  export folder on day one would be a surprise upload. Later runs ship every file newer
  than the marker.
- **A local bundle is kept on a failed upload even with `keep: 0`** (at least one is
  kept). The bundle is the only copy of that run's data until the next successful run,
  and the operator may want to push it by hand.
- **PID 1 reaping without a `SIGCHLD` handler.** A handler would race `subprocess`, which
  needs to `wait` on its own children. While idle, `serve` peeks at waitable children
  (`waitid` with `WNOWAIT`) and reaps a PID only after it was a zombie on two passes in
  a row, so only reparented orphans are collected. Rejected: `tini` (design §4.2.3: no
  wrapper, because the agent must be the process that marks itself non-dumpable), and
  `subprocess_reaper` style global `waitpid(-1)`.
- **`overlaps` is sent as a count.** `run_once` takes the number of consecutive skipped
  ticks and the report carries that integer; the design's list of tick times stays in
  the scheduler's local state. The server schema accepts either. Rejected: threading a
  list through `run_once`, which has no use for it.
- **`next_run_at` in a report is the next cron tick without jitter**; the scheduler's own
  state (and `/status`) holds the jittered time. The server adds the jitter to its grace
  (§6.4), so the two agree.
- **`BL_STATE_DIR`** (default `/state`) is the one state-directory variable for `run
  --once` and `serve`. `healthcheck` takes its port from `health.port`, else
  `HEALTH_PORT`, else 8080.
- **`pg_dump --restrict-key`.** Found by the end-to-end test: since 17.6 / 16.10 / 15.14
  a plain dump starts with a random `\restrict <token>` line (and ends with the matching
  `\unrestrict`), so two dumps of an idle database differ and skip-unchanged never
  skips (prototype check #11, answered). The agent passes a fixed
  `--restrict-key=backupledger` when `pg_dump --help` lists the option. The key guards
  `psql` against meta-commands smuggled into an untrusted dump; the dump here is the
  operator's own, age-encrypted and checked against the manifest, so a fixed key costs
  nothing. Rejected: stripping the lines after the fact (changes the file's bytes behind
  `pg_dump`'s back). Open: `format: custom` archives embed their creation time and so
  never hash the same; use `plain` (the default) where skip-unchanged matters.
- **End-to-end image: MinIO.** Docker Hub's `minio/minio` is gone, so the e2e test uses
  `bitnamilegacy/minio` (it bundles `mc`, needed for a put-only policy); override with
  `BL_E2E_MINIO_IMAGE`.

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
