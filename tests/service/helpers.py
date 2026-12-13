import copy
from datetime import UTC, datetime

from backup_ledger.common.config import AgentConfig
from tests.conftest import base_config


def make_config(**overrides) -> AgentConfig:
    raw = copy.deepcopy(base_config())
    for key, value in overrides.items():
        raw[key] = value
    return AgentConfig.model_validate(raw)


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=UTC)
