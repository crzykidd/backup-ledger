import pytest
import yaml

from backup_ledger.common.config import AgentConfig
from backup_ledger.common.errors import ConfigError
from backup_ledger.common.loader import (
    AGE_IDENTITY_MARKER,
    apply_env_overrides,
    dump_config,
    load_config,
    load_config_text,
)

SECRET = AGE_IDENTITY_MARKER + "1" * 58


def load(raw, env=None, **kwargs):
    return load_config_text(yaml.safe_dump(raw), environ=env or {}, **kwargs)


def errors_of(raw, env=None):
    with pytest.raises(ConfigError) as info:
        load(raw, env)
    return info.value.errors


def test_valid_config_parses(cfg):
    config = load(cfg)
    assert isinstance(config, AgentConfig)
    assert config.job == "forgejo"
    assert config.upload.skip_unchanged is True
    assert config.upload.max_upload_age == 86400
    assert config.destination.checksum == "md5"
    assert config.destination.multipart_part_size == 64 * 1024**2
    assert config.local.keep == 3
    assert config.health.max_age == "auto"
    assert config.report is None


def test_one_shot_needs_no_schedule(cfg):
    del cfg["schedule"]
    assert load(cfg).schedule is None


@pytest.mark.parametrize("job", ["Forgejo", "my_job", "-job", "job name", ""])
def test_job_slug_rejected(cfg, job):
    cfg["job"] = job
    assert any(e.startswith("job:") for e in errors_of(cfg))


@pytest.mark.parametrize("schedule", ["every day", "61 * * * *", "* * * *", "0 0 0 * * *"])
def test_bad_cron_rejected(cfg, schedule):
    cfg["schedule"] = schedule
    assert any(e.startswith("schedule:") for e in errors_of(cfg))


# --- secret rules ------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    ["abc/def+ghi=", "K000aBcDeFgHiJkLmNoPqRsT", "lower_case", "x" * 65, "has space", "9LEADING"],
)
def test_env_fields_reject_values(cfg, value):
    cfg["destination"]["tiers"]["daily"]["key_env"] = value
    errors = errors_of(cfg)
    assert any("name* of an environment variable" in e for e in errors)
    assert any("destination.tiers.daily.key_env" in e for e in errors)


def test_env_field_error_does_not_echo_the_value(cfg):
    cfg["destination"]["tiers"]["daily"]["key_env"] = "sup3r/secret+value="
    assert all("sup3r" not in e for e in errors_of(cfg))


def test_env_name_rule_applies_to_password_and_report_and_command(cfg):
    cfg["sources"][0]["password_env"] = "hunter2"
    cfg["report"] = {"url": "https://x.example.com", "token_env": "tok/en"}
    cfg["sources"].append({"name": "x", "type": "command", "run": "/s.sh", "env": ["a=b"]})
    errors = errors_of(cfg)
    assert sum("name* of an environment variable" in e for e in errors) == 3


def test_age_identity_in_file_is_refused_without_echoing_it(cfg):
    text = yaml.safe_dump(cfg) + f"# oops {SECRET}\n"
    with pytest.raises(ConfigError) as info:
        load_config_text(text, source="agent.yml", environ={})
    message = " ".join(info.value.errors)
    assert "agent.yml line" in message
    assert SECRET not in message
    assert "1111" not in message


def test_age_identity_in_env_is_refused_without_echoing_it(cfg):
    with pytest.raises(ConfigError) as info:
        load(cfg, env={"SOME_VAR": f"prefix {SECRET}"})
    message = " ".join(info.value.errors)
    assert "SOME_VAR" in message
    assert SECRET not in message
    assert "1111" not in message


def test_age_identity_in_recipients_file_is_refused(cfg, tmp_path):
    key_file = tmp_path / "recipients.txt"
    key_file.write_text(SECRET + "\n")
    cfg["encryption"] = {"recipients_file": str(key_file)}
    with pytest.raises(ConfigError) as info:
        load(cfg)
    assert SECRET not in " ".join(info.value.errors)


def test_recipients_must_be_public_keys(cfg):
    cfg["encryption"]["recipients"] = ["not-a-key"]
    assert any(e.startswith("encryption.recipients:") for e in errors_of(cfg))


def test_ssh_recipient_accepted(cfg):
    cfg["encryption"]["recipients"] = ["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIexample user@host"]
    load(cfg)


def test_recipients_required(cfg):
    cfg["encryption"] = {}
    assert any("recipients" in e for e in errors_of(cfg))


def test_recipients_file_alone_is_enough(cfg):
    cfg["encryption"] = {"recipients_file": "/config/recipients.txt"}
    load(cfg)


def test_http_report_url_warns(cfg):
    cfg["report"] = {"url": "http://192.0.2.10:8080", "token_env": "BL_REPORT_TOKEN"}
    config = load(cfg)
    assert any("https" in w for w in config.warnings)


def test_https_report_url_has_no_warning(cfg):
    cfg["report"] = {"url": "https://x.example.com", "token_env": "BL_REPORT_TOKEN"}
    assert load(cfg).warnings == []


