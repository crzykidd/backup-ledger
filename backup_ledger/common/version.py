"""Package version, read from the installed metadata (which comes from ``VERSION``)."""

import os
from importlib import metadata
from pathlib import Path


def get_version() -> str:
    try:
        return metadata.version("backup-ledger")
    except metadata.PackageNotFoundError:  # running from a source tree, not installed
        version_file = Path(__file__).resolve().parents[2] / "VERSION"
        if version_file.exists():
            return version_file.read_text(encoding="utf-8").strip()
        return "0.0.0"


REPO_URL = "https://github.com/crzykidd/backup-ledger"

REVISION_ENV = "BL_BUILD_REVISION"
REVISION_LENGTH = 12
CHANNEL_ENV = "BL_BUILD_CHANNEL"
CHANNELS = ("release", "main", "dev")


def get_build_revision(*, full: bool = False) -> str | None:
    """The git revision the image was built from (short form), or ``None``.

    Set at image build time via ``BL_BUILD_REVISION``; never read from git at runtime.
    ``full=True`` returns it untruncated (for links to the commit).
    """
    raw = os.environ.get(REVISION_ENV, "").strip()
    if not raw or raw.lower() == "unknown":
        return None
    return raw if full else raw[:REVISION_LENGTH]


def get_build_channel() -> str:
    """``release`` | ``main`` | ``dev``: which publish trigger built the image.

    Set at image build time via ``BL_BUILD_CHANNEL``. Unset or unrecognised (a source
    tree, a plain ``docker build``) means ``dev``.
    """
    raw = os.environ.get(CHANNEL_ENV, "").strip().lower()
    return raw if raw in CHANNELS else "dev"


def version_string() -> str:
    """``0.0.0 (rev 1a2b3c4d5e6f)``, or just ``0.0.0`` when the revision is unknown."""
    revision = get_build_revision()
    version = get_version()
    return f"{version} (rev {revision})" if revision else version
