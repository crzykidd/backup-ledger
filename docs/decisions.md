# Decisions

Non-obvious decisions (approach changes, rejected alternatives, workarounds), newest at
top. One entry per decision. The why and what was rejected, not the diff.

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
