---
name: 2026-12-13-design-skip-unchanged-tier-ladder
status: completed        # pending | completed | failed
created: 2026-12-13
model: opus              # opus = research/planning, sonnet = coding
completed: 2026-12-13     # filled when the work is done
result: Skip-unchanged reinstated (content_hash, max_upload_age, local-state-only skip) with server verification of unchanged runs and a stale state; tier ladder frequent/daily/weekly/long (run renamed daily) with due tiers; interval-scaled jitter/grace, overlaps, hourly floor; one sidecar = one job = one schedule (confirmed); design, threat model, providers, decisions, README, CHANGELOG updated
---

# Task: Bring back skip-unchanged with server-side accounting, add a tier ladder for sub-daily schedules

The maintainer wants sub-daily backups (down to hourly) that only store data when it
has changed. The previous revision removed skip-unchanged (decision 10). Reverse that:
an agent that finds nothing changed uploads nothing and **reports** `unchanged`. The
central server is what turns "no new object" into a known, explained state instead of
a mystery. Looking at the bucket alone can't tell "nothing changed" from "the backup
didn't run". The server can, because it holds both the reports and the listing. Also
add a tier ladder so frequent schedules don't multiply locked storage. Docs-only
planning change. No code.

## Before you start

- Read `CLAUDE.md`, `standards.md`, and in full: `docs/design.md`,
  `docs/threat-model.md`, `docs/decisions.md`, `docs/providers.md`, `README.md`,
  `CHANGELOG.md`. Also read `prompts/done/2026-12-13-design-extensible-agent.md` for
  context on the previous revision.
- Planning phase: edit docs only. No code, Dockerfiles, CI, recipe files or scripts.
- **Generic and public:** no personal names, hostnames, domains or IPs; use
  `example.com` and `backups-example-*` buckets.
- **The security model is the product.** Nothing here may give the agent read, list or
  delete rights, give the server read or delete rights, put the `age` identity where
  the agent or server runs, or make the agent prune. The skip decision must be made
  from **local agent state only**: the agent never lists or heads the bucket. If a
  change would break this, stop and report.
- Mark untested provider or tool behaviour **Unverified**, with a prototype check.

## Working tree check

Before making any edits, run `git status --porcelain` and cross-reference the files
this plan needs to modify (`docs/design.md`, `docs/decisions.md`,
`docs/threat-model.md`, `docs/providers.md`, `README.md`, `CHANGELOG.md`). If any of
those files have uncommitted changes, list them and ask the user before touching them.
Surface unrelated dirty files once as awareness; don't block. This file (the handoff
prompt itself) is exempt. It's expected to be modified by "When done" below.

## What to do

### 1. Skip-unchanged returns (agent side: §4.1, §4.3, §4.10)

- Each run still collects every source and builds `manifest.json` with per-file
  SHA-256. Compute a `content_hash`: SHA-256 of the canonical JSON of the sorted
  `(source name, relative path, size, sha256)` list. It covers **collected content
  only**, not tar metadata, timestamps, host, run id or agent version.
- **Skip rule:** if `content_hash` equals the hash of the last **successfully
  uploaded** bundle (from local state), and that upload is younger than
  `max_upload_age`, and no tier is due an upload (see §3 below), then upload nothing.
  The run result is `unchanged`.
- **Forced upload:** `max_upload_age` (default `24h`, must be ≥ the schedule interval)
  forces an upload even when nothing changed. This bounds how long a lying or broken
  agent can claim "unchanged". Make the reason explicit in the doc.
- **Lost state** (state volume wiped): there's no last hash, so the agent uploads.
- Hashing collected content means a false "changed" (e.g. a `pg_dump` that isn't
  byte-stable) only costs an extra upload. A false "unchanged" can't happen. Bring the
  determinism note back, briefly.
- **Object key:** keep the current run-id-based key. Don't put the content hash in the
  key; the listing shouldn't reveal change patterns. The hash goes in the manifest and
  in the report.
- Config: an `upload:` (or similar) block with `skip_unchanged: true` (default on) and
  `max_upload_age`. Update the §4.10 examples, including an hourly database job.

### 2. The server knows why there's no new object (§5.3, §5.4, §6.3, §6.4, §6.5, §6.2, §6.7)

This is the core of the change; write it so the value is obvious.

- **Report payload:** add `content_hash` and status `unchanged`. An `unchanged` report
  carries `unchanged_since`: the `run_id` and object key(s) of the upload whose content
  it matches. A normal upload report carries the new `content_hash` as well.
- **Verification of an `unchanged` run:** the server checks that the referenced object
  still exists as the **current** (not hidden) version, with the size recorded when it
  was reported, and that its `content_hash` (from the earlier report) matches. If it
  does, the run is **verified-unchanged**. If the referenced object is missing or
  hidden, raise a **tamper/inconsistency alert**: the agent claims nothing changed
  since an object that isn't there.
