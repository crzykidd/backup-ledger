"""Report tokens: 256 random bits, shown once, stored only as SHA-256 (design §5.2)."""

from __future__ import annotations

import hashlib
import hmac
import secrets

from sqlalchemy import select
from sqlalchemy.orm import Session

from backup_ledger.common.report_schema import is_job_slug
from backup_ledger.server import audit
from backup_ledger.server.models import Job, JobToken, utcnow

TOKEN_PREFIX = "blr_"  # noqa: S105 - a public prefix, not a secret


class TokenError(Exception):
    pass


def generate_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def active_token(db: Session, job: Job) -> JobToken | None:
    return db.scalar(
        select(JobToken).where(JobToken.job_id == job.id, JobToken.revoked_at.is_(None))
    )


def create_job(db: Session, slug: str, *, actor: str, ip: str | None = None) -> Job:
    if not is_job_slug(slug):
        raise TokenError("Job names use lowercase letters, digits and '-' (up to 64).")
    if db.scalar(select(Job).where(Job.slug == slug)) is not None:
        raise TokenError(f"A job named {slug!r} already exists.")
    job = Job(slug=slug, enabled=True, created_at=utcnow(), created_by=actor)
    db.add(job)
    db.flush()
    audit.record(db, "job.created", actor=actor, ip=ip, target=slug)
    return job


def mint(db: Session, job: Job, *, actor: str, ip: str | None = None) -> str:
    """Revoke any active token for ``job``, create a new one and return it (once)."""
    now = utcnow()
    old = active_token(db, job)
    if old is not None:
        old.revoked_at = now
    token = generate_token()
    db.add(
        JobToken(job_id=job.id, token_sha256=token_hash(token), created_at=now, created_by=actor)
    )
    audit.record(
        db,
        "token.rotated" if old is not None else "token.minted",
        actor=actor,
        ip=ip,
        target=job.slug,
    )
    return token


def revoke(db: Session, job: Job, *, actor: str, ip: str | None = None) -> bool:
    old = active_token(db, job)
    if old is None:
        return False
    old.revoked_at = utcnow()
    audit.record(db, "token.revoked", actor=actor, ip=ip, target=job.slug)
    return True


def lookup(db: Session, presented: str) -> JobToken | None:
    """The active token matching ``presented``, compared in constant time."""
    if not presented or len(presented) > 256:
        return None
    digest = token_hash(presented)
    row = db.scalar(
        select(JobToken).where(JobToken.token_sha256 == digest, JobToken.revoked_at.is_(None))
    )
    if row is None or not hmac.compare_digest(row.token_sha256, digest):
        return None
    return row
