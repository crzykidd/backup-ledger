from backup_ledger.common.version import get_build_revision, get_version, version_string


def test_version_string_without_revision(monkeypatch):
    monkeypatch.delenv("BL_BUILD_REVISION", raising=False)
    assert get_build_revision() is None
    assert version_string() == get_version()


def test_version_string_unknown_or_blank_revision(monkeypatch):
    for value in ("unknown", "UNKNOWN", "", "  "):
        monkeypatch.setenv("BL_BUILD_REVISION", value)
        assert get_build_revision() is None
        assert version_string() == get_version()


def test_version_string_with_revision_is_shortened(monkeypatch):
    monkeypatch.setenv("BL_BUILD_REVISION", "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b")
    assert get_build_revision() == "1a2b3c4d5e6f"
    assert version_string() == f"{get_version()} (rev 1a2b3c4d5e6f)"


def test_short_revision_kept_as_is(monkeypatch):
    monkeypatch.setenv("BL_BUILD_REVISION", "test1234")
    assert version_string() == f"{get_version()} (rev test1234)"
