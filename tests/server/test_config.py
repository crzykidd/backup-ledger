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


LIFECYCLE = """
buckets:
  - name: backups-example-frequent
    endpoint: https://s3.example.com
    key_id_env: BL_LIST_FREQUENT_KEY_ID
    key_env: BL_LIST_FREQUENT_KEY
    lifecycle_hide_after: 3d
  - name: backups-example-daily
    endpoint: https://s3.example.com
    key_id_env: BL_LIST_DAILY_KEY_ID
    key_env: BL_LIST_DAILY_KEY
    lifecycle_hide_after: 30d
    lifecycle_slack: 3d
  - name: backups-example-weekly
    endpoint: https://s3.example.com
    key_id_env: BL_LIST_WEEKLY_KEY_ID
    key_env: BL_LIST_WEEKLY_KEY
jobs:
  forgejo:
    lifecycle_hide_after:
      daily: 60d
"""


def test_lifecycle_hide_after_per_bucket_and_job():
    cfg = parse_server_config(LIFECYCLE)
    day = 86400
    assert cfg.buckets[0].lifecycle_hide_after == 3 * day
    assert cfg.buckets[0].lifecycle_slack == 2 * day  # default
    assert cfg.lifecycle_for("sonarr", "frequent", "backups-example-frequent") == (3 * day, 2 * day)
    assert cfg.lifecycle_for("sonarr", "daily", "backups-example-daily") == (30 * day, 3 * day)
    # the job's per-prefix override wins over the bucket; the slack stays the bucket's
    assert cfg.lifecycle_for("forgejo", "daily", "backups-example-daily") == (60 * day, 3 * day)
    # unset: every marker stays a finding
    assert cfg.lifecycle_for("sonarr", "weekly", "backups-example-weekly") is None
    assert cfg.warnings() == []


def test_lifecycle_hide_after_unset_by_default():
    cfg = parse_server_config(FULL)
    assert cfg.buckets[0].lifecycle_hide_after is None
    assert cfg.lifecycle_for("forgejo-db", "daily", "backups-example-daily") is None


@pytest.mark.parametrize(
    "snippet, match",
    [
        ("    lifecycle_hide_after: 12h\n", "whole days"),
        ("    lifecycle_hide_after: soon\n", "expected a duration"),
        ("    lifecycle_slack: -1\n", "negative"),
    ],
)
def test_lifecycle_bad_bucket_values(snippet, match):
    text = FULL.replace(
        "    key_env: BL_LIST_DAILY_KEY\n", "    key_env: BL_LIST_DAILY_KEY\n" + snippet
    )
    with pytest.raises(ConfigError, match=match):
        parse_server_config(text)


def test_lifecycle_job_override_unknown_tier():
    text = FULL.replace(
        "    grace: 15m\n", "    grace: 15m\n    lifecycle_hide_after:\n      hourly: 3d\n"
    )
    with pytest.raises(ConfigError, match="unknown tier"):
        parse_server_config(text)


def test_lifecycle_at_or_below_the_upload_age_cap_warns(tmp_path, caplog):
    text = FULL.replace(
        "    key_env: BL_LIST_DAILY_KEY\n",
        "    key_env: BL_LIST_DAILY_KEY\n    lifecycle_hide_after: 2d\n",
    )
    cfg = parse_server_config(text)
    (warning,) = cfg.warnings()
    assert "buckets[backups-example-daily]" in warning and "max_upload_age_limit (2d)" in warning
    path = tmp_path / "server.yml"
    path.write_text(text)
    with caplog.at_level("WARNING", logger="backup_ledger.server.config"):
        Settings.from_env({"BL_SERVER_CONFIG": str(path), "BL_DATA_DIR": str(tmp_path)})
    assert any("lifecycle_hide_after (2d)" in r.message for r in caplog.records)


def test_size_anomaly_factor_default_override_and_off():
    cfg = parse_server_config(
        "jobs:\n  a:\n    size_anomaly_factor: 5\n  b:\n    size_anomaly_factor: off\n"
        "  c:\n    grace: 15m\n"
    )
    assert cfg.defaults.size_anomaly_factor == 3
    assert cfg.size_anomaly_factor_for("a") == 5
    assert cfg.size_anomaly_factor_for("b") is None
    assert cfg.size_anomaly_factor_for("c") == 3
    assert cfg.size_anomaly_factor_for("unknown") == 3
    off = parse_server_config("defaults:\n  size_anomaly_factor: 'off'\n")
    assert off.size_anomaly_factor_for("a") is None


@pytest.mark.parametrize(
    ("value", "match"),
    [("1", "above 1"), ("0", "above 1"), ("-2", "above 1"), ("on", "or off"), ("big", "or off")],
)
def test_size_anomaly_factor_bad_values(value, match):
    with pytest.raises(ConfigError, match=match):
        parse_server_config(f"jobs:\n  a:\n    size_anomaly_factor: {value}\n")
