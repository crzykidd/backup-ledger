"""The browser UI: first-run setup, login, accounts, jobs and report tokens.

Every state change is a POST carrying a CSRF token, from a page whose Origin (or
Referer) matches ``BL_BASE_URL``. The status pages (jobs, job and run detail, buckets,
alerts) are in ``ui_status`` and share this blueprint.
"""

from __future__ import annotations

import functools
import hmac
import secrets
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    g,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)
from sqlalchemy import select

from backup_ledger.common.version import get_build_channel, get_version
from backup_ledger.server import accounts, audit, bootstrap, buildinfo, hooks, tokens
from backup_ledger.server.app import get_db
from backup_ledger.server.models import Job, User, UserSession

bp = Blueprint("ui", __name__)

SESSION_COOKIE = "__Host-bl_session"
CSRF_COOKIE = "__Host-bl_csrf"
INSECURE_SESSION_COOKIE = "bl_session"
INSECURE_CSRF_COOKIE = "bl_csrf"
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# Reachable without a session (and while no user exists, only setup).
PUBLIC_ENDPOINTS = frozenset({"ui.setup", "ui.login"})


def _settings():
    return current_app.extensions["bl_settings"]


def _hasher():
    return current_app.extensions["bl_hasher"]


def cookie_names() -> tuple[str, str]:
    if _settings().insecure_cookies:
        return INSECURE_SESSION_COOKIE, INSECURE_CSRF_COOKIE
    return SESSION_COOKIE, CSRF_COOKIE


def client_ip() -> str | None:
    return request.remote_addr


def actor() -> str:
    user: User | None = g.get("user")
    return user.username if user else "-"


def _set_cookie(resp: Response, name: str, value: str, max_age: int | None = None) -> None:
    resp.set_cookie(
        name,
        value,
        max_age=max_age,
        path="/",
        secure=not _settings().insecure_cookies,
        httponly=True,
        samesite="Strict",
    )


def _clear_cookie(resp: Response, name: str) -> None:
    resp.delete_cookie(
        name,
        path="/",
        secure=not _settings().insecure_cookies,
        httponly=True,
        samesite="Strict",
    )


def start_session(resp: Response, user: User) -> None:
    """Issue a new session (rotating away any session the browser had)."""
    db = get_db()
    old: UserSession | None = g.get("session")
    if old is not None:
        accounts.end_session(db, old)
    new = accounts.create_session(db, user, client_ip())
    db.commit()
    session_cookie, csrf_cookie = cookie_names()
    _set_cookie(resp, session_cookie, new.cookie_value)
    _clear_cookie(resp, csrf_cookie)


# --- CSRF -----------------------------------------------------------------------------


def csrf_token() -> str:
    """The token to embed in forms: per session, or a pre-session double-submit token."""
    session: UserSession | None = g.get("session")
    if session is not None:
        return session.csrf_token
    if "pre_csrf" not in g:
        _, csrf_cookie = cookie_names()
        existing = request.cookies.get(csrf_cookie)
        g.pre_csrf = existing if existing and len(existing) <= 128 else secrets.token_urlsafe(32)
        g.set_pre_csrf = existing != g.pre_csrf
    return g.pre_csrf


def _expected_origin() -> str:
    base = _settings().base_origin
    if base:
        return base
    return f"{request.scheme}://{request.host}".lower()


def _origin_ok() -> bool:
    expected = _expected_origin()
    origin = request.headers.get("Origin")
    if origin:
        return origin.lower().rstrip("/") == expected
    referer = request.headers.get("Referer")
    if referer:
        parts = urlsplit(referer)
        return f"{parts.scheme}://{parts.netloc}".lower() == expected
    return False


def _csrf_ok() -> bool:
    presented = request.form.get("csrf_token", "")
    session: UserSession | None = g.get("session")
    if session is not None:
        expected = session.csrf_token
    else:
        _, csrf_cookie = cookie_names()
        expected = request.cookies.get(csrf_cookie, "")
    if not presented or not expected:
        return False
    return hmac.compare_digest(presented.encode(), expected.encode())


