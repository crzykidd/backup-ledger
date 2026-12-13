import sqlite3
from pathlib import Path

import pytest

from backup_ledger.agent.sources.base import SourceError
from backup_ledger.agent.sources.sqlite import SqlitePrimitive
from backup_ledger.common.config import SqliteSource


def cfg(path: Path) -> SqliteSource:
    return SqliteSource(name="db", type="sqlite", path=str(path))


@pytest.fixture
def wal_db(tmp_path: Path):
    path = tmp_path / "app.db"
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    conn.executemany("INSERT INTO t (v) VALUES (?)", [(f"row{i}",) for i in range(100)])
    conn.commit()
    yield path, conn
    conn.close()


def test_backup_of_wal_db_with_open_writer(wal_db, staging, make_ctx):
    path, writer = wal_db
    # Uncheckpointed data lives only in the -wal file.
    writer.execute("INSERT INTO t (v) VALUES ('latest')")
    writer.commit()
    assert Path(f"{path}-wal").exists()

    res = SqlitePrimitive().collect(cfg(path), staging, make_ctx())

    assert [f.path for f in res.files] == ["app.db"]
    assert res.meta["source_path"] == str(path)
    assert res.meta["page_count"] > 0
    assert res.meta["sqlite_version"] == sqlite3.sqlite_version
    assert sorted(p.name for p in staging.iterdir()) == ["app.db"]  # no -wal/-shm
    copy = sqlite3.connect(staging / "app.db")
    try:
        assert copy.execute("SELECT count(*) FROM t").fetchone()[0] == 101
        assert copy.execute("SELECT v FROM t ORDER BY id DESC LIMIT 1").fetchone()[0] == "latest"
    finally:
        copy.close()


def test_backup_while_other_connection_writes(wal_db, staging, make_ctx):
    path, writer = wal_db
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO t (v) VALUES ('uncommitted')")
    res = SqlitePrimitive().collect(cfg(path), staging, make_ctx())
    copy = sqlite3.connect(staging / "app.db")
    try:
        assert copy.execute("SELECT count(*) FROM t").fetchone()[0] == 100
    finally:
        copy.close()
    assert res.files
    writer.rollback()


def test_missing_file(tmp_path, staging, make_ctx):
    with pytest.raises(SourceError, match="not found"):
        SqlitePrimitive().collect(cfg(tmp_path / "nope.db"), staging, make_ctx())


def test_not_a_database_fails(tmp_path, staging, make_ctx):
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"this is not a sqlite database" * 100)
    with pytest.raises(SourceError):
        SqlitePrimitive().collect(cfg(bad), staging, make_ctx())


def test_corrupt_database_fails(tmp_path, staging, make_ctx):
    path = tmp_path / "c.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    conn.execute("CREATE INDEX i ON t (v)")
    conn.executemany("INSERT INTO t (v) VALUES (?)", [(f"row{i}" * 10,) for i in range(2000)])
    conn.commit()
    conn.close()
    data = bytearray(path.read_bytes())
    for off in range(4096 * 5, 4096 * 7):
        data[off] = 0xFF
    path.write_bytes(bytes(data))
    with pytest.raises(SourceError):
        SqlitePrimitive().collect(cfg(path), staging, make_ctx())


def test_restore_steps_names_paths():
    text = SqlitePrimitive().restore_steps({"source_path": "/data/app.db", "file": "app.db"})
    assert "/data/app.db" in text
    assert "-wal" in text
