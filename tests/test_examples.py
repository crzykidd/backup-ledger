from pathlib import Path

import pytest

from backup_ledger.common.errors import ConfigError
from backup_ledger.common.loader import load_config

from .conftest import EXAMPLES, RECIPES

CONFIGS = sorted(EXAMPLES.glob("**/agent.yml"))


def test_examples_exist():
    assert len(CONFIGS) >= 5


@pytest.mark.config_validation
@pytest.mark.parametrize("path", CONFIGS, ids=lambda p: str(p.relative_to(EXAMPLES)))
def test_example_config_validates(path: Path):
    try:
        # Env names only: no values needed, and the process environment is not used.
        load_config(path, environ={}, recipes_directory=RECIPES)
    except ConfigError as exc:
        pytest.fail("\n".join(exc.errors))


def test_examples_contain_no_secret_looking_values():
    for path in EXAMPLES.rglob("*"):
        if path.is_file():
            text = path.read_text()
            assert "AGE-SECRET" not in text, path