- **Status the server can now give**, per job, distinguishing:
  - `uploaded`: a new object, verified in the listing
  - `unchanged`: reported unchanged, verified against the last object
  - `failed`: the agent reported failure, with the reason
  - `missed`: no report by `next_run_at + grace`
  - `not verified`: reported but the listing disagrees
  - `stale`: the newest verified upload is older than `max_upload_age` + grace, even
    though reports keep saying `unchanged`. This catches an agent that lies about
    "unchanged".
- **Bucket-only age check:** for each tier, the newest object must be younger than that
  tier's **upload** interval plus grace. The upload interval is `max_upload_age` for the
  finest tier, not the schedule interval, because skips are expected. State this
  clearly; it replaces the current §6.3 rule 3.
- **UI:** the jobs page shows last run result (uploaded / unchanged / failed / missed),
  last change (time of the last upload whose hash differed), last upload, and
  verified. Run history shows unchanged runs compactly (e.g. collapsed runs of
  `unchanged`), so hourly jobs stay readable.
- **Health and alerts:** `unchanged` is healthy. `stale`, the inconsistency case and
  `missed` are alerts. Add them to §6.5 and §6.6.
- **Schema:** add `content_hash` and `unchanged_since_run_pk` (or similar) to `runs`,
  and anything verification needs. Plan for row growth (hourly ≈ 8,760 runs per job
  per year). Add a run-history retention setting on the server (e.g. keep unchanged
  runs for 90 days, keep uploads and failures longer), and note it.
- **Trust note:** keep the line "the report is a claim". `unchanged` is a claim checked
  against an existing object, and the forced upload plus `stale` bound how long a false
  claim can hold. Add this to the threat model.

### 3. Tier ladder for sub-daily schedules (§4.6, §8, §2 diagram, providers.md)

Generalise the current "week's first bundle also goes to weekly" rule (decision 12) into
a ladder. Each tier is its own bucket, since default lock is per bucket.

| Tier | Gets | Example lock / lifecycle |
|---|---|---|
| `frequent` (optional) | every upload | 3 days, governance |
| `daily` | the first upload of each day, plus every upload when `frequent` isn't used | 30 days, governance |
| `weekly` | the first upload of each ISO week | 180 days, compliance |
| `long` (optional) | the first upload of each month | 7 years, compliance |

- Decide on naming: rename `run` to `daily` and add `frequent`, or keep `run` as the
  finest tier and add `daily` in between. Pick the option that keeps the config and
  docs simplest for someone with only daily jobs (they should need no `frequent`
  bucket). Explain the choice in decisions.md.
- **Due tiers:** a tier is "due" when no upload has gone to it in the current
  period (day / ISO week / month, in the job's `TZ`), from local state. If any tier is
  due, the run uploads even if nothing changed, and the same ciphertext goes to every
  due tier. So `daily` and `weekly` always get an object every period even for data
  that never changes, and the bucket-only check per tier stays simple.
- Make sure skip-unchanged and due tiers compose cleanly. Write out the decision table
  for one run: changed? × tiers due? → which buckets get a `PutObject`.
- Update the §8 worked example and cost table: show a 300 MB job at hourly with
  `frequent` 3 d + `daily` 30 d + `weekly` 180 d, with and without skip-unchanged,
  against the earlier numbers (hourly, 30-day lock, no skip ≈ 216 GB). Keep "verify at
  signup" on prices.
- Update `providers.md` bucket setup to show the optional `frequent` bucket and adjust
  key examples (one write key per job per tier used).
- Update the key helper (§7.4) to cover whichever tiers a job uses.

### 4. Scheduling that scales with the interval (§4.9, §6.4)

- `jitter` default becomes `min(10m, 10% of the schedule interval)`. Reject a config
  where `jitter` ≥ the interval.
- Missed-run grace defaults to `max(5m, 25% of the interval)` plus jitter, capped at
  1 h. An admin can override it per job in `server.yml`.
- **Overlap:** if a run is still going when the next tick fires, the tick is not
  started. The agent records an `overlap` and includes it in the next report; the
  server shows it and alerts after N consecutive overlaps (default 3). Document that
  the finest supported schedule is **hourly**. Sub-hourly cron is allowed but
  documented as unsupported for full dumps.
- State the limit plainly in §1 non-goals or §4.9: for losing at most a few minutes
  of data, use the database's own continuous archiving / PITR tooling. backup-ledger
  can ship that tool's output with a `dir` source.

### 5. Several jobs per agent: open decision only

Add a §9 open decision: "one job per agent (run two sidecars to back up a database
hourly and a file tree daily) vs several jobs in one agent config". Recommend **one
job per agent for 0.1** and say why (simpler config, state, health and keys), with
several jobs as a later option. Show the two-sidecar pattern in a §4.10 example
(`forgejo-db` hourly postgres-only + `forgejo` daily full). Don't redesign the config
format for several jobs.