def test_command_env_may_not_list_agent_credentials(cfg):
    cfg["sources"].append(
        {"name": "cmd", "type": "command", "run": "/s.sh", "env": ["BL_DAILY_KEY", "APP_KEY"]}
    )
    errors = errors_of(cfg)
    assert any("BL_DAILY_KEY" in e and "credential" in e for e in errors)


def test_command_env_may_not_set_reserved_names(cfg):
    cfg["sources"].append({"name": "cmd", "type": "command", "run": "/s", "env": ["BL_JOB"]})
    assert any("set by the agent" in e for e in errors_of(cfg))


# --- jitter, upload, schedule --------------------------------------------------------


def test_default_jitter_nightly_is_ten_minutes(cfg):
    assert load(cfg).jitter == 600


def test_default_jitter_hourly_is_six_minutes(cfg):
    cfg["schedule"] = "0 * * * *"
    assert load(cfg).jitter == 360


def test_jitter_equal_or_above_interval_rejected(cfg):
    cfg["schedule"] = "0 * * * *"
    cfg["jitter"] = "1h"
    errors = errors_of(cfg)
    assert any("jitter" in e and "schedule interval" in e for e in errors)


def test_explicit_jitter_below_interval_ok(cfg):
    cfg["jitter"] = "5m"
    assert load(cfg).jitter == 300


def test_max_upload_age_raised_for_weekly_schedule(cfg):
    cfg["schedule"] = "0 4 * * 1"
    config = load(cfg)
    assert config.upload.max_upload_age == 7 * 86400
    assert any("raised" in w for w in config.warnings)


def test_max_upload_age_kept_for_nightly(cfg):
    cfg["upload"] = {"max_upload_age": "36h"}
    config = load(cfg)
    assert config.upload.max_upload_age == 36 * 3600
    assert config.warnings == []


# --- tiers and destination -----------------------------------------------------------


@pytest.mark.parametrize("missing", ["daily", "weekly"])
def test_daily_and_weekly_required(cfg, missing):
    del cfg["destination"]["tiers"][missing]
    errors = errors_of(cfg)
    assert f"destination.tiers.{missing}: required field is missing" in errors


def test_frequent_and_long_optional_and_accepted(cfg):
    for tier in ("frequent", "long"):
        cfg["destination"]["tiers"][tier] = {
            "bucket": f"backups-example-{tier}",
            "key_id_env": f"BL_{tier.upper()}_KEY_ID",
            "key_env": f"BL_{tier.upper()}_KEY",
        }
    assert list(load(cfg).destination.tiers.configured()) == [
        "frequent",
        "daily",
        "weekly",
        "long",
    ]


def test_unknown_tier_rejected(cfg):
    cfg["destination"]["tiers"]["monthly"] = cfg["destination"]["tiers"]["daily"]
    assert any("destination.tiers.monthly: unknown field" in e for e in errors_of(cfg))


def test_tiers_must_not_share_a_bucket(cfg):
    cfg["destination"]["tiers"]["weekly"]["bucket"] = "backups-example-daily"
    assert any("same bucket" in e for e in errors_of(cfg))


def test_checksum_values(cfg):
    cfg["destination"]["checksum"] = "sdk-default"
    assert load(cfg).destination.checksum == "sdk-default"
    cfg["destination"]["checksum"] = "crc32"
    assert any("destination.checksum" in e for e in errors_of(cfg))


def test_part_size_parsed_and_floored(cfg):
    cfg["destination"]["multipart_part_size"] = "16MiB"
    assert load(cfg).destination.multipart_part_size == 16 * 1024**2
    cfg["destination"]["multipart_part_size"] = "1MiB"
    assert any("at least 5MiB" in e for e in errors_of(cfg))


def test_health_max_age(cfg):
    cfg["health"] = {"max_age": "3h"}
    assert load(cfg).health.max_age == 10800
    cfg["health"] = {"max_age": "whenever"}
    assert any(e.startswith("health.max_age") for e in errors_of(cfg))


# --- sources: discriminated union ----------------------------------------------------


def test_unknown_source_type_is_readable(cfg):
    cfg["sources"][0]["type"] = "ftp"
    errors = errors_of(cfg)
    assert len(errors) == 1
    assert errors[0].startswith("sources.db:")
    assert "ftp" in errors[0] and "postgres" in errors[0]


def test_missing_source_type_is_readable(cfg):
    del cfg["sources"][1]["type"]
    errors = errors_of(cfg)
    assert errors == [
        "sources.data: 'type' is required; expected one of "
        "command, dir, files, mysql, postgres, sqlite"
    ]


def test_source_field_errors_name_the_source_and_field(cfg):
    del cfg["sources"][0]["host"]
    cfg["sources"][0]["pg_major"] = 12
    cfg["sources"][1]["bogus"] = 1
    errors = errors_of(cfg)
    assert "sources.db.host: required field is missing" in errors
    assert any(e.startswith("sources.db.pg_major:") for e in errors)
    assert "sources.data.bogus: unknown field" in errors


