---
name: 2026-12-13-design-confirm-0.1-scope
status: completed        # pending | completed | failed
created: 2026-12-13
model: opus              # opus = research/planning, sonnet = coding
completed: 2026-12-13     # filled when the work is done
result: Decisions 1-5,7-10,12,14 confirmed (6,11 deferred to 0.2); 0.1 scope set to Forgejo on Postgres+MySQL with mysql in 0.1; manual restore §7.0; parallel-build gates; decisions, README, CHANGELOG updated
---

# Task: Record the maintainer's confirmed decisions and lock the 0.1 scope

The maintainer has confirmed the proposed defaults and set the 0.1 scope. Update the
planning docs so the 0.1 build handoff prompt can be written against a settled design.
Docs only. No code.

## Before you start

- Read `CLAUDE.md`, `standards.md`, and in full `docs/design.md`, `docs/decisions.md`,
  `docs/threat-model.md`, `docs/providers.md`, `README.md`, `CHANGELOG.md`.
- Planning phase: no code, Dockerfiles, CI, recipe files or scripts.
- Generic and public: no personal names, hostnames, domains or IPs.
- Don't change the security model. If something below would, stop and report.

## Working tree check

Before making any edits, run `git status --porcelain` and cross-reference the files
this plan needs to modify (`docs/design.md`, `docs/decisions.md`, `README.md`,
`CHANGELOG.md`, possibly `docs/providers.md`). If any of those files have uncommitted
changes, list them and ask the user before touching them. Surface unrelated dirty files
once as awareness; don't block. This file (the handoff prompt itself) is exempt. It's
expected to be modified by "When done" below.

## The maintainer's decisions (2026-12-13)

1. **Confirm the proposed defaults** for §9 decisions **1, 2, 3, 4, 5, 7, 8, 9, 10, 12,
   14**. Decision 13 is already confirmed. Decisions **6** (server auth) and **11**
   (report-token issuance) stay **Proposed** and get decided in the 0.2 phase.
2. **0.1 keeps its designed scope for restore and tiers.** There's no `restore` command
   in 0.1; it stays in 0.3. The `long` tier stays in 0.1.
3. **The 0.1 build starts in parallel with the prototype checks.** This is an exception
   to "prototype checks before 0.1 code".
4. **First app is Forgejo, on Postgres *and* MySQL/MariaDB.** The `mysql` source moves
   from 0.3 into 0.1. The 0.1 recipes are `forgejo-postgres` and `forgejo-mysql` only.
   `gitea-postgres`, `home-assistant`, `sonarr` and `radarr` move out of 0.1.

## What to do

### 1. `docs/design.md` §9

- Change the marker on decisions 1, 2, 3, 4, 5, 7, 8, 9, 10, 12, 14 to **Confirmed by
  the maintainer (2026-12-13)**, using the same wording style as decision 13.
- Leave decisions 6 and 11 as Proposed, and add "decided in the 0.2 phase".
- Update the section's intro sentence if it no longer fits.

### 2. `docs/design.md` §10 phases

- **0.1:** sources `postgres`, `mysql`, `sqlite`, `files`, `dir`, `command`. Recipes:
  `forgejo-postgres` and `forgejo-mysql`. Everything else on the 0.1 row stays,
  including `long`. First user: a Forgejo stack on Postgres (an hourly `forgejo-db` job
  plus a nightly full `forgejo` job); a Forgejo-on-MySQL test stack validates the
  `mysql` recipe.
- **0.3:** remove `mysql`.
- Recipes for Gitea, Home Assistant, Sonarr and Radarr: plan them as **YAML-only
  additions in later minor releases** (0.1.x or 0.2.x), each shipping once its
  prototype check passes. Remove them from 0.1. Say so in the phases text or a note
  under the table, so they aren't tied to a specific phase.
- Make sure the rest of the doc agrees: §4.2.1 primitives table, §4.2.2 recipe list
  ("planned 0.1 recipes"), any examples that imply which recipes ship in 0.1, and the
  README.

### 3. `docs/design.md` §10 prototype checks: parallel build

Add a short paragraph at the top of the prototype checks:
- The 0.1 build runs **in parallel** with these checks (maintainer decision,
  2026-12-13).
- **Gates before the first real (non-test-bucket) upload by a 0.1 build:** #1
  (write-only key), #2 (lock + lifecycle), #9 (`command` isolation).
- **Gates before the `v0.1.0` tag:** #1, #2, #9, plus #7 (`mysqldump` read-only user)
  and #8 (Forgejo recipe paths, including a restore of the Postgres and MySQL
  variants).
- **Don't gate 0.1:** #3 (server, 0.2); #4, #5, #6 (recipes for apps not in 0.1;
  note that the `sqlite` source still needs #5 before a recipe depends on it); #10
  (later); #11–13 (only affect skip rates).
- If a check disproves something, the design and code are fixed before the tag, and
  the result goes in `decisions.md`.

Update check #8 so it explicitly covers Forgejo on both Postgres and MySQL/MariaDB.
Update #7 to say it now gates 0.1.

### 4. Manual restore procedure for 0.1 (`docs/design.md` §7)

Since there's no `restore` command until 0.3, add a subsection (e.g. "7.0" or a clearly
labelled part of §7.1) called **Manual restore (0.1)**:

- Get the bundle: a local copy from `local.path`, or download from the bucket with a
  short-lived read key the operator mints.
- Decrypt and unpack: `age -d -i <identity> bundle.tar.zst.age | zstd -d | tar -x -C
  <out>`, or the equivalent with `tar --zstd`.
- Verify each file against `manifest.json` (a short `sha256sum`-based or `jq`-based
  one-liner or script shape).
- Then follow the §7.2 per-source steps, adding a `mysql` row if there isn't one yet:
  create an empty DB, then `mysql <db> < dump.sql` (or `mariadb`), then start the app.
- State that this procedure is **tested as part of prototype check #8** before
  `v0.1.0`, and that the 0.3 `restore` command automates exactly these steps.

### 5. `docs/decisions.md`

Add entries, newest at top, dated 2026-12-13, in the existing format:
- **Defaults confirmed.** List the decisions confirmed; 6 and 11 deferred to 0.2.
- **0.1 scope: Forgejo-first, `mysql` pulled into 0.1, other recipes deferred.** Why:
  the first deployment is Forgejo, and supporting both of Forgejo's production
  databases from the start makes the recipe system prove itself on two variants.
  Rejected: shipping five recipes whose paths are all Unverified.
- **No restore command in 0.1; manual, tested procedure instead.** Why: maintainer
  decision to keep 0.1 focused on making backups. Risk accepted: restores are manual
  until 0.3. Mitigation: the procedure is tested before tagging.
- **Build in parallel with prototype checks.** List the gates as in step 3. Why: the
  lock/lifecycle check takes days. Risk: rework if a check fails; bounded by the gates.

### 6. README and CHANGELOG

- README: make sure the first supported app is Forgejo (Postgres and MySQL/MariaDB),
  with others planned.
- `CHANGELOG.md` `[Unreleased]` → `### Changed`: one entry, for example "Design:
  defaults confirmed; 0.1 scope set (Forgejo on Postgres and MySQL, `mysql` source in
  0.1, other recipes deferred, manual restore procedure, build in parallel with
  prototype checks)."

### 7. Consistency pass

Re-read the edited docs. Make sure nothing still says `mysql` is 0.3, or that
Gitea/HA/*arr recipes ship in 0.1. Check the decision markers and the contents links.

## Conventions to honor

- Plain, direct prose matching the existing docs.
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
