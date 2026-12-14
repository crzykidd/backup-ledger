from sqlalchemy import inspect

from backup_ledger.server import db


def test_upgrade_from_empty_to_head(tmp_path):
    engine = db.make_engine(f"sqlite:///{tmp_path}/m.db")
    assert db.current_revision(engine) is None
    db.upgrade(engine)
    db.upgrade(engine)  # idempotent
    assert db.current_revision(engine) is not None
    tables = set(inspect(engine).get_table_names())
    expected = {
        "jobs",
        "job_tiers",
        "runs",
        "run_uploads",
        "run_sources",
        "run_overlaps",
        "verifications",
        "bucket_checks",
        "alert_events",
        "restore_tests",
        "users",
        "sessions",
        "login_attempts",
        "audit_log",
        "job_tokens",
    }
    assert expected <= tables


def test_no_drift_between_models_and_migrations(tmp_path):
    engine = db.make_engine(f"sqlite:///{tmp_path}/m.db")
    db.upgrade(engine)
    assert db.schema_drift(engine) == []


def test_sqlite_pragmas(tmp_path):
    engine = db.make_engine(f"sqlite:///{tmp_path}/m.db")
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar() == 5000
