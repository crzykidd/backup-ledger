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


REVISION_ENV = "BL_BUILD_REVISION"
REVISION_LENGTH = 12


def get_build_revision() -> str | None:
    """The git revision the image was built from (short form), or ``None``.

    Set at image build time via ``BL_BUILD_REVISION``; never read from git at runtime.
    """
    raw = os.environ.get(REVISION_ENV, "").strip()
    if not raw or raw.lower() == "unknown":
        return None
    return raw[:REVISION_LENGTH]


def version_string() -> str:
    """``0.0.0 (rev 1a2b3c4d5e6f)``, or just ``0.0.0`` when the revision is unknown."""
    revision = get_build_revision()
    version = get_version()
    return f"{version} (rev {revision})" if revision else version