# --- request hooks --------------------------------------------------------------------


@bp.before_app_request
def _load_user() -> Any:
    if request.blueprint != "ui":
        return None
    db = get_db()
    if accounts.user_count(db) == 0:
        g.no_users = True
        if request.endpoint != "ui.setup":
            return redirect(url_for("ui.setup"))
    else:
        g.no_users = False
    session_cookie, _ = cookie_names()
    session = accounts.load_session(db, request.cookies.get(session_cookie))
    db.commit()
    g.session = session
    g.user = session.user if session else None
    if request.method in UNSAFE_METHODS:
        if not _origin_ok():
            abort(403, "cross-origin request refused")
        if not _csrf_ok():
            abort(403, "missing or invalid CSRF token")
    if g.user is None and request.endpoint not in PUBLIC_ENDPOINTS:
        return redirect(url_for("ui.login"))
    if (
        g.user is not None
        and g.user.must_change_password
        and request.endpoint not in ("ui.password", "ui.logout")
    ):
        return redirect(url_for("ui.password"))
    return None


@bp.after_app_request
def _pre_csrf_cookie(resp: Response) -> Response:
    if g.get("set_pre_csrf") and g.get("session") is None:
        _set_cookie(resp, cookie_names()[1], g.pre_csrf, max_age=3600)
    return resp


@bp.app_context_processor
def _template_globals() -> dict[str, Any]:
    user: User | None = g.get("user")
    notice = None
    # Not while a forced password change is pending (the dismiss POST would be redirected),
    # and not on a page rendered by a POST (the dismiss redirect is a GET; a token page
    # shown once must not be navigated away from).
    if user is not None and not user.must_change_password and request.method == "GET":
        notice = buildinfo.whats_new(user.last_seen_version)
    return {
        "csrf_token": csrf_token,
        "current_user": user,
        "build_badge": buildinfo.badge(authenticated=user is not None),
        "whats_new": notice,
    }


