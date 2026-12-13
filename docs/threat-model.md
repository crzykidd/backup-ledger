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
| **Server database** | Run history, job config, encrypted list keys, password hashes |

## Trust boundaries

```mermaid
flowchart LR
  subgraph H["Backed-up host"]
    A[agent]
  end
  subgraph P["Storage provider"]
    B[(locked buckets)]
  end
  subgraph S["Server host"]
    V[server]
  end
  subgraph O["Operator (offline)"]
    K[age identity<br/>admin key<br/>restore key]
  end
  A -- "1: write-only key, ciphertext" --> B
  A -- "2: report token, claims" --> V
  V -- "3: list-only key" --> B
  K -. "4: setup + restore, rare" .-> B
```

1. Host → provider: the agent can add ciphertext, nothing else (B2 also: hide by name).
2. Host → server: the agent can make claims about its own job, nothing else.
3. Server → provider: the server can list, nothing else.
4. Operator → provider: full power, used rarely and from a trusted machine.

## Attacker positions

| # | Attacker has | Can | Can't | Detection / mitigation |
|---|---|---|---|---|
| 1 | **Compromised backed-up host** (root; agent config, env, write keys, report token, app data) | Read the **current** app data (it's on the host anyway). Stop backups. Upload garbage or a poisoned bundle into its own job prefix. Send false reports for its own job. On B2: **hide** its own job's files by name (unverified for the S3 path — prototype). Fill storage (cost). | Read or decrypt **past** backups (no read key, no identity). Delete or overwrite locked versions. Shorten retention (no `writeFileRetentions`). Touch other jobs' prefixes (prefix-restricted keys). Change lifecycle or lock. | Server listing doesn't match the report → not verified. Missed run alert. Hide/delete markers → tamper alert. Size anomaly. Pre-compromise versions stay restorable for the lock period. Garbage flood in the governance-locked run bucket can be cleaned with the break-glass `bypassGovernance` key. Provider-side spending caps limit cost. |
| 2 | **Compromised server** (DB, list keys, token hashes, server secret) | See object names, sizes and times. Show a false-green dashboard and health. Suppress alerts. Read redacted log tails. Read the hashed passwords. | Read, decrypt, delete or modify backups. Impersonate agents to the provider. Recover report tokens from hashes. | Health endpoints are only as honest as the server: keep a second, independent check (e.g. the agent's own `/healthz` in the same monitor, and an occasional manual listing). Restore tests don't depend on the server. Rebuild from scratch: the server holds no data needed for restore. |
| 3 | **Stolen report token** | Write false reports for that one job (fake success, fake failure, noise). | Affect other jobs. Make a fake success verified — the listing must agree. Touch storage. | Unverified successes alert. Rotate the token in the UI. |
| 4 | **Stolen list key** | Enumerate that bucket's object names, sizes and times (job names, backup cadence, sizes). | Read contents, delete, write. | Object keys carry only job name, tier, time and a hash prefix. Rotate the key. |
| 5 | **Compromised provider account** (console login or admin key) | Delete buckets that hold no locked objects; delete governance-locked objects (with `bypassGovernance`); change lifecycle and defaults for *future* uploads; read ciphertext; close the account. | Delete **compliance**-locked versions before their retention ends (as documented by B2 and AWS; a provider-side or legal action is out of scope). Decrypt anything. | Account 2FA, admin key kept offline, no admin key on any lab host. Weekly/long tiers in compliance mode survive this attacker for their lock period. A second provider (or a NAS copy, decision 4) covers provider loss. |
| 6 | **Lost `age` identity** | — (this is an availability failure, not an attacker) | Nobody can restore. | Encrypt to **two recipients**: a primary identity and a sealed break-glass identity stored separately (e.g. printed, in a safe). Test-decrypt with each during restore tests. |
| 7 | **Stolen `age` identity** | Decrypt any bundle they can obtain. | Obtain bundles without a read key or provider access. | Keep it offline; if stolen, generate a new identity, switch recipients, and treat existing backups as exposed to anyone who also gets read access to the bucket. |
| 8 | **Network attacker** between agent/server/provider | Delay or drop traffic. | Read or alter data (TLS everywhere; ciphertext anyway). | Missed-run alert. |

## Residual risks (accepted, documented)

- **Poisoned backups.** A compromised host can upload valid-looking but malicious or
  empty bundles from the moment of compromise. Only versions from **before** the
  compromise are trustworthy; restore picks by date. Weekly/long tiers give a long
  enough window to find a clean point.
- **Live-copy consistency.** `files` sources read live data without quiescing the app; a
  torn file is possible. Databases use their own consistent dump paths.
- **Hide by name (B2).** A write-only key can hide its own job's files. Locked versions
  remain and can be restored by version; the server alerts on new hide markers.
  (Behaviour via the S3 API is a prototype check.)
- **Cost flooding.** Garbage uploads count against storage until their lock ends.
  Mitigated by provider caps and size-anomaly alerts, not prevented.
- **Metadata exposure.** Anyone with a list key or the server DB learns job names,
  cadence and sizes.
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
| Admin key (bucket setup, key creation) | Created when needed, deleted after; or kept offline | On any lab host |
| Restore (read) key | Minted short-lived for each restore / restore test | Stored in agent config |
| `bypassGovernance` break-glass key | Offline; minted only to clean up a flood | On any lab host |
| Agent write keys, report tokens | Env of the agent only (stack secrets) | In git |
| Server list keys, `BL_SECRET_KEY` | Server env / volume | In git |

### Break-glass

1. Host compromised: revoke that job's write keys and report token; leave the buckets
   alone (locked versions are your evidence and your restore points); restore from the
   newest version **older than** the compromise onto a clean host; mint new keys.
2. Server compromised: rebuild the server; rotate list keys and every report token;
   backups are unaffected.
3. Provider account compromised: recover the account, rotate all keys, check lock and
   lifecycle settings; compliance-locked versions should still be there.
4. Identity lost: restore with the break-glass identity, then re-key (new recipients
   going forward).
