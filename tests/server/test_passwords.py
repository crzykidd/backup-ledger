import pytest

from backup_ledger.server.config import Argon2Params
from backup_ledger.server.passwords import Hasher, common_passwords, normalize, policy_problems


@pytest.mark.parametrize(
    "password,username,ok",
    [
        ("correct-horse-battery-staple", "admin", True),
        ("short", "admin", False),
        ("x" * 1025, "admin", False),
        ("x" * 1024, "admin", True),
        ("my-name-is-alice-ok", "alice", False),
        ("ALICEALICEALICE", "alice", False),
        ("password1234", "admin", False),  # common base + digits
        ("baseball12345", "admin", False),
        ("qwertyuiop!!", "admin", False),
    ],
)
def test_policy(password, username, ok):
    assert (policy_problems(password, username) == []) is ok


def test_common_list_loaded():
    words = common_passwords()
    assert len(words) > 9000
    assert "password" in words


def test_nfkc_normalisation():
    # Full-width letters normalise to ASCII, so both spellings verify.
    h = Hasher(Argon2Params(time_cost=1, memory_cost=8, parallelism=1))
    stored = h.hash("ｃｏｒｒｅｃｔ-horse-battery")
    assert h.verify(stored, "correct-horse-battery")
    assert normalize("ｆｕｌｌ") == "full"


def test_rehash_on_parameter_change():
    old = Hasher(Argon2Params(time_cost=1, memory_cost=8, parallelism=1))
    new = Hasher(Argon2Params(time_cost=2, memory_cost=16, parallelism=1))
    stored = old.hash("correct-horse-battery")
    assert not old.needs_rehash(stored)
    assert new.needs_rehash(stored)
    assert new.verify(stored, "correct-horse-battery")
    assert stored.startswith("$argon2id$")
