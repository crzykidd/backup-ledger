"""Operator-facing configuration errors."""


class ConfigError(Exception):
    """One or more problems with the config, each a single sentence naming the field."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors))
