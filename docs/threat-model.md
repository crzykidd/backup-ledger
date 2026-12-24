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
| **Server config and env** | List-only keys (env), alert secrets, health token |
| **Server database** | Run history (including each run's `content_hash`, so *when* data changed), derived job state, user accounts (Argon2id password hashes), session-ID and report-token SHA-256s, audit log. No usable secret: nothing in it grants storage access, and hashes of 256-bit values can't be reversed |
| **Server admin account** | Can create jobs and mint, rotate or revoke report tokens, manage users and see status (position 15) |
| **First-run setup token** | Turns the first visitor into the admin while no user exists; lives only in `/data/setup-token` (mode 600) until setup |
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
design §4.2.3). Browsers reach the server's UI through the reverse proxy (TLS) and log
in with a local account (design §6.1); agents and monitors use their own tokens and no
session.

## Attacker positions

| # | Attacker has | Can | Can't | Detection / mitigation |
|---|---|---|---|---|
| 1 | **Compromised backed-up host** (root; agent config, env, write keys, report token, app data) | Read the **current** app data (it's on the host anyway). Stop backups. Upload garbage or a poisoned bundle into its own job prefix. Send false reports for its own job. On B2: **hide** its own job's files by name (unverified for the S3 path — prototype). Fill storage (cost). | Read or decrypt **past** backups (no read key, no identity). Delete or overwrite locked versions. Shorten retention (no `writeFileRetentions`). Touch other jobs' prefixes (prefix-restricted keys). Change lifecycle or lock. | Server listing doesn't match the report → not verified. Missed run alert. Hide/delete markers → tamper alert, unless the hide lands when the bucket's lifecycle rule would hide that object anyway (`lifecycle_hide_after`, design §6.3): hiding an object that old gains nothing, and an earlier hide still alerts. Size anomaly, as a **warning** (alerts at low priority, doesn't fail health; issue #15): a write-only key can't destroy older locked versions, so a garbage or poisoned object costs storage, not restorability, and the tamper signals above are unchanged. False `unchanged` claims are bounded (position 11). Pre-compromise versions stay restorable for the lock period. Garbage flood in the governance-locked `frequent`/`daily` buckets can be cleaned with the break-glass `bypassGovernance` key. Provider-side spending caps limit cost. |
| 2 | **Compromised server** (DB, `server.yml`, list keys, token and password hashes) | See object names, sizes and times. Show a false-green dashboard and health. Suppress alerts. Read the short redacted error strings. Mint report tokens (and see new ones as they're minted). Offline-guess user passwords from the Argon2id hashes. | Read, decrypt, delete or modify backups. Impersonate agents to the provider. Recover report tokens from hashes. | Health endpoints are only as honest as the server: keep a second, independent check (e.g. the agent's own `/healthz` in the same monitor, and an occasional manual listing). Restore tests don't depend on the server. Rebuild from scratch: the server holds no data needed for restore. |
| 3 | **Stolen report token** | Write false reports for that one job (fake success, fake `unchanged`, fake failure, noise). | Affect other jobs. Make a fake success verified — the listing must agree. Keep a fake `unchanged` green past `max_upload_age` (position 11). Touch storage. | Unverified successes alert; `unchanged` pointing at a missing object is an inconsistency alert; no new object → `stale`. Rotate the token (UI **Rotate token**, or `backup-ledger-server token new --job <job> --rotate`): the old one stops working at once. |
| 4 | **Stolen list key** | Enumerate that bucket's object names, sizes and times (job names, backup cadence, sizes). With skip-unchanged on, the timing of objects in the finest tier also shows roughly *when* a job's data changed. | Read contents, delete, write. Learn the content hash or whether two objects hold the same data. | Object keys carry only job name, tier, time and a short run-id prefix; the content hash stays out of keys. Set `skip_unchanged: false` for a job whose change pattern is itself sensitive. Rotate the key. |
| 5 | **Compromised provider account** (console login or admin key) | Delete buckets that hold no locked objects; delete governance-locked objects (with `bypassGovernance`); change lifecycle and defaults for *future* uploads; read ciphertext; close the account. | Delete **compliance**-locked versions before their retention ends (as documented by B2 and AWS; a provider-side or legal action is out of scope). Decrypt anything. | Account 2FA, admin key kept offline, no admin key on any lab host. Weekly/long tiers in compliance mode survive this attacker for their lock period. A second provider (or a NAS copy, decision 4) covers provider loss. |
| 6 | **Lost `age` identity** | — (this is an availability failure, not an attacker) | Nobody can restore. | Encrypt to **two recipients**: a primary identity and a sealed break-glass identity stored separately (e.g. printed, in a safe). Test-decrypt with each during restore tests. |
| 7 | **Stolen `age` identity** | Decrypt any bundle they can obtain. | Obtain bundles without a read key or provider access. | Keep it offline; if stolen, generate a new identity, switch recipients, and treat existing backups as exposed to anyone who also gets read access to the bucket. |
| 8 | **Network attacker** between agent/server/provider | Delay or drop traffic. | Read or alter data (TLS everywhere; ciphertext anyway). | Missed-run alert. |
| 9 | **Malicious or buggy `command` script** (a compromised script, or one fed hostile data by the app it calls) | Run as the agent's non-root user inside the agent container, with the agent's mounts and network. Read whatever those mounts expose (the app data, which is on the host anyway). Produce bad, empty or malicious backup content for its own source. | See the storage keys, report token or other sources' secrets: the environment is scrubbed and the agent is non-dumpable, so `/proc/<agent>/environ` and memory are unreadable (**Unverified** — design prototype check 9). Even if that failed, it would hold only the agent's own write-only rights (position 1): never read, list or delete past backups. | Scripts mounted `:ro`, kept in git and reviewed; the agent warns if a script is writable. Timeout + process-group kill. Empty output fails the run. Restore tests catch content that doesn't restore. |
| 10 | **Viewer account, or anyone holding a viewer's password** | Read job names, schedules, status, object keys, sizes and redacted error strings. | Change anything: viewers have no admin routes (`403`). Touch storage or reports (report and health paths need their own tokens). | Give people the `viewer` role unless they manage jobs. Admins can disable a user and revoke their sessions at once. Set `BL_HEALTH_TOKEN` if health endpoints are reachable beyond the LAN. |
| 11 | **Agent that claims "unchanged" forever** (compromised host, stolen token, or a buggy hash / corrupted state file) | Report `unchanged` on every run instead of uploading, so the dashboard shows activity while no new data is shipped. | Make an `unchanged` run verified unless the object it points to is still current, the same size and recorded with the same `content_hash`. Stay green longer than `max_upload_age`: the server caps it (`max_upload_age_limit`) and expects a new object in the finest tier within it. Hide the referenced object without an alert. | The report is a claim: each `unchanged` is checked against an existing object (§6.3); missing or hidden → inconsistency alert. The forced upload plus the `stale` state bound how long a false "unchanged" can hold (default 24 h, server cap 48 h). The bucket-only age check per tier catches the same gap without trusting any report. A compromised host can still upload stale or garbage content (position 1, poisoned backups); this position is only about the claim. |
| 12 | **Network attacker reaching the login page** (anyone who can reach the UI, LAN or internet) | Try passwords online; enumerate usernames by timing or error text; try login CSRF or clickjacking. | Guess quickly: 5 failures in 15 min lock the username **and** the client IP for 15 min, doubling per lockout up to 24 h. Learn which usernames exist: unknown users are verified against a dummy Argon2id hash and every failure says "invalid username or password". Spoof another IP via `X-Forwarded-For` unless the peer is in `BL_TRUSTED_PROXIES`. Frame the UI (`frame-ancestors 'none'`). Submit forms cross-site (CSRF token + `Origin` check + `SameSite=Strict`). Win with a common password (12+ characters, top-10k list refused). | Failures and lockouts are in the audit log. Accepted: an attacker who knows a username can keep it locked (up to 24 h per lockout); `backup-ledger-server user reset-password <name>` on the server host clears the lock, and a second admin account avoids being shut out. Keep the UI off the internet unless needed. |
| 13 | **First visitor during setup** (someone who reaches `/setup` before the operator) | See that the server isn't set up yet. | Become the admin: `/setup` needs the one-time 256-bit token from `/data/setup-token` (mode 600, readable only by the server's user and whoever can read the volume or run `docker exec`). The token is never logged. After setup `/setup` is `404` and the file is deleted. | Bootstrap with `BL_ADMIN_USER` + `BL_ADMIN_PASSWORD_FILE` to skip the window entirely. Setup is audited. |
| 14 | **Stolen session cookie** (malware in the browser, a shared machine) | Act as that user until the session ends. | Read the cookie from page script (`HttpOnly`, no inline script allowed by CSP), send it over plain HTTP (`Secure`, `__Host-` prefix), use it from another site (`SameSite=Strict`, CSRF token), keep it forever (idle 12 h, absolute 7 days), or recover it from the database (only its SHA-256 is stored). | Logout, a password change, a role change or disabling the user revokes the user's sessions; an admin can revoke them explicitly. |
| 15 | **Stolen admin account** | Everything a viewer can, plus: create, disable and delete jobs (deleting a job deletes its **server-side** history only); mint, rotate and revoke report tokens (which breaks reporting for that job until the agent gets the new token, and lets the attacker send false reports for any job, as position 3); manage users, including locking out other admins except the last one. | Read, download, decrypt, delete or hide backups (the server has no read, delete or write keys). See list keys, alert secrets or the health token (env only, never shown). See existing report tokens (only hashes are stored). Make a false report verified (the listing must agree, positions 3 and 11). | Every admin action is in the audit log with actor and IP. Missing reports after a rotation raise `missed` alerts. Recovery: `backup-ledger-server user reset-password` on the server host, then revoke sessions and rotate tokens. Use `viewer` accounts for day-to-day viewing. |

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
- **Server logins are password-only in v1.** Local accounts with Argon2id, rate
  limiting and strict sessions (design §6.1), but no second factor until TOTP lands
  (later: OIDC). A phished admin password gives position 15. An admin UI over HTTP is a
  larger surface than the earlier read-only, forward-auth design; the trade-off is that
  access control no longer depends on every operator's proxy being configured right.
