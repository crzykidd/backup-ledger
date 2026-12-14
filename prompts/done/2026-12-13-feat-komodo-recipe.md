---
name: 2026-12-13-feat-komodo-recipe
status: completed
created: 2026-12-13
model: sonnet
completed: 2026-12-13
result: dir folder mode (select_type, complete_marker, max_age), komodo recipe, examples/komodo, check support, tests and docs added; uncommitted in worktree
---

# Task: Komodo Core support: `dir` folder selection with a completion marker, a `komodo` recipe and example (issue #10)

Back up a Komodo Core install as `recipe: komodo`: Core's own nightly database export
(newest *complete* run folder) plus Core's keys dir. Read `gh issue view 10 --comments`
first: the issue has the layout, the proposed fields and the recipe sketch.

## Maintainer decisions (already made)

1. In 0.1 scope, alongside Forgejo. Record that in `docs/decisions.md` and design (the
   0.1 roadmap row, §4 recipes list) — a scope addition, not a security-model change.
2. **Root sidecar, documented.** Komodo writes the backups root, 0600, so the example
   runs the sidecar as `user: "0:0"`, all source mounts `:ro`, no capabilities added, and
   the docs/recipe header say why (and that the agent still has only write-only bucket
   keys). The state dir is then root-owned; the example comment says so.
3. **One job, scheduled after 05:30** (Komodo's DB backup runs at midnight, its key
   rotation at 05:00). Ship one sidecar/job covering `db` and `keys`. While building,
   check Komodo's docs/source for whether "Rotate server keys" changes `core.key` /
   `encryption.key` or only DB records; record the finding (with source links) in the
   decision entry and in the recipe header. If you can't confirm it, say so explicitly
   and keep the 05:30 schedule.

## Before you start

- Read `CLAUDE.md`, `standards.md`, design §4 (sources, `dir`, recipes), §7.0, and
  `backup_ledger/agent/sources/{dir,files,base}.py`, `common/config.py` (`DirSource`),
  `common/recipes.py`, `recipes/forgejo-postgres.yml`, `examples/forgejo-postgres/`,
  `tests/` for dir and recipe tests.
- You run in a **git worktree**. First `git log --oneline -1` and `git log --oneline -5 dev`:
  your base must be the current `dev` tip (it includes the empty-directory fix for #8).
  If not, `git merge --ff-only dev` while the tree is clean. Work only in your worktree;
  this prompt is at `/home/manderse/projects/backup-ledger/prompts/2026-12-13-feat-komodo-recipe.md`
  in the main checkout, which you must not edit.
- Generic and public: placeholder hosts and paths only.

## What to do

1. **`dir` source, folder units.** Add to `DirSource` (names per the issue unless the
   existing config style suggests better; keep `extra="forbid"`):
   - `select_type: file | dir` (default `file`, today's behaviour unchanged).
   - With `dir`: candidates are immediate subdirectories of `path` matching `include`;
     top-level files (e.g. Komodo's stray `Stats.gz`) are never candidates.
   - `complete_marker: str | None`: a folder only counts once this file exists in it;
     `min_age` applies to the marker's mtime when set.
   - `max_age`: if no eligible candidate is newer than this, the source fails with a clear
     message (for Komodo: its own backup hasn't run). Usable for `file` mode too if natural.
   - Ships the whole chosen folder (files and empty subdirs, using the same copy path the
     #8 fix made keep empty dirs) under `sources/<name>/<folder-name>/`.
   - `select: newest` / `new_since_last` work for folders; skip-unchanged works on
     folder content (a day without a new run doesn't re-upload).
   - Unreadable files in the chosen folder fail the source (as `files` does now).
   - `restore_steps(meta)` and `meta` record the chosen folder name.
   - Extend `backup-ledger-agent check` (`agent/check.py`) for the new mode: reports the
     folder that would be picked, whether its marker is present, its age vs `max_age`,
     and unreadable files.
2. **Recipe `recipes/komodo.yml`** per the issue sketch (params `backups_path`,
   `keys_path`, `max_age: 36h`; sources `db` (dir, folder mode, `include:
   "????-??-??_??-??-??"`, `complete_marker: COMPLETE`) and `keys` (files)), with a header
   (UNVERIFIED marker like the Forgejo ones, root sidecar rationale, schedule guidance,
   the "/backups is not a volume in Komodo's example compose" warning) and
   `restore_notes` (keys first; `km database restore` against the restored run folder;
   verify a Stack's secrets decrypt). Add it as a pending prototype check in design §10.
3. **Example `examples/komodo/`**: `compose.yml` (a minimal Core placeholder service with
   the `./backups:/backups` bind mount added and a comment that Komodo's own compose
   lacks it; the sidecar with `user: "0:0"`, `:ro` mounts of backups and keys, `TZ`,
   schedule `30 5 * * *`, write-only key env names, report token), `backup/agent.yml`,
   `.env.example` with `BL_TAG=dev` like the others. Wire it into CI's config-validation
   and compose-validation the same way as the other examples, and the README examples
   table.
4. **Tests:** a fixture tree with a complete run, an incomplete run (STARTED only), a
   failed run, a newer incomplete run, and a stray top-level file: the complete one is
   picked; `min_age` on marker; `max_age` failure; `new_since_last`; unchanged detection;
   empty subdir kept; recipe loads and validates via `config validate`; `check` output.
5. Docs: design §4 (dir source fields), §4.12 (check), recipes list, 0.1 roadmap row,
   §10 prototype check; README examples table and a short Komodo note;
   `CHANGELOG.md` `[Unreleased]` → Added; `docs/decisions.md` entry (scope + root sidecar +
   schedule + the key-rotation finding).
6. Validate: `ruff check . && ruff format --check .`, `pytest -m "not integration"`,
   `pytest -m config_validation`, compose config for `examples/komodo`.

## Conventions to honor

- Commit prefix `feat:`. No `Co-authored-by:`. No new agent rights beyond reading its
  `:ro` mounts; no Docker socket.

## When done

1. Copy this prompt into your worktree at `prompts/done/<same name>.md` with frontmatter
   set (`status: completed`, `completed: 2026-12-13`, `result:` one line).
2. Do **not** commit. Report: worktree path/branch, base commit, file list, test results,
   proposed one-line message (`Closes #10` on a following line), the key-rotation
   finding, decisions, open questions.
