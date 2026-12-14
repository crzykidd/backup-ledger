"""Password hashing (Argon2id, explicit parameters) and the password policy."""

from __future__ import annotations

import secrets
import unicodedata
from functools import lru_cache
from importlib import resources

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from backup_ledger.server.config import Argon2Params

MIN_LENGTH = 12
MAX_LENGTH = 1024
_TRAILING_JUNK = "0123456789!@#$%^&*()-_=+.,?~ "


def normalize(password: str) -> str:
    """Unicode NFKC, so the same password typed on different keyboards hashes the same."""
    return unicodedata.normalize("NFKC", password)


@lru_cache(maxsize=1)
def common_passwords() -> frozenset[str]:
    text = (
        resources.files("backup_ledger.server")
        .joinpath("data/common-passwords.txt")
        .read_text(encoding="utf-8")
    )
    return frozenset(
        line.strip().casefold()
        for line in text.splitlines()
        if line.strip() and not line.startswith("#")
    )


def policy_problems(password: str, username: str | None = None) -> list[str]:
    """Reasons ``password`` is not acceptable (empty list = acceptable)."""
    pw = normalize(password)
    problems: list[str] = []
    if len(pw) < MIN_LENGTH:
        problems.append(f"Use at least {MIN_LENGTH} characters.")
    if len(pw) > MAX_LENGTH:
        problems.append(f"Use at most {MAX_LENGTH} characters.")
    folded = pw.casefold()
    if username and normalize(username).casefold() in folded:
        problems.append("The password must not contain the username.")
    common = common_passwords()
    base = folded.rstrip(_TRAILING_JUNK)
    if folded in common or (base and base in common):
        problems.append("That password is too common; choose another.")
    return problems


class Hasher:
    """Argon2id with fixed, explicit parameters and a dummy hash for unknown users."""

    def __init__(self, params: Argon2Params | None = None) -> None:
        p = params or Argon2Params()
        self._ph = PasswordHasher(
            time_cost=p.time_cost,
            memory_cost=p.memory_cost,
            parallelism=p.parallelism,
            hash_len=p.hash_len,
            salt_len=p.salt_len,
            type=Type.ID,
        )
        # Verified against when the username doesn't exist, so the response time
        # doesn't reveal whether an account exists.
        self._dummy = self._ph.hash(secrets.token_urlsafe(32))

    def hash(self, password: str) -> str:
        return self._ph.hash(normalize(password))

    def verify(self, password_hash: str, password: str) -> bool:
        try:
            return self._ph.verify(password_hash, normalize(password))
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False

    def verify_dummy(self, password: str) -> bool:
        self.verify(self._dummy, password)
        return False

    def needs_rehash(self, password_hash: str) -> bool:
        return self._ph.check_needs_rehash(password_hash)