def admin_required(view: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(view)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        user: User | None = g.get("user")
        if user is None or not user.is_admin:
            abort(403, "admins only")
        return view(*args, **kwargs)

    return wrapper


def _page(template: str, status: int = 200, **ctx: Any) -> Response:
    return make_response(render_template(template, **ctx), status)


@bp.app_errorhandler(403)
def _forbidden(exc: Any) -> Any:
    if request.blueprint != "ui":
        return exc
    return _page("message.html", 403, title="Forbidden", message=exc.description)


# --- setup, login, logout, own password -----------------------------------------------


@bp.route("/setup", methods=["GET", "POST"])
def setup():
    if not g.get("no_users"):
        abort(404)
    settings = _settings()
    errors: list[str] = []
    username = ""
    if request.method == "POST":
        db = get_db()
        username = request.form.get("username", "")
        if not bootstrap.check_setup_token(
            settings.setup_token_path, request.form.get("setup_token", "")
        ):
            errors.append("The setup token is wrong.")
        else:
            try:
                user = accounts.create_user(
                    db,
                    _hasher(),
                    username,
                    request.form.get("password", ""),
                    confirm=request.form.get("confirm", ""),
                    role="admin",
                    actor="setup",
                    ip=client_ip(),
                    action="setup.admin_created",
                )
            except accounts.AccountError as exc:
                db.rollback()
                errors += exc.problems
            else:
                db.commit()
                bootstrap.remove_setup_token(settings.setup_token_path)
                resp = redirect(url_for("ui.jobs"))
                start_session(resp, user)
                return resp
    return _page(
        "setup.html",
        400 if errors else 200,
        errors=errors,
        username=username,
        token_path=str(settings.setup_token_path),
    )


@bp.route("/login", methods=["GET", "POST"])
def login():
    if g.get("user") is not None and request.method == "GET":
        return redirect(url_for("ui.jobs"))
    errors: list[str] = []
    username = ""
    if request.method == "POST":
        db = get_db()
        username = request.form.get("username", "")
        try:
            user = accounts.authenticate(
                db, _hasher(), username, request.form.get("password", ""), client_ip()
            )
        except accounts.LoginLocked:
            errors.append("Too many failed attempts. Try again later.")
            user = None
        db.commit()
        if user is not None:
            resp = redirect(url_for("ui.jobs"))
            start_session(resp, user)
            return resp
        if not errors:
            errors.append("Invalid username or password.")
    return _page("login.html", 401 if errors else 200, errors=errors, username=username)


@bp.post("/logout")
def logout():
    db = get_db()
    session: UserSession | None = g.get("session")
    if session is not None:
        audit.record(db, "logout", actor=actor(), ip=client_ip(), target=actor())
        accounts.end_session(db, session)
        db.commit()
    resp = redirect(url_for("ui.login"))
    _clear_cookie(resp, cookie_names()[0])
    return resp


@bp.get("/release-notes")
def release_notes_page():
    return _page("release_notes.html", page=buildinfo.notes_page())


def _same_site_path(target: str) -> str | None:
    """``target`` if it is a path on this site (``/jobs?x=1``), else None.

    Browsers drop tabs and newlines from URLs and read ``\\`` as ``/``, so a target
    with any control character or backslash is refused before it is parsed; what is
    left must have no scheme and no host and start with a single ``/``.
    """
    if not target or "\\" in target or any(ord(c) < 0x20 or ord(c) == 0x7F for c in target):
        return None
    parts = urlsplit(target)
    if parts.scheme or parts.netloc or not target.startswith("/") or target.startswith("//"):
        return None
    return target


@bp.post("/release-notes/seen")
def release_notes_seen():
    """ "Got it" on the upgrade notice. Only a release build records anything."""
    if get_build_channel() == "release":
        user: User = g.user
        user.last_seen_version = get_version()
        get_db().commit()
    return redirect(_same_site_path(request.form.get("next", "")) or url_for("ui.jobs"))


@bp.route("/account/password", methods=["GET", "POST"])
def password():
    errors: list[str] = []
    if request.method == "POST":
        db = get_db()
        user: User = g.user
        if not _hasher().verify(user.password_hash, request.form.get("current", "")):
            errors.append("The current password is wrong.")
        else:
            try:
                accounts.set_password(
                    db,
                    _hasher(),
                    user,
                    request.form.get("password", ""),
                    confirm=request.form.get("confirm", ""),
                    actor=user.username,
                    ip=client_ip(),
                )
            except accounts.AccountError as exc:
                db.rollback()
                errors += exc.problems
            else:
                db.commit()
                g.session = None  # revoked with the rest; issue a fresh one
                resp = redirect(url_for("ui.jobs"))
                start_session(resp, user)
                return resp
    return _page("password.html", 400 if errors else 200, errors=errors)


# --- jobs and tokens ------------------------------------------------------------------


def _job_or_404(slug: str) -> Job:
    job = get_db().scalar(select(Job).where(Job.slug == slug))
    if job is None:
        abort(404)
    return job


@bp.route("/jobs/new", methods=["GET", "POST"])
@admin_required
def job_new():
    errors: list[str] = []
    slug = ""
    if request.method == "POST":
        db = get_db()
        slug = request.form.get("slug", "").strip()
        try:
            job = tokens.create_job(db, slug, actor=actor(), ip=client_ip())
            token = tokens.mint(db, job, actor=actor(), ip=client_ip())
        except tokens.TokenError as exc:
            db.rollback()
            errors.append(str(exc))
        else:
            db.commit()
            return _page("token.html", 201, job=job, token=token, rotated=False)
    return _page("job_new.html", 400 if errors else 200, errors=errors, slug=slug)


@bp.post("/jobs/<slug>/rotate")
@admin_required
def job_rotate(slug: str):
    db = get_db()
    job = _job_or_404(slug)
    token = tokens.mint(db, job, actor=actor(), ip=client_ip())
    db.commit()
    return _page("token.html", job=job, token=token, rotated=True)


@bp.post("/jobs/<slug>/revoke")
@admin_required
def job_revoke(slug: str):
    db = get_db()
    job = _job_or_404(slug)
    tokens.revoke(db, job, actor=actor(), ip=client_ip())
    db.commit()
    return redirect(url_for("ui.jobs"))


@bp.post("/jobs/<slug>/enabled")
@admin_required
def job_enabled(slug: str):
    db = get_db()
    job = _job_or_404(slug)
    enable = request.form.get("enabled") == "1"
    if job.enabled != enable:
        job.enabled = enable
        audit.record(
            db,
            "job.enabled" if enable else "job.disabled",
            actor=actor(),
            ip=client_ip(),
            target=slug,
        )
        db.commit()
        hooks.request_verify(job.id)
    if request.form.get("from") == "detail":
        return redirect(url_for("ui.job_detail", slug=slug))
    return redirect(url_for("ui.jobs"))


@bp.route("/jobs/<slug>/delete", methods=["GET", "POST"])
@admin_required
def job_delete(slug: str):
    job = _job_or_404(slug)
    errors: list[str] = []
    if request.method == "POST":
        if request.form.get("confirm_slug", "") != job.slug:
            errors.append("Type the job name exactly to confirm.")
        else:
            db = get_db()
            db.delete(job)
            audit.record(db, "job.deleted", actor=actor(), ip=client_ip(), target=slug)
            db.commit()
            return redirect(url_for("ui.jobs"))
    return _page("job_delete.html", 400 if errors else 200, job=job, errors=errors)


# --- users ----------------------------------------------------------------------------


def _user_or_404(name: str) -> User:
    user = accounts.get_user(get_db(), name)
    if user is None:
        abort(404)
    return user


@bp.get("/users")
@admin_required
def users():
    rows = get_db().scalars(select(User).order_by(User.username)).all()
    return _page("users.html", users=rows, errors=[])


@bp.route("/users/new", methods=["GET", "POST"])
@admin_required
def user_new():
    errors: list[str] = []
    username = ""
    role = "viewer"
    if request.method == "POST":
        db = get_db()
        username = request.form.get("username", "")
        role = request.form.get("role", "viewer")
        try:
            accounts.create_user(
                db,
                _hasher(),
                username,
                request.form.get("password", ""),
                confirm=request.form.get("confirm", ""),
                role=role,
                actor=actor(),
                ip=client_ip(),
                must_change_password=True,
            )
        except accounts.AccountError as exc:
            db.rollback()
            errors += exc.problems
        else:
            db.commit()
            return redirect(url_for("ui.users"))
    return _page(
        "user_new.html", 400 if errors else 200, errors=errors, username=username, role=role
    )


@bp.post("/users/<name>/<action>")
@admin_required
def user_action(name: str, action: str):
    db = get_db()
    user = _user_or_404(name)
    me: User = g.user
    try:
        if action == "role":
            accounts.set_role(db, user, request.form.get("role", ""), actor=actor(), ip=client_ip())
        elif action == "disable":
            accounts.set_disabled(db, user, True, actor=actor(), ip=client_ip())
        elif action == "enable":
            accounts.set_disabled(db, user, False, actor=actor(), ip=client_ip())
        elif action == "force-password-change":
            accounts.force_password_change(db, user, actor=actor(), ip=client_ip())
        elif action == "revoke-sessions":
            accounts.revoke_sessions(db, user)
            audit.record(
                db, "user.sessions_revoked", actor=actor(), ip=client_ip(), target=user.username
            )
        elif action == "delete":
            accounts.delete_user(db, user, actor=actor(), ip=client_ip())
        else:
            abort(404)
    except accounts.AccountError as exc:
        db.rollback()
        rows = db.scalars(select(User).order_by(User.username)).all()
        return _page("users.html", 400, users=rows, errors=exc.problems)
    db.commit()
    if user.id == me.id:
        # Our own role, sessions or account changed: log in again.
        resp = redirect(url_for("ui.login"))
        _clear_cookie(resp, cookie_names()[0])
        return resp
    return redirect(url_for("ui.users"))


from backup_ledger.server import ui_status  # noqa: E402,F401  (registers the status pages)
