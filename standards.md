# Standards implemented

This project implements the following [standards](https://gitea.crzynet.com/crzynet/homelab-configs/src/branch/main/standards)
from the crzynet `homelab-configs` repo. Each row pins the **version** that this
project has actually wired up.

| Standard | Version | Adopted | Notes |
|---|---|---|---|
| [code-checkin-and-pr](https://gitea.crzynet.com/crzynet/homelab-configs/src/branch/main/standards/code-checkin-and-pr/README.md) | 1.2.0 | 2026-12-13 | **Partial — planning phase, no code.** In effect now: commit prefixes, no `Co-authored-by:`, docs-with-code, `CLAUDE.md` snippet. **CI now in `.github/workflows/` (agent only): Lint, Test, Config validation, Compose validation, Image build (PR build + smoke test, no push), `Analyze (python)`; Migration check arrives with the server in 0.2, image publishing with 0.1 release prep.** **Still pending until the GitHub repo exists:** `dev` branch + protected `main`; CI checks the build phase must add — Lint (`ruff`), Test (`pytest`), Config validation (example YAML configs + compose files parse; agent config schema validates the examples), **Migration check** (server SQLite/Alembic chain from empty to head), Compose validation (`docker compose config --quiet` on `examples/`), Image build for **both** Dockerfiles (PR → build only), SAST (CodeQL, `Analyze (python)`). Image publishing matrix and GHCR retention apply **per image** (`backup-ledger-agent`, `backup-ledger-server`). |
| [release-prep-and-cut](https://gitea.crzynet.com/crzynet/homelab-configs/src/branch/main/standards/release-prep-and-cut/README.md) | 1.1.0 | 2026-12-13 | **Partial.** Bare `VERSION` file (`0.0.0`) is the source of truth for both images; `CHANGELOG.md` has `[Unreleased]`. `/release-prep` + `/release-cut` copied to `.claude/commands/` with known placeholders filled; `<LOCAL_CHECKS>`, `<MAIN_CI_WORKFLOW>`, `<PUBLISH_WORKFLOW>` are `TBD (build phase)` until CI exists. Release must publish both images with the same tags. |
| [handoff-prompt-workflow](https://gitea.crzynet.com/crzynet/homelab-configs/src/branch/main/standards/handoff-prompt-workflow/README.md) | 2.0.0 | 2026-12-13 | `prompts/TEMPLATE.md` copied verbatim; snippet pasted verbatim into `CLAUDE.md`; decision log at `docs/decisions.md`. |

## Not adopted

- **repo-sandbox-permissions** — not adopted (maintainer's decision, 2026-12-13).
