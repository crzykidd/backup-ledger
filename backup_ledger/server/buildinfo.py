"""The version badge and the post-upgrade "what's new" notice (design §6.2)."""

from __future__ import annotations

from dataclasses import dataclass

from markupsafe import Markup

from backup_ledger.common.version import (
    REPO_URL,
    get_build_channel,
    get_build_revision,
    get_version,
    version_string,
)
from backup_ledger.server import release_notes

SHORT_REVISION = 7


@dataclass(frozen=True)
class Badge:
    text: str
    href: str | None
    title: str
    channel: str


@dataclass(frozen=True)
class WhatsNew:
    version: str
    date: str | None
    html: Markup | None  # None: no notes bundled for this version
    release_url: str


def release_url(version: str) -> str:
    return f"{REPO_URL}/releases/tag/v{version}"


def badge(*, authenticated: bool) -> Badge:
    """The top-right badge.

    Release builds show ``v0.1.0`` linked to the GitHub release. main and dev builds show
    ``0.1.0 · dev · 1a2b3c4`` in a different colour, linked to the commit. Logged-out pages
    show no more than ``/api/v1/meta`` already does (the version), plus the channel word
    that marks a non-release build: no revision, no commit link, no hover detail.
    """
    channel = get_build_channel()
    version = get_version()
    if channel == "release":
        return Badge(f"v{version}", release_url(version), version_string(), channel)
    if not authenticated:
        return Badge(f"{version} · {channel}", None, "", channel)
    revision = get_build_revision()
    full = get_build_revision(full=True)
    text = f"{version} · {channel}"
    if revision:
        text += f" · {revision[:SHORT_REVISION]}"
    href = f"{REPO_URL}/commit/{full}" if full else None
    return Badge(text, href, version_string(), channel)


def whats_new(last_seen_version: str | None) -> WhatsNew | None:
    """The upgrade notice, or ``None``: only release builds, only when the user hasn't seen it."""
    if get_build_channel() != "release":
        return None
    version = get_version()
    if last_seen_version == version:
        return None
    section = release_notes.find_section(release_notes.load_changelog(), version)
    return WhatsNew(
        version=version,
        date=section.date if section else None,
        html=release_notes.render_markdown(section.body) if section else None,
        release_url=release_url(version),
    )


@dataclass(frozen=True)
class NotesPage:
    channel: str
    version: str
    revision: str | None
    sections: list[tuple[str, str | None, Markup]]  # (heading, date, html)
    has_notes: bool


def notes_page() -> NotesPage:
    """What the release-notes page shows: this version's section on a release build;
    ``[Unreleased]`` plus the latest release on main and dev builds."""
    channel = get_build_channel()
    version = get_version()
    text = release_notes.load_changelog()
    picked: list[release_notes.Section | None]
    if channel == "release":
        picked = [release_notes.find_section(text, version)]
    else:
        picked = [release_notes.find_section(text, release_notes.UNRELEASED)]
        picked.append(release_notes.latest_release(text))
    sections = [
        (
            "Unreleased" if s.version == release_notes.UNRELEASED else f"v{s.version}",
            s.date,
            release_notes.render_markdown(s.body),
        )
        for s in picked
        if s is not None
    ]
    return NotesPage(channel, version, get_build_revision(), sections, bool(sections))
