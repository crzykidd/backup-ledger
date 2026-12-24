# backup-ledger — provider recipes

**Status:** planning. Each recipe sets up what the [design](design.md) needs:

- a bucket per tier with **object lock** and a **default retention**,
- **lifecycle rules** that prune after the lock,
- a **write-only** key per job and per tier the job uses (agent),
- a **list-only** key per bucket (server),
- a **read** key for restores, minted when needed.

Every recipe is followed by its caveats. Claims checked against provider docs on
2026-12-13 are stated plainly; anything else is marked **Unverified** and belongs in the
prototype checks ([design §10](design.md#10-roadmap-and-prototype-checks)).

## Summary

| Provider | Write-only key | Default lock | Lock scope | Prefix-scoped keys | Status |
|---|---|---|---|---|---|
| **Backblaze B2** | Yes (`writeFiles` only) — but it can also **hide** files by name | Yes, governance or compliance, 1–3000 days | Per bucket | Yes | **Reference** — prototype pending |
| **AWS S3** | Yes (IAM `s3:PutObject` only) | Yes, governance or compliance | Per bucket | Yes (IAM resource ARN with prefix) | Recipe only, untested |
| **Cloudflare R2** | **No** — narrowest object token reads, writes and lists | Yes, "bucket locks" | **Per prefix** rules | Per bucket only | Weaker; see caveats |
| **MinIO** (self-hosted) | Yes (policy with `s3:PutObject` only) | Yes (needs versioning) | Per bucket | Yes | Recipe only, untested; project status caveat |

---

## Backblaze B2 (reference)

### 1. Buckets

Create one **private** bucket per tier (names are global; pick your own). `daily` and
`weekly` are required; create `frequent` only if some job runs more often than daily,
and `long` only for long-horizon data ([design §4.6](design.md#46-tiers-the-ladder)):

| Bucket | Object Lock | Default retention |
|---|---|---|
| `backups-<you>-frequent` (optional, sub-daily jobs) | enabled | e.g. 3 days, **governance** |
| `backups-<you>-daily` | enabled | 30 days, **governance** |
| `backups-<you>-weekly` | enabled | 180 days, **compliance** |
| `backups-<you>-long` (optional) | enabled | e.g. 2557 days (7 y), **compliance** |

Web console: *Buckets → Create a Bucket* → Private → *Object Lock: Enable* → then the
bucket's *Object Lock* setting → *Default retention policy* (mode + days). Or with the
`b2` CLI / `b2_create_bucket` (`fileLockEnabled`, `defaultRetention`).

Facts (B2 Object Lock docs): Object Lock can be enabled on an existing bucket but never
disabled; default retention is set **per bucket** and applied automatically to uploads;
compliance retention can be extended but never shortened or removed; retention is 1–3000
days; changing the default doesn't change existing files.

### 2. Lifecycle rules

On each bucket, one rule with prefix `""` (or one per job prefix, `forgejo/`, …):

| Bucket | `daysFromUploadingToHiding` | `daysFromHidingToDeleting` | `daysFromStartingToCancelingUnfinishedLargeFiles` |
|---|---|---|---|
| frequent | 3 | 1 | 1 |
| daily | 30 | 1 | 1 |
| weekly | 180 | 1 | 1 |
| long | 2557 | 1 | 1 |

Facts (B2 lifecycle docs): up to 100 rules per bucket; rules can target different
prefixes; overlapping prefixes are allowed and the **smallest** non-null value per field
wins; rules run daily; day values ≥ 1; lifecycle rules don't delete a locked version.
**Unverified:** whether a still-locked file is hidden on schedule (and deleted later) or
left alone until the lock ends — prototype check 2.

**Tell the server the hide age.** In `server.yml`, set `lifecycle_hide_after` on each
bucket to its `daysFromUploadingToHiding` (`3d`, `30d`, `180d`, `2557d` above); for a
per-job prefix rule, set it under `jobs.<job>.lifecycle_hide_after.<tier>`. Hide markers
the rule then creates on schedule (within 2 days after the hide age, `lifecycle_slack`)
are counted as expected **lifecycle hides**, not `tamper: hide marker` (design §6.3).
Leave it unset and every lifecycle hide is a tamper finding, which turns each job red
once its finest tier reaches the hide age. Change it together with the rule.

Keep the finest tier's lifecycle age (3 days for `frequent`, 30 for `daily`) well above
the jobs' `max_upload_age` (default 24 h): an `unchanged` run points at the last
upload in that tier, and the server checks the object is still current (design §6.3).

### 3. Keys

Use *Application Keys → Add a New Application Key* (or `b2 key create`). The master key
can't be used with the S3 API anyway.

| Key | Bucket | Name prefix | Capabilities | Holder |
|---|---|---|---|---|
| `<job>-frequent-write` (only if the job uses `frequent`) | frequent | `<job>/` | `writeFiles` | agent |
| `<job>-daily-write` | daily | `<job>/` | `writeFiles` | agent |
| `<job>-weekly-write` | weekly | `<job>/` | `writeFiles` | agent |
| `<job>-long-write` (only if the job uses `long`) | long | `<job>/` | `writeFiles` | agent |
| `frequent-list`, `daily-list`, `weekly-list`, `long-list` (one per bucket you created) | each bucket | none | `listFiles` | server |
| restore | the bucket | optional `<job>/` | `listFiles`, `readFiles` | operator, short validity |
| break-glass | frequent or daily (the governance buckets) | none | `listFiles`, `deleteFiles`, `bypassGovernance` | operator, offline, mint only when needed |

One write key per job per tier it uses: a nightly job gets two (`daily`, `weekly`), an
hourly database job with `frequent` gets three. The key helper
(`backup-ledger keys create --job <job> --tiers …`, design §7.4) creates exactly these.

Facts (B2 capability docs): `writeFiles` allows upload, the large-file (multipart) calls
and **`b2_hide_file`**; on the S3 API `PutObject` and the multipart calls need
`writeFiles`, `DeleteObject` by name needs `writeFiles` and by version id needs
`deleteFiles`; list calls need `listFiles`; `GetObject`/`HeadObject` need `readFiles`;
`HeadBucket` needs `listBuckets` (plus `listAllBucketNames` for a bucket-restricted key);
setting retention needs `writeFileRetentions`, shortening governance needs
`bypassGovernance`. For a prefix-restricted key, `readFiles`/`writeFiles`/`deleteFiles`
apply only to names under the prefix, and list requests must use that prefix.

### Caveats

- **The write-only key can hide its own files.** Deleting by name over S3 (and
  `b2_hide_file`) only needs `writeFiles`. A hide doesn't remove the locked version;
  restore by version still works, and the server alerts on hide markers, except a hide
  that lands when the bucket's lifecycle rule would hide that object anyway
  (`lifecycle_hide_after`, §2). Exactly what
  an S3 `DeleteObject` without a version id does with this key is prototype check 1.
- **Don't grant `writeFileRetentions`** to agents: it would let a compromised host
  extend locks on existing files (an irreversible cost attack in compliance mode).
- **SDK compatibility (Unverified):** whether a current boto3 client works with a
  `writeFiles`-only key without extra capabilities (e.g. `listAllBucketNames`), and with
  the SDK's default upload checksums.
- Keys can also be restricted to several buckets (`bucketIds` in `b2_create_key`); the
  design doesn't rely on it — one key per bucket keeps prefixes simple.

---

## AWS S3

### Buckets

Create one bucket per tier with **Object Lock enabled at creation** (this enables
versioning). Set a default retention: `frequent` (if used) 3 days governance, `daily`
30 days governance, `weekly` 180 days compliance.
Block all public access.

### Lifecycle

Per bucket: *Expiration* of current versions after N days (creates a delete marker),
*NoncurrentVersionExpiration* 1 day, *Expired object delete markers* removal, and
*AbortIncompleteMultipartUpload* 1 day. Locked versions can't be removed before their
retention ends. Set the bucket's `lifecycle_hide_after` in `server.yml` to N days so
those delete markers count as expected lifecycle hides (as for B2, §2).

### IAM policies

Agent (per job, per tier bucket):

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": ["s3:PutObject"],
    "Resource": "arn:aws:s3:::backups-example-daily/forgejo/*"
  }]
}
```

Multipart uploads are covered by `s3:PutObject`; add `s3:AbortMultipartUpload` only if
you want the agent to abort its own failed uploads (the lifecycle rule handles it
otherwise). No `s3:PutObjectRetention`, no `s3:DeleteObject`, no `s3:GetObject`,
no `s3:ListBucket`.

Server: `s3:ListBucketVersions` (and `s3:ListBucket`) on the bucket ARN.
Restore: `s3:GetObject`, `s3:GetObjectVersion`, `s3:ListBucket`, via a role or a
short-lived session.

### Caveats

- AWS requires `Content-MD5` or an `x-amz-checksum-*` header on uploads into
  object-locked buckets; the agent always sends one.
- Unlike B2, a `PutObject`-only key can't create delete markers (that needs
  `s3:DeleteObject`).
- Costs (requests, egress on restore) are higher than B2; fine for small state.

---

## Cloudflare R2

### Buckets and locks

R2 "bucket locks" are **prefix-based rules** (up to 1,000 per bucket; longest retention
wins on overlap), by age, by date, or indefinite. A lock blocks overwrite, delete and
lifecycle removal. So one bucket can hold every tier: lock rule `*/daily/` 30 days, lock
rule `*/weekly/` 180 days (and `*/frequent/` 3 days if used) — **Unverified** whether
rule prefixes can match a middle path segment; if not, use a `daily/<job>/…` key layout
or one bucket per tier. Add object lifecycle rules
per prefix to delete after the lock.

### Tokens — the weak point

R2's narrowest token, **Object Read & Write** (optionally limited to specific buckets),
can **read, write and list** objects. There is no write-only or put-only token, and no
prefix scoping. Delete is presumably included in "write" — **Unverified**.

What that means here:

- A compromised host can **list and download** the ciphertext of every job in that
  bucket. Confidentiality still holds (it can't decrypt without the `age` identity), but
  "can't read past backups" weakens to "can't decrypt past backups".
- Deletes and overwrites of locked objects are refused by the bucket lock, so
  availability holds for the lock period. Removing lock rules needs a token that can edit
  bucket configuration (admin) — **Unverified** that an object token can't.
- Use **one bucket per job** on R2 so a host can't even list other jobs.
- Server and agent tokens are then the same kind; the server's "list-only" property is
  lost too.

---

## MinIO (self-hosted)

Recipe shape (**untested**):

- `mc mb --with-lock local/backups-daily` (object lock requires versioning, which this
  enables), `mc retention set --default GOVERNANCE 30d local/backups-daily`; weekly
  bucket with `COMPLIANCE 180d`; a `frequent` bucket with `GOVERNANCE 3d` if used.
- ILM: `mc ilm rule add --expire-days 30 --noncurrent-expire-days 1 local/backups-daily`.
- Agent policy: `s3:PutObject` on `arn:aws:s3:::backups-daily/<job>/*` (one per tier), attached to a
  per-job user or service account. Server policy: `s3:ListBucket`,
  `s3:ListBucketVersions`.

### Caveats

- A MinIO in the same lab is **not off-site** and shares failure domains with the hosts it
  protects; it's useful as a second destination or for testing.
- Project status: the MinIO community edition announced in 2025 that it is in maintenance
  mode and distributed as source only (no official images or binaries). Check the current
  state before choosing it; S3-compatible alternatives may suit better.
- Whether a `PutObject`-only policy works for multipart uploads on MinIO is
  **Unverified**.
