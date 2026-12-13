# Decisions

Non-obvious decisions (approach changes, rejected alternatives, workarounds), newest at
top. One entry per decision. The why and what was rejected, not the diff.

---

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
