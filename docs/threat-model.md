# backup-ledger — threat model

**Status:** planning, under review. Pairs with [design](design.md) and
[providers](providers.md). Provider behaviour marked **Unverified** is listed as a
prototype check in the design.

## Assets

| Asset | Why it matters |
|---|---|
| **Backup contents** (plaintext app data, DB dumps) | Confidentiality: often contains credentials, personal data, documents |
| **Backup availability** (the stored ciphertext) | The whole point: must survive host compromise, ransomware, operator mistakes |
| **`age` identity** (private key) | Decrypts every backup. Loss = no restore; theft = all backups readable (if the attacker can also read the bucket) |
| **Admin storage key / provider account** | Can change buckets, lock defaults, lifecycle, keys |
| **Restore (read) key** | Can download ciphertext |
| **Agent write keys** | Can add objects (and, on B2, hide by name) in one job's prefix |
| **Server list keys** | Can see object names, sizes, times |
| **Report tokens** | Can write run reports for one job |
| **Server config and env** | List-only keys (env), report-token hashes, alert secrets |
| **Server database** | Run history (including each run's `content_hash`, so *when* data changed) and derived job state only; no secrets, no user accounts in v1 |
| **`command` scripts** | Operator-written code that runs inside the agent container on every backup |

## Trust boundaries

```mermaid
flowchart LR
  subgraph H["Backed-up host"]
    A[agent]
    C["command script<br/>(scrubbed env)"]
    C --> A
  end
  subgraph P["Storage provider"]
    B[(locked buckets)]
  end
  subgraph S["Server host"]
    V[server]
  end
  subgraph O["Operator (offline)"]
    K[age identity<br/>admin key + key helper<br/>restore key]
  end
  A -- "1: write-only key, ciphertext" --> B
  A -- "2: report token, claims" --> V
  V -- "3: list-only key" --> B
  K -. "4: setup + restore, rare" .-> B
```

1. Host → provider: the agent can add ciphertext, nothing else (B2 also: hide by name).
2. Host → server: the agent can make claims about its own job, nothing else.
3. Server → provider: the server can list, nothing else.
4. Operator → provider: full power, used rarely and from a trusted machine (bucket
   setup, the key helper minting per-job write keys, restores).

Inside the host, a `command` script runs in the agent container with the agent's mounts
and network but **without** its storage keys or report token (scrubbed environment;
design §4.2.3). Browsers reach the server's read-only UI only through the reverse
proxy's forward-auth, or from the LAN; agents and monitors use their own tokens.

## Attacker positions

| # | Attacker has | Can | Can't | Detection / mitigation |
|---|---|---|---|---|
| 1 | **Compromised backed-up host** (root; agent config, env, write keys, report token, app data) | Read the **current** app data (it's on the host anyway). Stop backups. Upload garbage or a poisoned bundle into its own job prefix. Send false reports for its own job. On B2: **hide** its own job's files by name (unverified for the S3 path — prototype). Fill storage (cost). | Read or decrypt **past** backups (no read key, no identity). Delete or overwrite locked versions. Shorten retention (no `writeFileRetentions`). Touch other jobs' prefixes (prefix-restricted keys). Change lifecycle or lock. | Server listing doesn't match the report → not verified. Missed run alert. Hide/delete markers → tamper alert. Size anomaly. False `unchanged` claims are bounded (position 11). Pre-compromise versions stay restorable for the lock period. Garbage flood in the governance-locked `frequent`/`daily` buckets can be cleaned with the break-glass `bypassGovernance` key. Provider-side spending caps limit cost. |
| 2 | **Compromised server** (DB, `server.yml`, list keys, token hashes) | See object names, sizes and times. Show a false-green dashboard and health. Suppress alerts. Read the short redacted error strings. | Read, decrypt, delete or modify backups. Impersonate agents to the provider. Recover report tokens from hashes. | Health endpoints are only as honest as the server: keep a second, independent check (e.g. the agent's own `/healthz` in the same monitor, and an occasional manual listing). Restore tests don't depend on the server. Rebuild from scratch: the server holds no data needed for restore. |
| 3 | **Stolen report token** | Write false reports for that one job (fake success, fake `unchanged`, fake failure, noise). | Affect other jobs. Make a fake success verified — the listing must agree. Keep a fake `unchanged` green past `max_upload_age` (position 11). Touch storage. | Unverified successes alert; `unchanged` pointing at a missing object is an inconsistency alert; no new object → `stale`. Rotate the token: mint a new one on the workstation, replace its hash in `server.yml`, reload. |
| 4 | **Stolen list key** | Enumerate that bucket's object names, sizes and times (job names, backup cadence, sizes). With skip-unchanged on, the timing of objects in the finest tier also shows roughly *when* a job's data changed. | Read contents, delete, write. Learn the content hash or whether two objects hold the same data. | Object keys carry only job name, tier, time and a short run-id prefix; the content hash stays out of keys. Set `skip_unchanged: false` for a job whose change pattern is itself sensitive. Rotate the key. |
| 5 | **Compromised provider account** (console login or admin key) | Delete buckets that hold no locked objects; delete governance-locked objects (with `bypassGovernance`); change lifecycle and defaults for *future* uploads; read ciphertext; close the account. | Delete **compliance**-locked versions before their retention ends (as documented by B2 and AWS; a provider-side or legal action is out of scope). Decrypt anything. | Account 2FA, admin key kept offline, no admin key on any lab host. Weekly/long tiers in compliance mode survive this attacker for their lock period. A second provider (or a NAS copy, decision 4) covers provider loss. |
| 6 | **Lost `age` identity** | — (this is an availability failure, not an attacker) | Nobody can restore. | Encrypt to **two recipients**: a primary identity and a sealed break-glass identity stored separately (e.g. printed, in a safe). Test-decrypt with each during restore tests. |
| 7 | **Stolen `age` identity** | Decrypt any bundle they can obtain. | Obtain bundles without a read key or provider access. | Keep it offline; if stolen, generate a new identity, switch recipients, and treat existing backups as exposed to anyone who also gets read access to the bucket. |
| 8 | **Network attacker** between agent/server/provider | Delay or drop traffic. | Read or alter data (TLS everywhere; ciphertext anyway). | Missed-run alert. |
| 9 | **Malicious or buggy `command` script** (a compromised script, or one fed hostile data by the app it calls) | Run as the agent's non-root user inside the agent container, with the agent's mounts and network. Read whatever those mounts expose (the app data, which is on the host anyway). Produce bad, empty or malicious backup content for its own source. | See the storage keys, report token or other sources' secrets: the environment is scrubbed and the agent is non-dumpable, so `/proc/<agent>/environ` and memory are unreadable (**Unverified** — design prototype check 9). Even if that failed, it would hold only the agent's own write-only rights (position 1): never read, list or delete past backups. | Scripts mounted `:ro`, kept in git and reviewed; the agent warns if a script is writable. Timeout + process-group kill. Empty output fails the run. Restore tests catch content that doesn't restore. |
| 10 | **Unauthorised viewer of the server UI** (forward-auth misconfigured or bypassed, or anyone on the LAN when the UI is LAN-only) | Read job names, schedules, status, object keys, sizes and redacted error strings. | Change anything: the v1 UI is read-only, has no accounts and no admin actions over HTTP (those are `server.yml` + CLI). Touch storage or reports (report and health paths need their own tokens). | Put the UI behind forward-auth or keep it on the LAN, and check that the bypass covers only `/api/v1/*`, `/health*` and `/healthz`. Set `BL_HEALTH_TOKEN` if health endpoints are reachable beyond the LAN. |
| 11 | **Agent that claims "unchanged" forever** (compromised host, stolen token, or a buggy hash / corrupted state file) | Report `unchanged` on every run instead of uploading, so the dashboard shows activity while no new data is shipped. | Make an `unchanged` run verified unless the object it points to is still current, the same size and recorded with the same `content_hash`. Stay green longer than `max_upload_age`: the server caps it (`max_upload_age_limit`) and expects a new object in the finest tier within it. Hide the referenced object without an alert. | The report is a claim: each `unchanged` is checked against an existing object (§6.3); missing or hidden → inconsistency alert. The forced upload plus the `stale` state bound how long a false "unchanged" can hold (default 24 h, server cap 48 h). The bucket-only age check per tier catches the same gap without trusting any report. A compromised host can still upload stale or garbage content (position 1, poisoned backups); this position is only about the claim. |

## Residual risks (accepted, documented)

- **Poisoned backups.** A compromised host can upload valid-looking but malicious or
  empty bundles from the moment of compromise. Only versions from **before** the
  compromise are trustworthy; restore picks by date. Weekly/long tiers give a long
  enough window to find a clean point.
- **`command` script output.** A malicious or buggy script can produce bad backup content.
  That's the same footing as a compromised app: the agent ships what it's given, and
  only a restore test shows whether it restores. Scripts are operator code and are
  reviewed like it.
- **Third-party source primitives.** A primitive added through the entry-point group runs
  inside the agent process with the agent's full environment (unlike `command`). Install
  only packages you'd trust with the agent's write keys and report token.
- **Server access control is external.** v1 has no accounts; forward-auth or the LAN
  boundary is the UI's only access control. The smaller surface (no passwords, sessions
  or admin actions over HTTP) is the trade-off, and a viewer can only read metadata.
- **Live-copy consistency.** `files` sources read live data without quiescing the app; a
  torn file is possible. Databases use their own consistent dump paths.
- **Hide by name (B2).** A write-only key can hide its own job's files. Locked versions
  remain and can be restored by version; the server alerts on new hide markers.
  (Behaviour via the S3 API is a prototype check.)
- **Cost flooding.** Garbage uploads count against storage until their lock ends.
  Mitigated by provider caps and size-anomaly alerts, not prevented.
- **Metadata exposure.** Anyone with a list key or the server DB learns job names,
  cadence and sizes. With skip-unchanged on, list-key holders can also infer roughly
  when a job's data changes (objects appear in the finest tier only on change, a forced
  upload or a due tier), and the server learns it precisely from `content_hash` in
  reports. That's acceptable: the server is already trusted with run metadata, and the
  hash itself never appears in object keys. Turn skip-unchanged off for a job whose
  change pattern is sensitive.
- **"Unchanged" is a claim.** Between forced uploads, an `unchanged` run proves only that
  the earlier object is still there, not that the data really is unchanged. A broken
  hash or a lying agent can hold a stale backup for up to `max_upload_age` (server cap
  `max_upload_age_limit`); after that the job goes `stale`.
- **Server honesty.** A compromised server can show green. It can't destroy backups,
  and restore never needs it.
- **Compliance lock is irreversible.** A misconfigured long default (e.g. 3000 days on a
  big bucket) can't be undone; set defaults carefully and start with governance in tests.

## Operator responsibilities

| Thing | Where it lives | Never |
|---|---|---|
| `age` primary identity | Password manager (or a hardware-backed store) on a trusted workstation | On any backed-up host or the server |
| `age` break-glass identity | Offline (paper / encrypted USB in a safe) | Same place as the primary |
| Provider account login | Password manager + 2FA | Shared with any automation |
| Admin key (bucket setup, key creation) | Created when needed, deleted after; or kept offline. Used by the key helper (`backup-ledger keys create`) on the operator's workstation only | On any lab host, in the agent or server, or in the helper's output |
| Restore (read) key | Minted short-lived for each restore / restore test | Stored in agent config |
| `bypassGovernance` break-glass key | Offline; minted only to clean up a flood | On any lab host |
| Agent write keys, report tokens | Env of the agent only (stack secrets) | In git |
| Server list keys, alert secrets | Server env | In git |
| Report-token hashes, `server.yml` | Server config (in git is fine: hashes of 256-bit tokens) | Plaintext tokens in the server config |
| `command` scripts | In git, mounted `:ro` into the agent | Writable by the agent's user |

### Break-glass

1. Host compromised: revoke that job's write keys (`backup-ledger keys revoke`) and
   remove its token hash from `server.yml`; leave the buckets
   alone (locked versions are your evidence and your restore points); restore from the
   newest version **older than** the compromise onto a clean host; mint new keys.
2. Server compromised: rebuild the server; rotate list keys and every report token
   (re-mint on the workstation, new hashes in `server.yml`); backups are unaffected.
3. Provider account compromised: recover the account, rotate all keys, check lock and
   lifecycle settings; compliance-locked versions should still be there.
4. Identity lost: restore with the break-glass identity, then re-key (new recipients
   going forward).
