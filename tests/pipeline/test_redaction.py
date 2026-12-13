from types import SimpleNamespace

from backup_ledger.common.redaction import MAX_ERROR_BYTES, redact, redact_error, secret_values
from tests.pipeline.conftest import make_config, make_environ


def test_literal_secret_values_are_masked():
    assert (
        redact("login failed for hunter2hunter2", ["hunter2hunter2"])
        == "login failed for [REDACTED]"
    )
    # Longer values win over their prefixes.
    assert redact("a=abcdefgh", ["abcd", "abcdefgh"]) == "a=[REDACTED]"
    # Very short values would mangle text, so they are skipped.
    assert redact("x1 y", ["x1"]) == "x1 y"


def test_url_userinfo():
    out = redact("connect postgres://admin:pw0rd@db.example.com:5432/x failed", [])
    assert "admin" not in out and "pw0rd" not in out
    assert "postgres://[REDACTED]@db.example.com:5432/x" in out
    assert "https://[REDACTED]@h/" in redact("https://tok@h/", [])


def test_authorization_and_bearer():
    assert "abc.def" not in redact("Authorization: Bearer abc.def", [])
    assert "abc.def" not in redact("authorization=Basic abc.def", [])
    assert "abc.def" not in redact("sent header Bearer abc.def to server", [])
    assert redact("Authorization: Bearer abc", []) == "Authorization: [REDACTED]"


def test_age_secret_key():
    out = redact("oops AGE-SECRET-KEY-1QQQQQQQQQQQQQQQQQQQ leaked", [])
    assert "AGE-SECRET-KEY" not in out


def test_pem_block_even_when_truncated():
    pem = "-----BEGIN PRIVATE KEY-----\nMIIabc\ndef\n-----END PRIVATE KEY-----"
    assert redact(f"x {pem} y", []) == "x [REDACTED] y"
    assert "MIIabc" not in redact("x -----BEGIN RSA PRIVATE KEY-----\nMIIabc", [])


def test_key_value_pairs():
    for text in ("PASSWORD=hunter2", "api_token: s3cr3t", "AWS_SECRET_ACCESS_KEY=zzz", 'pwd="a b"'):
        out = redact(f"before {text} after", [])
        assert (
            "hunter2" not in out and "s3cr3t" not in out and "zzz" not in out and "a b" not in out
        )
        assert out.startswith("before ") and "[REDACTED]" in out
    assert redact("host=db user=bob", []) == "host=db user=bob"


def test_error_cap():
    out = redact_error("é" * 5000, [])
    assert len(out.encode()) <= MAX_ERROR_BYTES and out.endswith("...")


def test_secret_values_from_config(tmp_path):
    cfg = make_config(tmp_path)
    environ = make_environ()
    values = secret_values(cfg, environ)
    assert environ["BL_DAILY_KEY"] in values and environ["BL_WEEKLY_KEY_ID"] in values
    assert environ["PATH"] not in values
    assert isinstance(
        secret_values(
            SimpleNamespace(
                destination=cfg.destination,
                report=None,
                sources=[SimpleNamespace(password_env="PGPW", env=None)],
            ),
            {"PGPW": "pgpassword"},
        ),
        list,
    )
    assert "pgpassword" in secret_values(
        SimpleNamespace(
            destination=cfg.destination,
            report=None,
            sources=[SimpleNamespace(password_env="PGPW", env=None)],
        ),
        {"PGPW": "pgpassword"},
    )
