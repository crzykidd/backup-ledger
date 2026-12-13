"""The server's report schema accepts exactly what the agent's build_report produces."""

from datetime import UTC, datetime, timedelta

import pytest

from backup_ledger.common.report_schema import (
    API_REVISION_MAX,
    API_REVISION_MIN,
    JOB_SLUG_RE,
    Report,
)
from tests.server.reportdata import SAMPLE, report

report_mod = pytest.importorskip("backup_ledger.common.report")
run_mod = pytest.importorskip("backup_ledger.agent.run")


def _config():
    from backup_ledger.common.config import AgentConfig
    from tests.conftest import base_config

    return AgentConfig.model_validate(base_config())


def _result(status: str, **kw):
    now = datetime(2026, 12, 14, 3, 0, 12, tzinfo=UTC)
    fields = dict(
        run_id="6f1c2c8e-0000-4000-8000-000000000001",
        status=status,
        started_at=now,
        ended_at=now + timedelta(minutes=2),
        error=None,
        content_hash="sha256:" + "9a" * 32,
        uploads=[],
        exit_code=0,
    )
    fields.update(kw)
    return run_mod.RunResult(**fields)


UPLOADS = [
    {
        "tier": "daily",
        "bucket": "backups-example-daily",
        "object_key": "forgejo/daily/2026/12/x.tar.zst.age",
        "etag": '"e"',
        "bytes": 10,
    }
]


@pytest.mark.parametrize(
    "status,kw",
    [
        ("running", {}),
        (
            "uploaded",
            {
                "uploads": UPLOADS,
                "bundle_bytes": 10,
                "sources": [
                    {"name": "db", "type": "postgres", "status": "ok", "bytes": 5, "files": 1}
                ],
            },
        ),
        (
            "unchanged",
            {
                "unchanged_since": {
                    "run_id": "prev",
                    "uploaded_at": "2026-12-13T03:02:40Z",
                    "bytes": 10,
                    "uploads": [{k: UPLOADS[0][k] for k in ("tier", "bucket", "object_key")}],
                }
            },
        ),
        ("failed", {"error": "source db: pg_dump exited 1", "content_hash": None, "exit_code": 1}),
        ("uploaded", {"uploads": UPLOADS, "bundle_bytes": 10, "warnings": ["source x failed"]}),
    ],
)
def test_build_report_output_validates(status, kw):
    cfg = _config()
    payload = report_mod.build_report(
        cfg,
        _result(status, **kw),
        overlaps=2,
        next_run_at=datetime(2026, 12, 15, 3, 30, tzinfo=UTC),
        timezone="UTC",
    )
    parsed = Report.model_validate(payload)
    assert parsed.status == status
    assert parsed.overlap_count == 2
    assert parsed.job == cfg.job
    if status == "unchanged":
        assert parsed.unchanged_since.run_id == "prev"
    if status == "uploaded":
        assert parsed.bundle.uploads[0].bytes is None or parsed.bundle.uploads[0].bytes == 10


def test_api_revision_matches_agent():
    assert API_REVISION_MIN <= report_mod.API_REVISION <= API_REVISION_MAX


def test_job_slug_rule_matches_agent():
    from backup_ledger.common.config import AgentConfig
    from tests.conftest import base_config

    for slug in ("forgejo", "a-1", "Bad", "-x", "x_y", "a" * 64, "a" * 65):
        cfg = base_config()
        cfg["job"] = slug
        try:
            AgentConfig.model_validate(cfg)
            agent_ok = True
        except Exception:
            agent_ok = False
        server_ok = bool(JOB_SLUG_RE.match(slug)) and len(slug) <= 64
        assert agent_ok == server_ok, slug


def test_overlaps_list_tolerated():
    parsed = Report.model_validate(
        report(overlaps=["2026-12-14T04:30:00Z", "2026-12-14T05:30:00Z"])
    )
    assert parsed.overlap_count == 2


def test_unknown_fields_ignored():
    parsed = Report.model_validate(report(some_future_field={"x": 1}))
    assert parsed.job == SAMPLE["job"]


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "done"},
        {"job": "Bad Job"},
        {"run_id": "../etc"},
        {"started_at": "2026-12-14T03:00:12"},  # naive
        {"sources": [{"name": "db", "type": "postgres", "status": "meh"}]},
    ],
)
def test_invalid_reports_rejected(changes):
    with pytest.raises(ValueError):
        Report.model_validate(report(**changes))
