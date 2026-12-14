"""Flask app factory (design §6)."""

from __future__ import annotations

import ipaddress
import logging
from typing import Any

from flask import Flask, g, request
from sqlalchemy.orm import Session

from backup_ledger.common.report_schema import API_REVISION_MAX
from backup_ledger.server import bootstrap, db
from backup_ledger.server.config import Settings
from backup_ledger.server.passwords import Hasher

log = logging.getLogger(__name__)

MAX_REQUEST_BYTES = 256 * 1024
API_REVISION_HEADER = "X-Backup-Ledger-API-Revision"
CSP = "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"


class TrustedProxyMiddleware:
    """Take the client IP and scheme from ``X-Forwarded-*`` only from trusted proxies.

    The peer must be in ``BL_TRUSTED_PROXIES``; then ``X-Forwarded-For`` is walked from
    the right, skipping trusted hops, and the first untrusted address is the client.
    A spoofed header from an untrusted peer is ignored.
    """

    def __init__(self, wsgi_app: Any, networks: list[Any]) -> None:
        self.wsgi_app = wsgi_app
        self.networks = networks

    def _trusted(self, addr: str | None) -> bool:
        if not addr or not self.networks:
            return False
        try:
            ip = ipaddress.ip_address(addr.strip())
        except ValueError:
            return False
        return any(ip in net for net in self.networks)

    def __call__(self, environ: dict[str, Any], start_response: Any) -> Any:
        peer = environ.get("REMOTE_ADDR")
        if self._trusted(peer):
            hops = [h.strip() for h in environ.get("HTTP_X_FORWARDED_FOR", "").split(",")]
            hops = [h for h in hops if h]
            client = peer
            for hop in reversed(hops):
                client = hop
                if not self._trusted(hop):
                    break
            try:
                environ["REMOTE_ADDR"] = str(ipaddress.ip_address(client))
            except ValueError:
                pass
            proto = environ.get("HTTP_X_FORWARDED_PROTO", "").split(",")[0].strip().lower()
            if proto in ("http", "https"):
                environ["wsgi.url_scheme"] = proto
        return self.wsgi_app(environ, start_response)


def get_db() -> Session:
    if "db" not in g:
        from flask import current_app

        g.db = current_app.extensions["bl_sessionmaker"]()
    return g.db


def create_app(settings: Settings, *, migrate: bool = True) -> Flask:
    app = Flask(__name__)
    app.config.update(
        MAX_CONTENT_LENGTH=MAX_REQUEST_BYTES,
        MAX_FORM_MEMORY_SIZE=MAX_REQUEST_BYTES,
        SESSION_COOKIE_NAME="__Host-bl_unused",  # Flask's own session is not used
        TEMPLATES_AUTO_RELOAD=False,
    )
    if settings.insecure_cookies:
        log.warning(
            "BL_INSECURE_COOKIES is set: session cookies are sent over plain HTTP. "
            "Use this for local development only."
        )
    if not settings.base_url:
        log.warning("BL_BASE_URL is not set: Origin checks compare against the request's own host")
    engine = db.make_engine(settings.db_url)
    if migrate:
        db.upgrade(engine)
    sessionmaker = db.make_session_factory(engine)
    hasher = Hasher(settings.argon2)
    app.extensions["bl_settings"] = settings
    app.extensions["bl_engine"] = engine
    app.extensions["bl_sessionmaker"] = sessionmaker
    app.extensions["bl_hasher"] = hasher

    with sessionmaker() as session:
        bootstrap.ensure_bootstrap(session, hasher, settings)
        session.commit()

    from backup_ledger.server.api import bp as api_bp
    from backup_ledger.server.health import bp as health_bp
    from backup_ledger.server.ui import bp as ui_bp

    app.register_blueprint(api_bp)
    app.register_blueprint(health_bp)
    app.register_blueprint(ui_bp)

    @app.teardown_appcontext
    def _close_db(_exc: BaseException | None) -> None:
        session = g.pop("db", None)
        if session is not None:
            session.close()

    @app.after_request
    def _headers(response: Any) -> Any:
        response.headers[API_REVISION_HEADER] = str(API_REVISION_MAX)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Frame-Options"] = "DENY"
        if request.is_secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        return response

    app.wsgi_app = TrustedProxyMiddleware(app.wsgi_app, settings.trusted_proxies)  # type: ignore[method-assign]
    return app
