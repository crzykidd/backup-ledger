"""The audit log: who did what, from where. Never passwords, session IDs or tokens."""

from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from backup_ledger.server.models import AuditLog, utcnow

log = logging.getLogger("backup_ledger.server.audit")

# Actions written by this package. Keep the names stable: S3's UI lists them.
ACTIONS = frozenset(
    {
        "login.success",
        "login.failure",
        "login.lockout",
        "logout",
        "setup.admin_created",
        "bootstrap.admin_created",
        "user.created",
        "user.deleted",
        "user.disabled",
        "user.enabled",
        "user.role_changed",
        "user.password_changed",
        "user.password_reset",
        "user.force_password_change",
        "user.sessions_revoked",
        "token.minted",
        "token.rotated",
        "token.revoked",
        "job.created",
        "job.enabled",
        "job.disabled",
        "job.deleted",
        "finding.acknowledged",
        "alerts.test",
    }
)


def record(
    db: Session,
    action: str,
    *,
    actor: str,
    ip: str | None = None,
    target: str | None = None,
    detail: str | None = None,
) -> AuditLog:
    if action not in ACTIONS:
        raise ValueError(f"unknown audit action {action!r}")
    entry = AuditLog(
        at=utcnow(),
        actor=actor[:64],
        ip=ip,
        action=action,
        target=target[:128] if target else None,
        detail=detail,
    )
    db.add(entry)
    log.info("audit %s actor=%s ip=%s target=%s", action, actor, ip or "-", target or "-")
    return entry
