import pytest

from backup_ledger.common.errors import ConfigError
from backup_ledger.server.config import Settings, parse_server_config

FULL = """
buckets:
  - name: backups-example-daily
    endpoint: https://s3.example.com
    region: us-example-1
    key_id_env: BL_LIST_DAILY_KEY_ID
    key_env: BL_LIST_DAILY_KEY
defaults:
  max_upload_age_limit: 48h
  overlap_alert_after: 3
history:
  unchanged_days: 90
  keep_days: 730
jobs:
  forgejo-db:
    grace: 15m
  sonarr:
    schedule_override: "0 4 * * *"
    enabled: true
alerts:
  - type: ntfy
    url: https://ntfy.example.com/backups
    token_env: BL_NTFY_TOKEN
  - type: webhook
    url: https://hooks.example.com/backup-ledger
    secret_env: BL_WEBHOOK_SECRET
health:
  token_env: BL_HEALTH_TOKEN
"""


def test_full_example_parses():
    cfg = parse_server_config(FULL)
    assert cfg.jobs["forgejo-db"].grace == 900
    assert cfg.defaults.max_upload_age_limit == 48 * 3600
    assert [a.type for a in cfg.alerts] == ["ntfy", "webhook"]


def test_token_hash_in_config_is_explained():
    with pytest.raises(ConfigError, match="token new --job forgejo"):
        parse_server_config("jobs:\n  forgejo:\n    token_sha256: abc\n")


def test_env_fields_take_names_only():
    with pytest.raises(ConfigError, match="name"):
        parse_server_config(
            "buckets:\n  - name: b\n    endpoint: https://s3.example.com\n"
            "    key_id_env: K\n    key_env: 'abc/def+ghi='\n"
        )


def test_age_identity_refused(tmp_path):
    marker = "AGE-SECRET" + "-KEY-1QQQ"
    path = tmp_path / "server.yml"
    path.write_text(f"# {marker}\n")
    with pytest.raises(ConfigError, match="age identity"):
        Settings.from_env({"BL_SERVER_CONFIG": str(path), "BL_DATA_DIR": str(tmp_path)})
    with pytest.raises(ConfigError, match="SOME_VAR"):
        Settings.from_env({"BL_DATA_DIR": str(tmp_path), "SOME_VAR": marker})


def test_env_settings(tmp_path):
    s = Settings.from_env(
        {
            "BL_DATA_DIR": str(tmp_path),
            "BL_TRUSTED_PROXIES": "10.0.0.0/8, 192.0.2.1",
            "BL_BASE_URL": "https://backups.example.com/",
            "BL_INSECURE_COOKIES": "true",
        }
    )
    assert s.base_url == "https://backups.example.com"
    assert s.base_origin == "https://backups.example.com"
    assert len(s.trusted_proxies) == 2
    assert s.insecure_cookies is True
    assert s.config_path is None  # default path absent: optional
    assert s.db_path == tmp_path / "backup-ledger.db"


def test_bad_env_settings(tmp_path):
    with pytest.raises(ConfigError) as exc:
        Settings.from_env(
            {"BL_DATA_DIR": str(tmp_path), "BL_TRUSTED_PROXIES": "nope", "BL_BASE_URL": "ftp://x"}
        )
    assert len(exc.value.errors) == 2
    with pytest.raises(ConfigError, match="does not exist"):
        Settings.from_env({"BL_SERVER_CONFIG": str(tmp_path / "missing.yml")})


def test_example_server_config_parses():
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "examples" / "server" / "server.yml"
    parse_server_config(path.read_text())