- **Account lockout can be abused** to keep a known username locked (position 12).
- **Live-copy consistency.** `files` sources read live data without quiescing the app; a
  torn file is possible. Databases use their own consistent dump paths.
- **Hide by name (B2).** A write-only key can hide its own job's files. Locked versions
  remain and can be restored by version; the server alerts on new hide markers.
  (Behaviour via the S3 API is a prototype check.)
- **Lifecycle-hide exemption** (design §6.3, issue #14). With `lifecycle_hide_after` set,
  a marker that lands `[hide_after − 1 h, hide_after + slack]` after the hidden
  version's upload is expected pruning, not a finding. A compromised host can therefore
  hide one of its own objects without an alert, but only one that is already at the
  lifecycle age, which the provider is about to hide anyway; lock ≥ lifecycle age keeps
  that version restorable by version id either way, and the newest objects (the ones
  that matter for "is there a recent backup") are far younger, so hiding them still
  alerts, as does hiding the latest claim (`object hidden`) or an `unchanged` reference.
  The attacker gains at most hiding such an object an hour or so (the skew tolerance
  plus the provider's own lag) before the lifecycle run would. An
  operator who sets `lifecycle_hide_after` **shorter** than the real rule widens that
  to a real gap (hides of objects younger than the rule would ever hide go silent): keep
  it equal to the rule. Set too long, lifecycle hides just alert again (loud, safe). For
  a marker with no version of its key left, the upload time comes from the object name,
  which the agent writes; a host can only backdate names of objects it uploads itself,
  and hiding its own garbage gains nothing.
- **Cost flooding.** Garbage uploads count against storage until their lock ends.
  Mitigated by provider caps and size-anomaly warnings, not prevented.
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
| `server.yml` | Server config (in git is fine: env var names, URLs, overrides) | Secret values |
| Report-token hashes, user accounts | Server database (`/data`) | Plaintext tokens or passwords anywhere on the server |
| Server admin password | Password manager; at least two admin accounts | Shared between people |
| First-run setup token | `/data/setup-token` until setup, then deleted | In logs, chat or tickets |
| `command` scripts | In git, mounted `:ro` into the agent | Writable by the agent's user |

### Break-glass

1. Host compromised: revoke that job's write keys (`backup-ledger keys revoke`) and
   its report token (UI, or `backup-ledger-server token revoke --job <job>`); leave the buckets
   alone (locked versions are your evidence and your restore points); restore from the
   newest version **older than** the compromise onto a clean host; mint new keys.
2. Server compromised: rebuild the server from a fresh `/data` (or restore its
   database and then reset every password and revoke all sessions); rotate list keys,
   alert secrets and every report token (rotate in the UI or CLI, update each
   sidecar); backups are unaffected.
3. Provider account compromised: recover the account, rotate all keys, check lock and
   lifecycle settings; compliance-locked versions should still be there.
4. Identity lost: restore with the break-glass identity, then re-key (new recipients
   going forward).
5. Server admin account compromised: on the server host, `backup-ledger-server user
   reset-password <name>` for each admin, then disable unknown users, revoke sessions,
   review the audit log and rotate any report token minted or rotated since.
