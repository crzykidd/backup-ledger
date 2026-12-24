# Standards implemented

This project implements the following [standards](https://gitea.crzynet.com/crzynet/homelab-configs/src/branch/main/standards)
from the crzynet `homelab-configs` repo. Each row pins the **version** that this
project has actually wired up.

| Standard | Version | Adopted | Notes |
|---|---|---|---|
| [code-checkin-and-pr](https://gitea.crzynet.com/crzynet/homelab-configs/src/branch/main/standards/code-checkin-and-pr/README.md) | 1.2.0 | 2026-12-13 | **Fully wired (0.1.0 released 2026-12-13).** Commit prefixes, no `Co-authored-by:`, docs-with-code, `CLAUDE.md` snippet. CI in `.github/workflows/`: Lint, Test, Integration (agent e2e on built images, split from Test 2026-12-13), Config validation, Migration check (now exists: server SQLite/Alembic chain from empty to head, then `db check` for drift between models and migrations), Compose validation, Image build (PR build + smoke test, no push), `Analyze (python)`. Image publishing (`publish.yml`, both images, linux/amd64), GHCR retention (`retention.yml`) and Dependabot (`dependabot.yml`). **Branch protection on `main` is set by the maintainer in GitHub settings; required checks: `Lint`, `Test`, `Config validation`, `Migration check`, `Compose validation`, `Image build`, `Analyze (python)`.** Publishing matrix and retention apply **per image** (`backup-ledger-agent`, `backup-ledger-server`). |
| [release-prep-and-cut](https://gitea.crzynet.com/crzynet/homelab-configs/src/branch/main/standards/release-prep-and-cut/README.md) | 1.1.0 | 2026-12-13 | **Partial.** Bare `VERSION` file (`0.1.0`, first release cut 2026-12-13) is the source of truth for both images; `CHANGELOG.md` has `[Unreleased]`. `/release-prep` + `/release-cut` copied to `.claude/commands/` with known placeholders filled; `<LOCAL_CHECKS>` (`ruff check .`, `ruff format --check .`, `pytest`), `<MAIN_CI_WORKFLOW>` (`CI`) and `<PUBLISH_WORKFLOW>` (`Publish images`) are filled; `DOCS_TO_SYNC` beyond README/CHANGELOG is still TBD. Release must publish both images with the same tags. |
| [handoff-prompt-workflow](https://gitea.crzynet.com/crzynet/homelab-configs/src/branch/main/standards/handoff-prompt-workflow/README.md) | 2.0.0 | 2026-12-13 | `prompts/TEMPLATE.md` copied verbatim; snippet pasted verbatim into `CLAUDE.md`; decision log at `docs/decisions.md`. **Deviation (maintainer, 2026-12-13):** finished, verified work is committed and pushed to `dev` without the per-commit `y/n` (see `docs/decisions.md`, 2026-12-24). Still one commit per prompt, never `git add -A`, never push to `main`. |

## Not adopted

- **repo-sandbox-permissions** — not adopted (maintainer's decision, 2026-12-13).
