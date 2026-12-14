"""Proxy headers survive waitress itself (issue #1), not just the Flask test client."""

from __future__ import annotations

import ipaddress
import threading
import urllib.request

import pytest

waitress_server = pytest.importorskip("waitress.server")

from backup_ledger.server.app import create_app  # noqa: E402
from backup_ledger.server.cli import WAITRESS_OPTIONS  # noqa: E402

from .conftest import make_settings  # noqa: E402


def _serve(app):
    server = waitress_server.create_server(app, host="127.0.0.1", port=0, **WAITRESS_OPTIONS)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.effective_port}"


def _get_forwarded(url: str) -> tuple[str, str | None]:
    """GET as if through a proxy; return the body and the HSTS header."""
    headers = {"X-Forwarded-For": "192.0.2.10", "X-Forwarded-Proto": "https"}
    req = urllib.request.Request(url, headers=headers)  # noqa: S310 - local http test server
    with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
        return resp.read().decode(), resp.headers.get("Strict-Transport-Security")


def _middleware_view(tmp_path, trusted):
    """The real create_app, plus an echo view of what the app saw after the middleware."""
    settings = make_settings(tmp_path, trusted_proxies=trusted)
    app = create_app(settings)
    from flask import request

    @app.get("/_test/peer")
    def _peer():  # pragma: no cover - exercised over HTTP
        return f"{request.remote_addr} {request.scheme}"

    return app


def test_trusted_proxy_headers_reach_app_through_waitress(tmp_path):
    app = _middleware_view(tmp_path, [ipaddress.ip_network("127.0.0.0/8")])
    server, base = _serve(app)
    try:
        body, hsts = _get_forwarded(base + "/_test/peer")
        assert body == "192.0.2.10 https"
        assert hsts is not None
    finally:
        server.close()


def test_untrusted_peer_headers_still_ignored_through_waitress(tmp_path):
    app = _middleware_view(tmp_path, [ipaddress.ip_network("10.0.0.0/8")])
    server, base = _serve(app)
    try:
        body, hsts = _get_forwarded(base + "/_test/peer")
        assert body == "127.0.0.1 http"
        assert hsts is None
    finally:
        server.close()
