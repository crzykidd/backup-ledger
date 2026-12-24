import copy
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from tests.dockerdb import DbServer, docker_ok, start_db, stop_db

ROOT = Path(__file__).resolve().parents[1]
RECIPES = ROOT / "recipes"
EXAMPLES = ROOT / "examples"


def base_config() -> dict[str, Any]:
    """A minimal valid hand-written config (no recipe)."""
    return {
        "job": "forgejo",
        "schedule": "30 3 * * *",
        "sources": [
            {
                "name": "db",
                "type": "postgres",
                "host": "db",
                "database": "forgejo",
                "user": "backup_ro",
                "password_env": "PG_BACKUP_PASSWORD",
                "pg_major": 17,
            },
            {"name": "data", "type": "files", "path": "/source/data"},
        ],
        "encryption": {"recipients": ["age1exampleprimaryxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"]},
        "destination": {
            "endpoint": "https://s3.example.com",
            "region": "us-example-1",
            "tiers": {
                "daily": {
                    "bucket": "backups-example-daily",
                    "key_id_env": "BL_DAILY_KEY_ID",
                    "key_env": "BL_DAILY_KEY",
                },
                "weekly": {
                    "bucket": "backups-example-weekly",
                    "key_id_env": "BL_WEEKLY_KEY_ID",
                    "key_env": "BL_WEEKLY_KEY",
                },
            },
        },
    }


@pytest.fixture
def cfg() -> dict[str, Any]:
    return copy.deepcopy(base_config())


@pytest.fixture
def recipes_dir() -> Path:
    return RECIPES


_SERVERS: dict[str, DbServer] = {}


def _server(kind: str) -> DbServer:
    if not docker_ok():
        pytest.skip("Docker not available")
    if kind not in _SERVERS:
        _SERVERS[kind] = start_db(kind)
    return _SERVERS[kind]


@pytest.fixture(scope="session", autouse=True)
def _db_servers(request: pytest.FixtureRequest):
    """Start the DB containers the selected tests need, in parallel, once per session.

    Tests declare them with ``@pytest.mark.dbs("mysql", "mariadb")``; the per-image
    fixtures below then just look the running container up (and start one lazily if the
    marker was forgotten).
    """
    kinds = sorted(
        {
            kind
            for item in request.session.items
            for marker in item.iter_markers("dbs")
            for kind in marker.args
        }
    )
    if kinds and docker_ok():
        with ThreadPoolExecutor(len(kinds)) as pool:
            started = list(pool.map(_start_or_none, kinds))
        _SERVERS.update({k: s for k, s in zip(kinds, started, strict=True) if s})
    yield
    for server in _SERVERS.values():
        stop_db(server.name)
    _SERVERS.clear()


def _start_or_none(kind: str) -> DbServer | None:
    try:
        return start_db(kind)
    except Exception:  # noqa: BLE001 - the test using it will retry and report the error
        return None


# One container per image for the whole session, shared by the source and `check`
# integration tests. Tests that parametrize over flavors pick one with
# ``request.getfixturevalue(f"{flavor}_server")``.
@pytest.fixture(scope="session")
def postgres_server() -> DbServer:
    return _server("postgres")


@pytest.fixture(scope="session")
def mysql_server() -> DbServer:
    return _server("mysql")


@pytest.fixture(scope="session")
def mariadb_server() -> DbServer:
    return _server("mariadb")
