import copy
from pathlib import Path
from typing import Any

import pytest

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
