"""Local accounts: users, roles, sessions and login rate limiting.

Framework-free (takes a SQLAlchemy session), so the CLI and the web UI share it.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from backup_ledger.common.version import get_version
from backup_ledger.server import audit
from backup_ledger.server.models import LoginAttempt, User, UserSession, utcnow
from backup_ledger.server.passwords import Hasher, policy_problems

ROLES = ("admin", "viewer")
_USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

SESSION_IDLE = timedelta(hours=12)
SESSION_ABSOLUTE = timedelta(days=7)
SESSION_TOUCH_EVERY = timedelta(minutes=1)

FAIL_WINDOW = timedelta(minutes=15)
FAIL_LIMIT = 5
LOCK_BASE = timedelta(minutes=15)
LOCK_MAX = timedelta(hours=24)
LOCKOUT_DECAY = timedelta(hours=24)


class AccountError(Exception):
    """A user-facing problem (one or more sentences)."""

    def __init__(self, problems: list[str] | str) -> None:
        self.problems = [problems] if isinstance(problems, str) else list(problems)
        super().__init__(" ".join(self.problems))


# --- users ----------------------------------------------------------------------------


def normalize_username(name: str) -> str:
    return unicodedata.normalize("NFKC", name).strip().lower()


def check_username(name: str) -> str:
    norm = normalize_username(name)
    if not _USERNAME_RE.match(norm):
        raise AccountError(
            "Usernames use lowercase letters, digits, '.', '_' and '-' (up to 64), "
            "starting with a letter or digit."
        )
    return norm


def user_count(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(User)) or 0


def get_user(db: Session, name: str) -> User | None:
    return db.scalar(select(User).where(User.username == normalize_username(name)))


def active_admin_count(db: Session) -> int:
    return (
        db.scalar(
            select(func.count())
            .select_from(User)
            .where(User.role == "admin", User.disabled.is_(False))
        )
        or 0
    )


def check_password(password: str, confirm: str | None, username: str) -> None:
    problems = []
    if confirm is not None and password != confirm:
        problems.append("The passwords don't match.")
    problems += policy_problems(password, username)
    if problems:
        raise AccountError(problems)


def create_user(
    db: Session,
    hasher: Hasher,
    username: str,
    password: str,
    *,
    role: str,
    actor: str,
    ip: str | None = None,
    confirm: str | None = None,
    must_change_password: bool = False,
    action: str = "user.created",
) -> User:
    name = check_username(username)
    if role not in ROLES:
        raise AccountError(f"Unknown role {role!r}.")
    if get_user(db, name) is not None:
        raise AccountError("That username is taken.")
    check_password(password, confirm, name)
    now = utcnow()
    user = User(
        username=name,
        password_hash=hasher.hash(password),
        role=role,
        disabled=False,
        must_change_password=must_change_password,
        created_at=now,
        password_changed_at=now,
        last_seen_version=get_version(),  # a new account has no "what's new" to catch up on
    )
    db.add(user)
    db.flush()
    audit.record(db, action, actor=actor, ip=ip, target=name, detail=f"role={role}")
    return user


def _protect_last_admin(db: Session, user: User) -> None:
    if user.role == "admin" and not user.disabled and active_admin_count(db) <= 1:
        raise AccountError("This is the last active admin; add another admin first.")


def set_password(
    db: Session,
    hasher: Hasher,
    user: User,
    password: str,
    *,
    actor: str,
    ip: str | None = None,
    confirm: str | None = None,
    action: str = "user.password_changed",
) -> None:
    check_password(password, confirm, user.username)
    user.password_hash = hasher.hash(password)
    user.password_changed_at = utcnow()
    user.must_change_password = False
    revoke_sessions(db, user)
    clear_attempts(db, "user", user.username)
    audit.record(db, action, actor=actor, ip=ip, target=user.username)


def set_role(db: Session, user: User, role: str, *, actor: str, ip: str | None = None) -> None:
    if role not in ROLES:
        raise AccountError(f"Unknown role {role!r}.")
    if role == user.role:
        return
    if role != "admin":
        _protect_last_admin(db, user)
    user.role = role
    revoke_sessions(db, user)  # privilege change: the user logs in again
    audit.record(db, "user.role_changed", actor=actor, ip=ip, target=user.username, detail=role)


def set_disabled(
    db: Session, user: User, disabled: bool, *, actor: str, ip: str | None = None
) -> None:
    if disabled == user.disabled:
        return
    if disabled:
        _protect_last_admin(db, user)
        revoke_sessions(db, user)
    user.disabled = disabled
    audit.record(
        db,
        "user.disabled" if disabled else "user.enabled",
        actor=actor,
        ip=ip,
        target=user.username,
    )


def force_password_change(db: Session, user: User, *, actor: str, ip: str | None = None) -> None:
    user.must_change_password = True
    revoke_sessions(db, user)
    audit.record(db, "user.force_password_change", actor=actor, ip=ip, target=user.username)


def delete_user(db: Session, user: User, *, actor: str, ip: str | None = None) -> None:
    _protect_last_admin(db, user)
    name = user.username
    db.delete(user)
    audit.record(db, "user.deleted", actor=actor, ip=ip, target=name)


# --- sessions -------------------------------------------------------------------------


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass
class NewSession:
    cookie_value: str  # the only copy of the session ID; goes to the browser
    session: UserSession


def create_session(db: Session, user: User, ip: str | None) -> NewSession:
    sid = secrets.token_urlsafe(32)
    now = utcnow()
    row = UserSession(
        id_sha256=_sha256(sid),
        user_id=user.id,
        csrf_token=secrets.token_urlsafe(32),
        created_at=now,
        last_seen_at=now,
        ip=ip,
    )
    db.add(row)
    db.flush()
    return NewSession(cookie_value=sid, session=row)


def load_session(
    db: Session, cookie_value: str | None, now: datetime | None = None
) -> UserSession | None:
    """The live session for a cookie value; expired or orphaned sessions are deleted."""
    if not cookie_value or len(cookie_value) > 128:
        return None
    now = now or utcnow()
    row = db.scalar(select(UserSession).where(UserSession.id_sha256 == _sha256(cookie_value)))
    if row is None:
        return None
    user = row.user
    expired = (
        now - row.last_seen_at > SESSION_IDLE
        or now - row.created_at > SESSION_ABSOLUTE
        or user is None
        or user.disabled
    )
    if expired:
        db.delete(row)
        return None
    if now - row.last_seen_at > SESSION_TOUCH_EVERY:
        row.last_seen_at = now
    return row


def end_session(db: Session, row: UserSession) -> None:
    db.delete(row)


def revoke_sessions(db: Session, user: User) -> int:
    result = db.execute(delete(UserSession).where(UserSession.user_id == user.id))
    return result.rowcount or 0


# --- login rate limiting --------------------------------------------------------------


def _attempt(db: Session, kind: str, key: str) -> LoginAttempt | None:
    return db.scalar(select(LoginAttempt).where(LoginAttempt.kind == kind, LoginAttempt.key == key))


def locked_until(db: Session, kind: str, key: str, now: datetime) -> datetime | None:
    row = _attempt(db, kind, key)
    if row is not None and row.locked_until is not None and row.locked_until > now:
        return row.locked_until
    return None


def lock_duration(lockouts: int) -> timedelta:
    return min(LOCK_BASE * (2 ** max(lockouts - 1, 0)), LOCK_MAX)


def register_failure(db: Session, kind: str, key: str, now: datetime) -> datetime | None:
    """Count a failure; returns the new lock end if this failure triggered a lockout."""
    row = _attempt(db, kind, key)
    if row is None:
        row = LoginAttempt(kind=kind, key=key, failures=0, lockouts=0)
        db.add(row)
    # Lockouts double only while failures keep coming; a quiet day (after any lock
    # ended) starts the ladder again.
    marks = [t for t in (row.last_failure_at, row.locked_until) if t is not None]
    if marks and now - max(marks) > LOCKOUT_DECAY:
        row.lockouts = 0
    if row.window_started_at is None or now - row.window_started_at > FAIL_WINDOW:
        row.window_started_at = now
        row.failures = 0
    row.failures += 1
    row.last_failure_at = now
    if row.failures >= FAIL_LIMIT:
        row.lockouts += 1
        row.locked_until = now + lock_duration(row.lockouts)
        row.failures = 0
        row.window_started_at = None
        return row.locked_until
    return None


def clear_attempts(db: Session, kind: str, key: str, *, keep_lockouts: bool = False) -> None:
    row = _attempt(db, kind, key)
    if row is None:
        return
    row.failures = 0
    row.window_started_at = None
    if not keep_lockouts:
        row.lockouts = 0
        row.locked_until = None


def prune_attempts(db: Session, now: datetime) -> None:
    cutoff = now - 2 * LOCKOUT_DECAY
    db.execute(
        delete(LoginAttempt).where(
            LoginAttempt.last_failure_at < cutoff,
            (LoginAttempt.locked_until.is_(None)) | (LoginAttempt.locked_until < now),
        )
    )


class LoginLocked(Exception):
    pass


def authenticate(
    db: Session, hasher: Hasher, username: str, password: str, ip: str | None
) -> User | None:
    """Check credentials with rate limiting. Raises LoginLocked; None = bad credentials.

    Unknown users are verified against a dummy hash so timing doesn't reveal which
    usernames exist. Failures count against both the username and the client IP.
    """
    now = utcnow()
    name = normalize_username(username)[:128]
    ip_key = ip or "unknown"
    if locked_until(db, "user", name, now) or locked_until(db, "ip", ip_key, now):
        raise LoginLocked()
    user = get_user(db, name) if name else None
    if user is None or user.disabled:
        hasher.verify_dummy(password)
        ok = False
    else:
        ok = hasher.verify(user.password_hash, password)
    if ok and user is not None:
        clear_attempts(db, "user", name)
        clear_attempts(db, "ip", ip_key, keep_lockouts=True)
        if hasher.needs_rehash(user.password_hash):
            user.password_hash = hasher.hash(password)
        user.last_login_at = now
        audit.record(db, "login.success", actor=user.username, ip=ip, target=user.username)
        return user
    prune_attempts(db, now)
    audit.record(db, "login.failure", actor=name or "-", ip=ip, target=name or None)
    for kind, key in (("user", name), ("ip", ip_key)):
        until = register_failure(db, kind, key, now)
        if until is not None:
            audit.record(
                db,
                "login.lockout",
                actor="system",
                ip=ip,
                target=f"{kind}:{key}",
                detail=f"locked until {until.isoformat(timespec='seconds')}",
            )
    return None
