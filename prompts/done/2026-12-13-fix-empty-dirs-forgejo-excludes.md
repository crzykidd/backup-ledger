---
name: 2026-12-13-fix-empty-dirs-forgejo-excludes
status: completed         # pending | completed | failed
created: 2026-12-13
model: sonnet
completed: 2026-12-13
result: empty dirs kept in bundles + manifest empty_dirs; Forgejo recipe excludes moved under gitea/; tests, docs, changelog done
---

# Task: keep empty directories in `files` bundles, and fix the Forgejo recipe excludes (issues #8, #9)

A restore test of a real Forgejo backup found (a) the `files` source drops empty
directories, so a bare git repo with only `packed-refs` restores as "not a git
repository", and (b) the Forgejo recipes' excludes (`log/**`, `queues/**`, …) match
nothing because Forgejo keeps those under `gitea/`. Read `gh issue view 8` and
`gh issue view 9` first.

## Before you start

- Read `CLAUDE.md`, `standards.md`, design §4 (sources/recipes), §5/§6 (bundle, manifest),
  §7.0 (manual restore), and `docs/decisions.md` top entries.
- You run in a **git worktree**. First run `git log --oneline -1`: it must be `ad7062a`
  or later on `dev`. If it isn't (worktrees have been created from an old commit), run
  `git merge --ff-only dev` while the tree is clean. Work only in your worktree. This
  prompt is at `/home/manderse/projects/backup-ledger/prompts/2026-12-13-fix-empty-dirs-forgejo-excludes.md`
  in the main checkout; don't edit the main checkout.
- A parallel agent is adding a build revision to startup logs (version.py, Dockerfiles,
  publish workflow, service/server startup). Don't touch those. Keep `CHANGELOG.md` /
  `README.md` / `docs/design.md` / `docs/decisions.md` edits in your own bullets/entries.
- Generic and public: no personal hostnames, IPs or paths.

## What to do

1. **#8 empty directories.** In `backup_ledger/agent/sources/files.py`, a non-excluded
   directory is created in staging even when empty, with its mode and mtime preserved
   (as files are). Excluded dirs stay out. Check `bundle.py` (tar creation) keeps empty
   dirs and their mode/mtime, and that `hash_tree` / `content_hash` changes are sensible:
   adding or removing an empty dir should change the content hash (a restore differs),
   and it must stay deterministic. If that changes hashes for existing trees with no empty
   dirs, avoid it (then the first run after upgrade isn't forced to re-upload); say what you
   chose in `docs/decisions.md`.
   - Record directories in `manifest.json` (at least empty ones; your call whether all
     dirs) so a restore can be checked against it. Update the manifest docs in design and
     any schema/tests. Keep backward compatibility for reading older manifests if the
     code reads them anywhere.
   - Also check the `dir` source and the `command` source (`BL_OUTPUT_DIR`): if they ship
     trees via the same path, empty dirs should survive there too.
   - Tests: an empty dir under `path` round-trips bundle → extract with mode; a bare git
     repo with only `packed-refs` (create it with `git init --bare` + a commit pushed from
     a temp clone + `git pack-refs --all`, then remove now-empty loose ref files) is
     collected, bundled, extracted and passes `git fsck` and `git rev-parse HEAD`. Skip
     that test if `git` isn't available. Use the real `age` only if the existing tests do;
     otherwise test at the bundle layer.
2. **#9 Forgejo excludes.** In both `recipes/forgejo-*.yml` change the excludes to the
   real layout: `gitea/log/**`, `gitea/queues/**`, `gitea/indexers/**`, `gitea/tmp/**`
   (keep `ssh/**`). Check `examples/forgejo-*/backup/agent.yml` for copies of the old
   paths. Add a recipe test that builds a fixture tree with the official Forgejo data-dir
   layout (`gitea/{conf/app.ini,jwt,queues,indexers,log,tmp,avatars,attachments,home}`,
   `git/{repositories/<owner>/<repo>.git,lfs,.ssh}`, `ssh/`) and runs the recipe's real
   excludes through the `files` exclude matcher, asserting exactly what's excluded and
   that `gitea/conf/app.ini` and the repos are kept. Leave the recipe's UNVERIFIED marker.
3. Restore notes: in both Forgejo recipes' `restore_notes` and design §7.0, mention that
   empty directories are restored as of this version, and that bundles from older agents
   may lack empty `refs/heads` / `refs/tags`: run `mkdir -p refs/heads refs/tags` in each
   restored `*.git` if git says "not a git repository".
4. `CHANGELOG.md` `[Unreleased]` → Fixed (both), `docs/decisions.md` entry.
5. Validate: `ruff check . && ruff format --check .`, `pytest -m "not integration"`,
   `pytest -m config_validation`, and the agent e2e (`pytest -m integration tests/e2e`)
   if Docker is available, since bundle/manifest changed.

## Conventions to honor

- Commit prefix `fix:`. No `Co-authored-by:`. Don't weaken the security model.

## When done

1. Copy this prompt into your worktree at `prompts/done/<same name>.md` with frontmatter
   set (`status: completed`, `completed: 2026-12-13`, `result:` one line).
2. Do **not** commit. Report: worktree path/branch, base commit, file list, test results,
   proposed one-line message (`Closes #8, #9` on a following line), decisions, open
   questions.
