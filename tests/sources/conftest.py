import logging
from pathlib import Path

import pytest

from backup_ledger.agent.sources.base import SourceContext


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "integration: needs Docker; skipped when unavailable")


@pytest.fixture
def make_ctx():
    def _make(environ: dict[str, str] | None = None) -> SourceContext:
        return SourceContext(
            job="testjob",
            run_id="run-1",
            environ=environ or {},
            log=logging.getLogger("test-source"),
        )

    return _make


@pytest.fixture
def staging(tmp_path: Path) -> Path:
    """``<root>/staging/<name>`` shaped like the pipeline's layout."""
    d = tmp_path / "run" / "staging" / "src"
    d.mkdir(parents=True)
    return d


WRAPPER = """#!/bin/bash
# Runs the real client tool from a Docker image, on the host network.
args=(); out=""
while [ $# -gt 0 ]; do
  case "$1" in
    -f) out="$2"; shift 2 ;;
    --defaults-file=*) shift ;;
    *) args+=("$1"); shift ;;
  esac
done
cmd=(docker run --rm --network host -e PGPASSWORD -e MYSQL_PWD {image} {tool} "${{args[@]}}")
if [ -n "$out" ]; then exec "${{cmd[@]}}" > "$out"; else exec "${{cmd[@]}}"; fi
"""


def write_docker_wrappers(bin_dir: Path, image: str, tools: dict[str, str]) -> None:
    """Create ``bin_dir/<name>`` scripts that run ``<tool>`` inside ``image``."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name, tool in tools.items():
        p = bin_dir / name
        p.write_text(
            WRAPPER.replace("{image}", image)
            .replace("{tool}", tool)
            .replace("{{", "{")
            .replace("}}", "}")
        )
        p.chmod(0o755)
