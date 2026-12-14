"""First-run setup: the one-time setup token, or an admin from env + a password file."""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
from pathlib import Path

from sqlalchemy.orm import Session

from backup_ledger.server import accounts
from backup_ledger.server.config import Settings
from backup_ledger.server.passwords import Hasher

log = logging.getLogger(__name__)


def write_setup_token(path: Path) -> None:
    """Write a fresh 256-bit token to ``path`` with mode 600. The token is never logged."""
    token = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (token + "\n").encode("ascii"))
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def check_setup_token(path: Path, presented: str) -> bool:
    try:
        expected = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return False
    if not expected or not presented:
        return False
    # Compare digests so the comparison length doesn't depend on the input.
    a = hashlib.sha256(expected.encode()).digest()
    b = hashlib.sha256(presented.strip().encode("utf-8", "replace")).digest()
    return hmac.compare_digest(a, b)


def remove_setup_token(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _bootstrap_from_env(db: Session, hasher: Hasher, settings: Settings) -> bool:
    if not settings.admin_user:
        return False
    if settings.admin_password_file is None:
        log.error("BL_ADMIN_USER is set but BL_ADMIN_PASSWORD_FILE is not; ignoring it")
        return False
    try:
        password = settings.admin_password_file.read_text(encoding="utf-8").rstrip("\r\n")
    except OSError as exc:
        log.error("BL_ADMIN_PASSWORD_FILE: cannot read (%s); ignoring it", exc.strerror)
        return False
    try:
        accounts.create_user(
            db,
            hasher,
            settings.admin_user,
            password,
            role="admin",
            actor="bootstrap",
            action="bootstrap.admin_created",
        )
    except accounts.AccountError as exc:
        log.error("BL_ADMIN_USER bootstrap refused: %s", exc)
        return False
    log.info("created the first admin from BL_ADMIN_USER / BL_ADMIN_PASSWORD_FILE")
    return True


def ensure_bootstrap(db: Session, hasher: Hasher, settings: Settings) -> None:
    """On start: if no user exists, bootstrap from env or arm the one-time setup token."""
    if accounts.user_count(db) > 0:
        remove_setup_token(settings.setup_token_path)
        return
    if _bootstrap_from_env(db, hasher, settings):
        db.commit()
        remove_setup_token(settings.setup_token_path)
        return
    write_setup_token(settings.setup_token_path)
    base = settings.base_url or "http://<server>"
    log.warning(
        "first-run setup: open %s/setup and paste the token from %s",
        base,
        settings.setup_token_path,
    )
