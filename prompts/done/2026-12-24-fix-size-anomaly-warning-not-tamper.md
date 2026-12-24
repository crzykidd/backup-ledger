---
name: 2026-12-24-fix-size-anomaly-warning-not-tamper
status: completed        # pending | completed | failed
created: 2026-12-24
model: opus              # mixed: new warning severity + design, then code
completed: 2026-12-24     # filled when the work is done
result: size anomaly is a warning (health 200, low-priority one-shot alert) vs the recent max, plus shrink check and per-job factor/off; 666 tests pass
---

# Task: size anomaly becomes a warning against the recent maximum (issue #15)

The size-anomaly check flags the newest object when it is more than 3x the **median** of
the previous 10 in its tier. When data grows steadily, the median lags, so a legitimate
ramp goes red: health returns `503` and the job alerts as tamper for days. Fix the rule
and its severity, following the decisions below (already made by the maintainer), in one
commit.

## Decisions already made (don't reopen; record them in `docs/decisions.md`)

1. **Rule: compare to the largest of the previous 10, not the median.** Flag the newest
   object when it is more than `factor` (default **3**) times the **max** of the previous
   up to 10 objects in the tier. At least 3 earlier objects are still required. Replaying
   the sizes from #15 (1.17 ×4, 1.39, 2.0, 4.45, 11.6 MB), the ratios to the previous max
   are 1.2x, 1.4x, 2.2x and 2.6x, so nothing fires. Today's median rule fires at 4.45
   (3.8x) and at 11.6 (9.9x). A single jump from 1.2 to 12 MB (10x) still fires. The rule
   clears on its own once sizes level off at the new level (option 2 in the issue).
   **Rejected:** a 2x step against the previous object, as the issue suggested. It would
   still have fired on both of the observed steps (2.2x and 2.6x).
2. **Shrink check (new).** Also flag the newest object when it is less than `1/factor`
   of the **median** of the previous 10. The median is right here: a one-off small
   object shouldn't lower the baseline. This catches a host that was wiped or emptied
   before backup. Use the same `factor`, unless you find a strong reason for a separate
   one (record it if so).
3. **Severity: warning, not tamper.** Size anomalies, both growth and shrink, **don't
   fail health**. `/health/jobs/<job>` stays 200 when the only findings are size
   warnings. Warnings show on the job page and the dashboard, and they alert (lower
   priority than tamper) when they appear. They don't make a run "not verified" and they
   don't change the job's ok/failed status. Reason text stays recognisable, e.g.
   `anomaly: newest object 4.2x the recent maximum size` or
   `anomaly: newest object 0.2x the recent median size`.
4. **Per-job tuning.** Add an optional size-anomaly factor to `JobOverride` in
   `server/config.py` (validated, > 1). Let an operator turn the check off for a job,
   e.g. with an explicit `off`/`0` value or a separate boolean; pick one and document it.
   The global default stays in `DefaultsConfig`, or as a constant if you think that's
   cleaner; record which.
5. **No acknowledge flow.** With warning severity it isn't needed, so don't add a table,
   migration or button for it.
6. **Restrict history to the latest version per key.** Hidden or non-latest versions
   (e.g. lifecycle hides before deletion, see #14) don't count towards the window.

## Before you start

- Read `CLAUDE.md`, `standards.md` (note the ship-to-`dev` deviation) and the top of
  `docs/decisions.md`. This prompt runs **after #14**
  (`prompts/done/2026-12-24-fix-lifecycle-hide-markers-not-tamper.md`), which changed
  `verify.py`, design "Tamper signals" and the threat model. Build on that state.
- `gh issue view 15` for the observed data.
- Code: `backup_ledger/server/logic/verify.py` (`_size_anomalies`, `KIND_ANOMALY`,
  `Finding.reason`, `VerifyResult.tamper_findings` / `.verified`), wherever job status and
  badge precedence are computed, `/health/jobs/<job>`, `backup_ledger/server/logic/alerts.py`
  (alert kinds and priorities), the job page and dashboard templates, `server/config.py`.
  Tests: `tests/server/logic/test_verify.py` (`test_size_anomaly`,
  `test_no_anomaly_at_normal_growth`) and `tests/server/test_worker.py`
  (`test_size_anomaly_alerts_as_tamper`, which must change).
- Docs: design "Tamper signals → Size anomaly", the status precedence line just above it
  ("inconsistency/tamper > `not verified` > …"), the alerts section, the server config
  reference and the `JobOverride` docs. Update the `docs/threat-model.md` row 1 "Size
  anomaly" mention to say it's now a warning, and explain why that's acceptable: a
  write-only key can't destroy older locked versions, and the other tamper signals are
  unchanged.

## Working tree check

Before making any edits, run `git status --porcelain` and cross-reference the files
this plan needs to modify. If any of those files have uncommitted changes, list them
and ask the user before touching them. Surface unrelated dirty files once as
awareness; don't block. This file (the handoff prompt itself) is exempt — it's
expected to be modified by "When done" below.

## What to do

1. **Introduce warning severity** in the verify result. Make the smallest change that
   fits the existing model: e.g. a `KIND_WARNING`/`warnings` collection kept apart from
   `findings`, so `verified`, `tamper_findings` and health logic exclude it without
   special cases spread around. Decide where warnings sit in badge precedence. They
   should be visible, but never outrank ok on health. Record the decision.
2. **Rewrite `_size_anomalies`** to implement decisions 1, 2 and 6, taking the factor
   (or "off") from the job's effective config. Keep `verify.py` pure.
3. **Alerts.** Warnings alert once when they appear (and on re-alert only if that is
   how other non-health alerts work; don't invent reminders), at a lower priority than
   tamper. Check that the alert dedupe/transition logic treats them sensibly when a job
   is otherwise ok.
4. **UI.** Show warnings on the job page and as a subtle marker on the dashboard row,
   reusing the existing styles. No JavaScript (strict CSP).
5. **Config.** Add the `JobOverride` field(s) and validation, and update `examples/`
   server configs with a commented example. Use generic names only.
6. **Docs** as listed above, plus the design's config reference.

## Tests

Cover at least the following:
- the #15 ramp (1.17 ×4, 1.39, 2.0, 4.45, 11.6), which gives no finding or warning
- a single 10x spike, which gives a warning
- a spike followed by a same-size upload, which clears
- a shrink below 1/3 of the median, which gives a warning
- fewer than 3 earlier objects, which gives nothing
- the per-job factor override, and the check turned off for a job
- hidden or non-latest versions, which are ignored in the history
- health is 200 and the job status is ok when the only issue is a size warning
- a warning alongside a real tamper finding, where tamper still wins
- the warning alerts at its lower priority (replaces `test_size_anomaly_alerts_as_tamper`)

Run `ruff check .`, `ruff format --check .` and `pytest`, and the integration tests if
your change touches anything they cover. All must pass.

## Conventions to honor

- `CHANGELOG.md` `[Unreleased]`: a `### Changed` or `### Fixed` entry. The change is
  operator-visible (new rule, warning severity, shrink check, new override key).
  Reference #15.
- Generic and public: no real hostnames, bucket names or domains.
- The design change and the code ship in the **same commit**.
- Commit message: `fix: ...` with `Closes #15` in the body. **No `Co-Authored-By:` or
  `Co-authored-by:` trailer.**
- If any step would give the agent or server new storage rights, stop and report (a
  security-model change per `CLAUDE.md`). Nothing here should.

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
