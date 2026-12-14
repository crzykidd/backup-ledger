"""Release notes: find the bundled ``CHANGELOG.md``, pick a section, render it safely.

The changelog is the single source of truth for release notes. The wheel carries a copy
as ``backup_ledger/_CHANGELOG.md`` (a source tree reads the repo's own file). Rendering
handles only the small Markdown subset the changelog uses (headings, bullets, ``code``,
**bold**, links); everything else is escaped, and raw HTML never passes through.
"""

from __future__ import annotations

import functools
import html
import re
from dataclasses import dataclass
from pathlib import Path

from markupsafe import Markup

UNRELEASED = "Unreleased"
_SECTION_RE = re.compile(r"^## \[(?P<version>[^\]]+)\](?:\s+[—–-]+\s+(?P<date>\S+))?\s*$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET_RE = re.compile(r"^(?P<indent> *)[-*]\s+(?P<text>.*)$")
_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")


@dataclass(frozen=True)
class Section:
    version: str  # "Unreleased" or a bare semver
    date: str | None
    body: str  # the Markdown under the heading


def changelog_path() -> Path | None:
    here = Path(__file__).resolve()
    for candidate in (
        here.parents[1] / "_CHANGELOG.md",  # packaged in the wheel
        here.parents[2] / "CHANGELOG.md",  # source tree
    ):
        if candidate.is_file():
            return candidate
    return None


@functools.lru_cache(maxsize=1)
def load_changelog() -> str | None:
    path = changelog_path()
    if path is None:
        return None
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def parse_sections(text: str) -> list[Section]:
    """Every ``## [version] — date`` section, in file order."""
    sections: list[Section] = []
    head: tuple[str, str | None] | None = None
    body: list[str] = []

    def flush() -> None:
        if head is not None:
            sections.append(Section(head[0], head[1], "\n".join(body).strip("\n")))

    for line in text.splitlines():
        match = _SECTION_RE.match(line)
        if match:
            flush()
            head, body = (match["version"], match["date"]), []
        elif line.startswith("## "):  # some other level-2 heading ends the section
            flush()
            head, body = None, []
        elif head is not None:
            body.append(line)
    flush()
    return sections


def find_section(text: str | None, version: str) -> Section | None:
    if not text:
        return None
    return next((s for s in parse_sections(text) if s.version == version), None)


def latest_release(text: str | None) -> Section | None:
    if not text:
        return None
    return next((s for s in parse_sections(text) if s.version != UNRELEASED), None)


# --- Markdown subset -> safe HTML ------------------------------------------------------


def _inline(text: str) -> str:
    out: list[str] = []
    pos = 0
    for match in _CODE_RE.finditer(text):
        out.append(_inline_plain(text[pos : match.start()]))
        out.append(f"<code>{html.escape(match[1])}</code>")
        pos = match.end()
    out.append(_inline_plain(text[pos:]))
    return "".join(out)


def _inline_plain(text: str) -> str:
    escaped = html.escape(text, quote=True)
    escaped = _BOLD_RE.sub(r"<strong>\1</strong>", escaped)
    # Only http(s) targets match; the URL is already escaped, so it can't leave the attribute.
    return _LINK_RE.sub(r'<a href="\2" rel="noopener noreferrer">\1</a>', escaped)


class _Item:
    """An open ``<li>``: its text is emitted once complete (before a nested list or the end)."""

    def __init__(self, text: str) -> None:
        self.pieces = [text]
        self.emitted = False


def render_markdown(text: str) -> Markup:
    """Render the changelog's Markdown subset to HTML. Safe to embed (already escaped)."""
    out: list[str] = []
    paragraph: list[str] = []
    items: list[_Item] = []  # one open <li> per open <ul>, outermost first

    def flush_paragraph() -> None:
        if paragraph:
            out.append(f"<p>{_inline(' '.join(paragraph))}</p>")
            paragraph.clear()

    def emit_text(item: _Item) -> None:
        if not item.emitted:
            out.append(_inline(" ".join(item.pieces)))
            item.emitted = True

    def close_to(depth: int) -> None:
        """Close open items and lists until ``depth`` lists remain."""
        while len(items) > depth:
            emit_text(items.pop())
            out.append("</li></ul>")

    for line in text.splitlines():
        if not line.strip():
            flush_paragraph()
            close_to(0)
            continue
        bullet = _BULLET_RE.match(line)
        if bullet:
            flush_paragraph()
            level = min(len(bullet["indent"]) // 2 + 1, len(items) + 1)
            close_to(level)
            if len(items) == level:  # sibling of the open item
                emit_text(items.pop())
                out.append("</li>")
            else:  # first item of a new (possibly nested) list
                if items:
                    emit_text(items[-1])
                out.append("<ul>")
            out.append("<li>")
            items.append(_Item(bullet["text"]))
            continue
        if items and line.startswith(" ") and not items[-1].emitted:  # continuation line
            items[-1].pieces.append(line.strip())
            continue
        close_to(0)
        heading = _HEADING_RE.match(line)
        if heading:
            flush_paragraph()
            level = min(len(heading[1]) + 1, 6)  # the page owns h1-h3
            out.append(f"<h{level}>{_inline(heading[2])}</h{level}>")
            continue
        paragraph.append(line.strip())
    flush_paragraph()
    close_to(0)
    return Markup("".join(out))  # noqa: S704 - every piece above is escaped
