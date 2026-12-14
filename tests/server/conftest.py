"""Fixtures for the server tests: a fresh data dir, cheap Argon2, and a form helper."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("flask")

from backup_ledger.server.app import create_app  # noqa: E402
from backup_ledger.server.config import Argon2Params, ServerConfig, Settings  # noqa: E402

BASE = "https://backups.example.com"
ADMIN_PW = "correct-horse-battery-staple"
_CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = dict(
        data_dir=tmp_path,
        config_path=None,
        config=ServerConfig(),
        base_url=BASE,
        environ={},
        argon2=Argon2Params(time_cost=1, memory_cost=8, parallelism=1),
    )
    values.update(overrides)
    return Settings(**values)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path)


@pytest.fixture
def app(settings: Settings):
    app = create_app(settings)
    app.config["TESTING"] = True
    return app


@pytest.fixture
def client(app):
    return app.test_client()


def csrf_from(html: str) -> str:
    match = _CSRF_RE.search(html)
    assert match, "no csrf_token in page"
    return match.group(1)


def post_form(client, path: str, data: dict[str, str], *, page: str | None = None, **kw):
    """GET ``page`` (default ``path``) for a CSRF token, then POST same-origin."""
    resp = client.get(page or path, base_url=BASE)
    token = csrf_from(resp.get_data(as_text=True))
    payload = {"csrf_token": token, **data}
    headers = {"Origin": BASE, **kw.pop("headers", {})}
    return client.post(path, data=payload, headers=headers, base_url=BASE, **kw)


def do_setup(client, settings: Settings, username: str = "admin", password: str = ADMIN_PW):
    token = settings.setup_token_path.read_text().strip()
    return post_form(
        client,
        "/setup",
        {"setup_token": token, "username": username, "password": password, "confirm": password},
    )


@pytest.fixture
def admin_client(client, settings):
    resp = do_setup(client, settings)
    assert resp.status_code == 302
    return client


def login(client, username: str, password: str, **kw):
    return post_form(client, "/login", {"username": username, "password": password}, **kw)
