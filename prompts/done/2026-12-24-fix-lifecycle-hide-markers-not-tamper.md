---
name: 2026-12-24-fix-lifecycle-hide-markers-not-tamper
status: completed        # pending | completed | failed
created: 2026-12-24
model: opus              # mixed: tamper-rule design + threat model, then code
completed: 2026-12-24
result: lifecycle_hide_after (bucket + per-job/tier override) makes on-schedule lifecycle hides expected pruning instead of tamper; docs, threat model, migration 0004, tests
---

# Task: stop reporting provider lifecycle hides as tamper (issue #14)

The server treats every unacknowledged hide marker under a job's prefix as
`tamper: hide marker`. The bucket setup we document (`docs/providers.md` §2, design §8)
**requires** lifecycle rules that hide every object after N days, so every job goes
permanently red once its finest tier passes its lifecycle age. In production the
`frequent` tier (hide after 3 days) already shows `503 tamper: hide marker (+46 more)`,
growing by about 24 a day. Daily tiers will follow about 30 days after a job's first
upload, and weekly tiers at 180 days. Fix the design, then the code, in one commit.

## Before you start

- Read `CLAUDE.md`, `standards.md` (note the ship-to-`dev` deviation) and the top of
  `docs/decisions.md`.
- Read the issue in full: `gh issue view 14`. It has the observed data, code locations
  and a proposed fix. Treat the proposal as a starting point, not a spec.
- Read design §8 (Retention, the tier ladder), the "Tamper signals → Hide markers and
  acknowledgement" bullet (around `docs/design.md:1514`), the "which runs are
  verified" / `unchanged` rules (around lines 1435–1460, which already say lifecycle
  expiry must never read as tampering), `docs/threat-model.md` (row 1 and the hide
  discussion near line 103), and `docs/providers.md` §2.
- Code: `backup_ledger/server/logic/verify.py` (the "Findings from listings" loop,
  around line 378), `backup_ledger/server/logic/listing.py` (`ObjectVersion`,
  `DeleteMarker`), `backup_ledger/server/config.py` (`BucketConfig`, `JobOverride`),
  `backup_ledger/server/worker.py` (acknowledge, `known_marker_ids`), and the existing
  verify tests under `tests/`.

## Working tree check

Before making any edits, run `git status --porcelain` and cross-reference the files
this plan needs to modify. If any of those files have uncommitted changes, list them
and ask the user before touching them. Surface unrelated dirty files once as
awareness; don't block. This file (the handoff prompt itself) is exempt — it's
expected to be modified by "When done" below.

## What to do

### 1. Design (decide, then write it down)

Settle these, and record the reasoning in `docs/decisions.md`:

- **Where the lifecycle age lives.** The issue proposes `lifecycle_hide_after` on
  `BucketConfig`. Each tier is a bucket, but the design also allows **per-prefix
  lifecycle rules in a shared bucket** (§8), so one bucket can have different hide ages
  per job. Choose: bucket-level only, bucket-level plus a per-job/per-tier override, or
  something else. Keep it simple and justify the choice. Leaving it unset must keep
  today's behaviour (every marker is a finding), so nothing changes silently for
  existing configs.
- **The matching rule.** A marker is expected pruning only when it can be tied to a
  hidden version of the same key whose age at hide time falls inside
  `[hide_after − small skew tolerance, hide_after + slack]`. Slack covers B2 running
  rules once a day; the observed lag was about 0.5 day on a 3-day rule. Pick defaults
  (the issue suggests 2 d slack and 1 h skew). Say what happens with no matching version,
  several versions of the key, a marker that is itself not latest (re-upload after a
  hide), and a delete marker on the S3 path.
- **Security argument (threat model).** A stolen write-only B2 key can hide files by
  name. Show that the exemption doesn't hide an attack that matters: a marker earlier
  than the lifecycle age still alerts, and hiding an object that lifecycle would hide
  anyway gains the attacker nothing. Confirm that `object hidden` on the latest claim and
  the `unchanged` inconsistency check stay unchanged. Note the residual risk: an attacker
  hiding exactly in the window, or an operator setting `hide_after` wrong. Update
  `docs/threat-model.md` to match.
- **Is `lifecycle_hide_after` cross-checked?** Decide whether config validation should
  warn when it is at or below the job's `max_upload_age`. Design §8 already says the
  lifecycle age must stay well above it.
- **UI and acknowledgement.** Expected-pruning markers produce no finding. Decide whether
  the job page shows a count of them (e.g. "N lifecycle hides, expected") so an operator
  can still see them. Keep it minimal. The acknowledge flow stays for real findings.
- **Prototype check 2 evidence.** The production data in #14 (3-day lock, 3-day hide,
  markers about 3.5 days after upload) is real-world evidence about B2 lifecycle timing.
  Record what it does and does **not** show in `docs/decisions.md`. Lock equals
  lifecycle age here, so it doesn't settle whether a still-locked file is hidden early.
  Per `CLAUDE.md`, don't remove any *unverified* marker unless the evidence settles it.

Update `docs/design.md` (the Tamper signals bullet, the server config reference, §8's
operator notes) and `docs/providers.md` §2 (tell operators to set the hide age to match
their lifecycle rule).

### 2. Code

- Add the config field(s) with pydantic validation, and the optional cross-check warning
  if you chose one.
- Thread the hide age into verification for each tier/listing, keeping `verify.py`'s
  logic pure (inputs in, findings out) as it is now.
- Implement the matching rule. Markers that don't match stay `tamper: hide marker`
  exactly as today.
- Add the expected-hide count to the job page only if the design calls for it.
- Update `examples/` server configs to show the new field with the documented tier
  ladder values (3d / 30d / 180d / 2557d), using generic names only.

### 3. Tests

Cover at least the following in `tests/`:
- a marker inside the window, which gives no finding
- a marker too early, which gives a tamper finding
- a marker too late (past the slack), which gives a tamper finding
- no matching version, which gives a tamper finding
- the field unset, which keeps today's behaviour
- several versions of one key, where the right version is picked
- the latest claim hidden by lifecycle, which still gives `object hidden`
- the config validation

Run `ruff check .`, `ruff format --check .` and `pytest`; all must pass. Run the
integration tests too if your change touches anything they cover.

## Conventions to honor

- `CHANGELOG.md` `[Unreleased]`: a `### Fixed` entry (operator-visible: new config
  field, health no longer red from lifecycle pruning). Reference #14.
- Generic and public: no real hostnames, bucket names or domains. Use `example.com`
  and `backups-*`.
- The design change and the code ship in the **same commit**.
- Commit message: `fix: ...` with `Closes #14` in the body. **No `Co-Authored-By:` or
  `Co-authored-by:` trailer.**
- Out of scope: issue #15 (size anomaly). Don't touch it.

## When done

1. Update this file's frontmatter: set `status` (completed/failed), `completed` (the
   date), and `result` (one line).
2. `git mv` this file into `prompts/done/` (on success) or `prompts/failed/` (on
   failure). Create the subdir if it doesn't exist yet.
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