def test_duplicate_source_names_rejected(cfg):
    cfg["sources"][1]["name"] = "db"
    assert any("duplicate source name" in e and "db" in e for e in errors_of(cfg))


def test_source_name_must_be_a_safe_directory_name(cfg):
    cfg["sources"][1]["name"] = "../etc"
    assert any(e.startswith("sources.") and "directory" in e for e in errors_of(cfg))


def test_sources_required(cfg):
    cfg["sources"] = []
    assert errors_of(cfg)


def test_all_source_types_validate(cfg):
    cfg["sources"] = [
        {
            "name": "a",
            "type": "postgres",
            "host": "h",
            "database": "d",
            "user": "u",
            "password_env": "PW",
            "pg_major": "16",
            "format": "custom",
        },
        {
            "name": "b",
            "type": "mysql",
            "host": "h",
            "database": "d",
            "user": "u",
            "password_env": "PW",
            "flavor": "mariadb",
        },
        {"name": "c", "type": "sqlite", "path": "/x.db", "busy_timeout": "10s"},
        {"name": "d", "type": "files", "path": "/x", "exclude": ["a/**"]},
        {
            "name": "e",
            "type": "dir",
            "path": "/x",
            "include": "*.tar",
            "min_age": "5m",
            "select": "new_since_last",
        },
        {
            "name": "f",
            "type": "command",
            "run": "/s.sh",
            "timeout": "30m",
            "optional": True,
            "env": ["APP_API_KEY"],
            "restore_notes": "do things",
        },
    ]
    config = load(cfg)
    assert [s.type for s in config.sources] == [
        "postgres",
        "mysql",
        "sqlite",
        "files",
        "dir",
        "command",
    ]
    assert config.sources[4].min_age == 300
    assert config.sources[0].pg_major == 16


# --- env overrides -------------------------------------------------------------------


def test_top_level_env_overrides(cfg):
    config = load(
        cfg,
        env={
            "BL_JOB": "other-job",
            "BL_SCHEDULE": "0 5 * * *",
            "BL_LOG_LEVEL": "debug",
            "BL_REPORT_TOKEN": "ignored-this-is-a-secret-value",
        },
    )
    assert config.job == "other-job"
    assert config.schedule == "0 5 * * *"
    assert config.log.level == "debug"
    assert config.report is None


def test_report_url_override_with_token_env(cfg):
    cfg["report"] = {"url": "https://old.example.com", "token_env": "BL_REPORT_TOKEN"}
    config = load(cfg, env={"BL_REPORT_URL": "https://r.example.com"})
    assert config.report.url == "https://r.example.com"


def test_report_url_override_needs_a_token_env(cfg):
    errors = errors_of(cfg, env={"BL_REPORT_URL": "https://r.example.com"})
    assert any("report.token_env" in e for e in errors)


def test_nested_env_override_scheme(cfg):
    config = load(
        cfg,
        env={
            "BL_DESTINATION__TIERS__DAILY__BUCKET": "backups-example-other",
            "BL_LOCAL__KEEP": "5",
            "BL_UPLOAD__SKIP_UNCHANGED": "false",
        },
    )
    assert config.destination.tiers.daily.bucket == "backups-example-other"
    assert config.local.keep == 5
    assert config.upload.skip_unchanged is False


def test_override_errors_name_the_env_var(cfg):
    errors = errors_of(cfg, env={"BL_LOCAL__KEEP": "many"})
    assert any(e.startswith("local.keep:") and "BL_LOCAL__KEEP" in e for e in errors)


def test_lists_are_yaml_only():
    with pytest.raises(ConfigError) as info:
        apply_env_overrides({}, {"BL_SOURCES__0__NAME": "x"})
    assert "YAML" in info.value.errors[0]


def test_env_override_cannot_smuggle_a_secret_into_env_name_field(cfg):
    errors = errors_of(cfg, env={"BL_DESTINATION__TIERS__DAILY__KEY_ENV": "abc/def+ghi="})
    assert any("name* of an environment variable" in e for e in errors)


def test_unrelated_bl_env_vars_are_ignored(cfg):
    load(cfg, env={"BL_DAILY_KEY": "x", "BL_CONFIG": "/config/agent.yml"})


# --- file loading and show ----------------------------------------------------------


def test_missing_config_file():
    with pytest.raises(ConfigError) as info:
        load_config("/nonexistent/agent.yml", environ={})
    assert "not found" in info.value.errors[0]


def test_invalid_yaml(tmp_path):
    path = tmp_path / "agent.yml"
    path.write_text("job: [unclosed\n")
    with pytest.raises(ConfigError) as info:
        load_config(path, environ={})
    assert "not valid YAML" in info.value.errors[0]


def test_dump_round_trips_and_shows_only_env_names(cfg):
    config = load(cfg)
    text = dump_config(config)
    shown = yaml.safe_load(text)
    assert shown["destination"]["tiers"]["daily"]["key_env"] == "BL_DAILY_KEY"
    assert shown["upload"]["max_upload_age"] == "1d"
    assert shown["jitter"] == "10m"
    AgentConfig.model_validate(shown)
