"""Shared fixtures for the run-pipeline tests: a fake source primitive, a fake ``age``,
a controllable clock and a config builder. No real network, no real keys."""

from __future__ import annotations

import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from backup_ledger.agent import run as run_mod
from backup_ledger.agent.sources.base import (
    CollectResult,
    SourceContext,
    SourceError,
    SourcePrimitive,
    hash_tree,
)
from backup_ledger.common.config import AgentConfig, FilesSource

ENDPOINT = "https://s3.us-east-1.amazonaws.com"
MIB = 1024**2


class FakeFilesPrimitive(SourcePrimitive):
    """Copies the tree at ``config.path`` into staging. A file named ``BOOM`` makes it fail."""

    type_name = "files"
    config_model = FilesSource

    def collect(self, config: Any, staging_dir: Path, ctx: SourceContext) -> CollectResult:
        src = Path(config.path)
        if (src / "BOOM").exists():
            raise SourceError("the fake source was told to fail")
        for p in sorted(src.rglob("*")):
            if p.is_file():
                target = staging_dir / p.relative_to(src)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(p.read_bytes())
        return CollectResult(files=hash_tree(staging_dir), meta={"root": "/fake"})

    def restore_steps(self, meta: dict[str, Any]) -> str:
        return ""


class Clock:
    def __init__(self, start: datetime) -> None:
        self.t = start

    def __call__(self) -> datetime:
        return self.t


@pytest.fixture
def clock() -> Clock:
    return Clock(datetime(2026, 12, 14, 3, 0, 0, tzinfo=UTC))  # a Monday


@pytest.fixture(autouse=True)
def fake_primitive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_mod, "get_primitive", lambda type_name: FakeFilesPrimitive())


@pytest.fixture
def fake_bin(tmp_path: Path) -> Path:
    """A directory with a pass-through ``age`` that records its arguments."""
    d = tmp_path / "fakebin"
    d.mkdir()
    script = d / "age"
    script.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {d}/age.args\nexec cat\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return d


def tier_block(name: str) -> dict[str, str]:
    return {
        "bucket": f"backups-test-{name}",
        "key_id_env": f"BL_{name.upper()}_KEY_ID",
        "key_env": f"BL_{name.upper()}_KEY",
    }


def make_config(
    tmp_path: Path, *, tiers: tuple[str, ...] = ("daily", "weekly"), **overrides: Any
) -> AgentConfig:
    (tmp_path / "src").mkdir(exist_ok=True)
    data: dict[str, Any] = {
        "job": "demo",
        "sources": [{"name": "data", "type": "files", "path": str(tmp_path / "src")}],
        "encryption": {"recipients": ["age1" + "q" * 20]},
        "destination": {
            "endpoint": ENDPOINT,
            "region": "us-east-1",
            "tiers": {t: tier_block(t) for t in tiers},
            "multipart_part_size": "5MiB",
        },
        "local": {"path": str(tmp_path / "bundles"), "keep": 2},
        "upload": {"max_upload_age": "30d"},
    }
    for key, value in overrides.items():
        data[key] = value
    return AgentConfig.model_validate(data)


def make_environ(fake_bin: Path | None = None, tiers: tuple[str, ...] = ("daily", "weekly")):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    if fake_bin is not None:
        env["PATH"] = f"{fake_bin}:{env['PATH']}"
    for t in ("frequent", "daily", "weekly", "long"):
        env[f"BL_{t.upper()}_KEY_ID"] = f"AKIA{t.upper()}EXAMPLE"
        env[f"BL_{t.upper()}_KEY"] = f"secret-{t}-value-0123456789"
    return env