### 6. Decisions, threat model, open decisions, prototype checks, phases

- `docs/decisions.md`, newest at top, dated 2026-12-13:
  - **Skip-unchanged reinstated.** Reverses the earlier "dropping skip-unchanged"
    entry. Don't delete that entry; add a new one that supersedes it, and add a
    one-line "Superseded by …" note to the old one. Why: sub-daily schedules; the
    server makes skips explainable. Rejected: true incrementals / per-file deltas
    (chain fragility, lifecycle versus base objects, need to read or list the remote,
    little gain for single-file DB dumps).
  - Server-side verification of `unchanged` runs and the `stale` state.
  - Tier ladder (supersedes decision 12's rule; same note pattern).
  - Interval-scaled jitter and grace; overlap handling; hourly as the supported floor.
  - Tier naming choice.
- `docs/threat-model.md`: add the "agent claims unchanged forever" position and how
  forced upload + `stale` + the inconsistency alert bound it. Note that the report
  now reveals to the server *when* data changes (the content hash), which is
  acceptable since the server is already trusted with run metadata. Keep the hash out
  of object keys so list-key holders don't learn it.
- §9: reverse decision 10 (skip-unchanged → reinstated, `max_upload_age`). Update
  decision 12 (→ tier ladder). Update decision 3 retention numbers to include the
  optional `frequent` tier. Add the several-jobs-per-agent decision. Mark everything
  new **Proposed — to confirm**.
- §10 prototype checks: bring back "two `plain` `pg_dump`s of an idle database hash the
  same"; add "SQLite backup-API copies of an idle DB hash the same"; add "a `dir` source
  over an app's own export dir: does an unchanged app re-export identical bytes?"
  (affects skip rates for HA and *arr exports). Renumber carefully; `providers.md`
  cites checks 1 and 2, so keep those numbers.
- §10 phases: skip-unchanged, due tiers and the ladder belong in **0.1** (agent).
  Server accounting for `unchanged` / `stale` belongs in **0.2**.

### 7. README and CHANGELOG

- Update any README summary that says every run uploads.
- `CHANGELOG.md` `[Unreleased]` → `### Changed`: one entry, for example "Design:
  skip-unchanged reinstated with server-side verification of unchanged runs and a
  `stale` state; tier ladder (`frequent`/`daily`/`weekly`/`long`) for sub-daily
  schedules; interval-scaled jitter and grace."

### 8. Consistency pass

Re-read every edited doc end to end. Check the contents links, section numbers,
decision numbers and prototype-check numbers. Make sure nothing still says "every run
uploads" or "no skip-unchanged", that the tier names are consistent everywhere
(diagram, config examples, key helper, providers, retention, schema), and that every
status value (`running`, `uploaded`/`success`, `unchanged`, `failed`, `missed`,
`stale`, `overlap`) is defined once and used consistently.

## Conventions to honor

- Plain, direct prose matching the existing docs; tables where they already are.
- Keep the **Proposed — to confirm** and **Unverified** markers.
- No personal or site-specific details.
- Commit prefix `docs:`; **no `Co-authored-by:` trailer**; branch `dev`.

## When done

1. Update this file's frontmatter: set `status` (completed/failed), `completed` (the
   date), and `result` (one line).
2. `git mv` this file into `prompts/done/` (on success) or `prompts/failed/` (on
   failure). Create the subdir if it doesn't exist yet. If the file is untracked, a
   plain `mv` is fine.
3. Record any non-obvious decisions in the project's `docs/decisions.md`.
4. Hand off ONE commit covering this prompt file, the files this session modified, and
   the prompt move (the prompt is **not** pre-committed — it bundles in here). Present
   the file list and a one-line message summarising the changes.
   - **If you are a spawned agent:** do **not** commit. Prepare the working tree, then
     report the file list + proposed message back to the orchestrating session, which
     surfaces the `y/n` to the user.
   - **If you are running directly (manual fallback):** ask the user
     `commit these as "<message>"? (y/n)` yourself. On `y`, stage those specific paths
     and commit on the current branch.
   Either way: never `git add -A`, never push, never auto-commit. By default the message
   is a plain one-liner and the branch is whatever the session is on. **Only if** the
   project also adopts `code-checkin-and-pr` do its branch rules (`dev`, never `main`)
   and commit-prefix conventions (`feat:` / `fix:` / `chore:` / `docs:`, no
   `Co-authored-by:`) apply on top.
