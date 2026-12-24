"""Release notes: changelog parser and renderer, the version badge, the upgrade notice."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from backup_ledger.common.version import REPO_URL, get_version
from backup_ledger.server import accounts, db, release_notes
from backup_ledger.server.models import User
from tests.server.conftest import BASE, csrf_from, do_setup, login

REV = "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b"


def _env(monkeypatch, channel: str | None, revision: str | None = None) -> None:
    for name, value in (("BL_BUILD_CHANNEL", channel), ("BL_BUILD_REVISION", revision)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


def _changelog(monkeypatch, body: str) -> None:
    head = "# Changelog\n\n## [Unreleased]\n\n- pending\n\n"
    text = f"{head}## [{get_version()}] — 2026-01-02\n\n{body}\n"
    monkeypatch.setattr(release_notes, "load_changelog", lambda: text)


def _user(app) -> User:
    with app.extensions["bl_sessionmaker"]() as s:
        return s.scalars(select(User).where(User.username == "admin")).one()


def _seen(app, value: str | None, username: str = "admin") -> None:
    with app.extensions["bl_sessionmaker"]() as s:
        s.scalars(select(User).where(User.username == username)).one().last_seen_version = value
        s.commit()


# --- parser and renderer -----------------------------------------------------------------


def test_parses_the_real_changelog():
    text = (release_notes.changelog_path() or pytest.fail("no changelog")).read_text("utf-8")
    sections = release_notes.parse_sections(text)
    assert sections[0].version == release_notes.UNRELEASED
    section = release_notes.find_section(text, "0.1.0")
    assert section is not None
    assert section.date == "2026-12-13"
    assert section.body.startswith("### Added")
    assert release_notes.latest_release(text).version == sections[1].version
    html = release_notes.render_markdown(section.body)
    assert "<h4>Added</h4>" in html
    assert "<li>" in html
    assert "<code>" in html


def test_every_released_version_has_a_section_with_notes():
    text = release_notes.load_changelog()
    assert find_current(text) is not None, "VERSION has no CHANGELOG section (release prep)"


def find_current(text):
    return release_notes.find_section(text, get_version())


def test_missing_version_gives_none():
    assert release_notes.find_section("## [1.0.0] — 2026-01-01\n\n- x\n", "9.9.9") is None
    assert release_notes.find_section(None, "1.0.0") is None
    assert release_notes.find_section("", "1.0.0") is None
    assert release_notes.latest_release(None) is None


def test_section_without_date_and_with_dash():
    text = "## [Unreleased]\n\n- a\n\n## [1.2.3] - 2026-05-06\n\n- b\n\n## [1.2.2]\n\n- c\n"
    got = {s.version: s for s in release_notes.parse_sections(text)}
    assert got["1.2.3"].date == "2026-05-06"
    assert got["1.2.2"].date is None
    assert got["1.2.3"].body.strip() == "- b"


def test_render_escapes_everything_else():
    html = str(
        release_notes.render_markdown(
            "- <script>alert(1)</script> and <img src=x onerror=y>\n"
            "- [bad](javascript:alert(1)) [ok](https://example.com/a?b=1&c=2)\n"
            "- **bold** `<code>` text\n"
        )
    )
    assert "<script>" not in html
    assert "<img" not in html
    assert "&lt;script&gt;" in html
    assert 'href="javascript' not in html
    assert '<a href="https://example.com/a?b=1&amp;c=2" rel="noopener noreferrer">ok</a>' in html
    assert "<strong>bold</strong>" in html
    assert "<code>&lt;code&gt;</code>" in html


def test_render_link_cannot_break_out_of_attribute():
    html = str(release_notes.render_markdown('[x](https://e.com/"onmouseover="y)'))
    assert 'onmouseover="' not in html.replace("&quot;", "")


def test_render_lists_and_continuations():
    html = str(release_notes.render_markdown("- a\n  more\n  - n1\n  - n2\n- b\n\npara\n\n## Head"))
    assert html == (
        "<ul><li>a more<ul><li>n1</li><li>n2</li></ul></li><li>b</li></ul><p>para</p><h3>Head</h3>"
    )


# --- the badge ---------------------------------------------------------------------------


def test_badge_release_logged_in(monkeypatch, admin_client):
    _env(monkeypatch, "release", REV)
    html = admin_client.get("/", base_url=BASE).get_data(as_text=True)
    v = get_version()
    assert f'href="{REPO_URL}/releases/tag/v{v}"' in html
    assert f">v{v}</a>" in html
    assert f'title="{v} (rev 1a2b3c4d5e6f)"' in html
    assert 'class="build release"' in html


def test_badge_dev_and_main_logged_in(monkeypatch, admin_client):
    v = get_version()
    for channel in ("dev", "main"):
        _env(monkeypatch, channel, REV)
        html = admin_client.get("/", base_url=BASE).get_data(as_text=True)
        assert f'class="build {channel}"' in html
        assert f">{v} · {channel} · 1a2b3c4</a>" in html
        assert f'href="{REPO_URL}/commit/{REV}"' in html


def test_badge_dev_without_revision(monkeypatch, admin_client):
    _env(monkeypatch, None, None)
    html = admin_client.get("/", base_url=BASE).get_data(as_text=True)
    v = get_version()
    assert f'<span class="build dev" title="{v}">{v} · dev</span>' in html
    assert "/commit/" not in html


def test_badge_on_login_and_setup_shows_no_more_than_the_version(monkeypatch, client, settings):
    v = get_version()
    _env(monkeypatch, "dev", REV)
    html = client.get("/setup", base_url=BASE).get_data(as_text=True)
    assert f">{v} · dev</span>" in html
    assert "1a2b3c4" not in html and REV not in html and "/commit/" not in html
    do_setup(client, settings)
    client.post(
        "/logout",
        data={"csrf_token": csrf_from(client.get("/", base_url=BASE).get_data(as_text=True))},
        headers={"Origin": BASE},
        base_url=BASE,
    )
    html = client.get("/login", base_url=BASE).get_data(as_text=True)
    assert f">{v} · dev</span>" in html
    assert "1a2b3c4" not in html and "Release notes" not in html
    _env(monkeypatch, "release", REV)
    html = client.get("/login", base_url=BASE).get_data(as_text=True)
    assert f'href="{REPO_URL}/releases/tag/v{v}"' in html


# --- the upgrade notice ------------------------------------------------------------------


def _dismiss(client, page: str = "/", **kw):
    token = csrf_from(client.get(page, base_url=BASE).get_data(as_text=True))
    return client.post(
        "/release-notes/seen",
        data={"csrf_token": token, "next": page},
        headers={"Origin": BASE},
        base_url=BASE,
        **kw,
    )


def test_new_user_has_no_notice(monkeypatch, app, admin_client):
    _env(monkeypatch, "release")
    assert _user(app).last_seen_version == get_version()
    assert "What's new" not in admin_client.get("/", base_url=BASE).get_data(as_text=True)


def test_notice_shown_until_dismissed(monkeypatch, app, admin_client):
    _env(monkeypatch, "release")
    _changelog(monkeypatch, "### Added\n\n- shiny **thing**")
    _seen(app, "0.0.1")
    v = get_version()
    for page in ("/", "/buckets", "/alerts"):
        html = admin_client.get(page, base_url=BASE).get_data(as_text=True)
        assert f"What&#39;s new in v{v}" in html or f"What's new in v{v}" in html
        assert "<strong>thing</strong>" in html
        assert f'{REPO_URL}/releases/tag/v{v}"' in html
    resp = _dismiss(admin_client, "/buckets")
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/buckets"
    assert _user(app).last_seen_version == v
    assert "What's new" not in admin_client.get("/", base_url=BASE).get_data(as_text=True)


def test_notice_for_never_seen_user(monkeypatch, app, admin_client):
    _env(monkeypatch, "release")
    _seen(app, None)
    assert "What's new" in admin_client.get("/", base_url=BASE).get_data(as_text=True)


def test_notice_without_bundled_notes(monkeypatch, app, admin_client):
    _env(monkeypatch, "release")
    monkeypatch.setattr(release_notes, "load_changelog", lambda: None)
    _seen(app, "0.0.1")
    html = admin_client.get("/", base_url=BASE).get_data(as_text=True)
    assert "No release notes are bundled" in html
    assert "Got it" in html


@pytest.mark.parametrize("channel", ["dev", "main"])
def test_no_notice_on_dev_and_main_builds(monkeypatch, app, admin_client, channel):
    _env(monkeypatch, channel, REV)
    _seen(app, "0.0.1")
    assert "What's new" not in admin_client.get("/", base_url=BASE).get_data(as_text=True)
    _dismiss(admin_client)
    assert _user(app).last_seen_version == "0.0.1"  # a dev build never records "seen"


def test_notice_not_shown_on_a_post_response(monkeypatch, app, admin_client):
    _env(monkeypatch, "release")
    _seen(app, "0.0.1")
    page = admin_client.get("/", base_url=BASE).get_data(as_text=True)
    assert "What's new" in page  # sanity: GET shows it
    resp = admin_client.post(
        "/jobs/new",
        data={"csrf_token": csrf_from(page), "name": "!"},
        headers={"Origin": BASE},
        base_url=BASE,
    )
    assert "What's new" not in resp.get_data(as_text=True)


def test_dismiss_needs_csrf_and_origin(monkeypatch, app, admin_client):
    _env(monkeypatch, "release")
    _seen(app, "0.0.1")
    token = csrf_from(admin_client.get("/", base_url=BASE).get_data(as_text=True))
    no_token = admin_client.post(
        "/release-notes/seen", data={}, headers={"Origin": BASE}, base_url=BASE
    )
    assert no_token.status_code == 403
    bad = admin_client.post(
        "/release-notes/seen",
        data={"csrf_token": "x" * 20},
        headers={"Origin": BASE},
        base_url=BASE,
    )
    assert bad.status_code == 403
    cross = admin_client.post(
        "/release-notes/seen",
        data={"csrf_token": token},
        headers={"Origin": "https://evil.example"},
        base_url=BASE,
    )
    assert cross.status_code == 403
    assert _user(app).last_seen_version == "0.0.1"


@pytest.mark.parametrize(
    "target",
    [
        "https://evil.example/",
        "//evil.example/",
        "/\\evil.example",
        "\\\\evil.example",
        "/\t/evil.example",
        "/\n/evil.example",
        "/\r//evil.example",
        " //evil.example",
        "javascript:alert(1)",
        "jobs",
        "",
    ],
)
def test_dismiss_redirect_stays_on_site(monkeypatch, admin_client, target):
    _env(monkeypatch, "release")
    token = csrf_from(admin_client.get("/", base_url=BASE).get_data(as_text=True))
    resp = admin_client.post(
        "/release-notes/seen",
        data={"csrf_token": token, "next": target},
        headers={"Origin": BASE},
        base_url=BASE,
    )
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/"


@pytest.mark.parametrize("target", ["/", "/jobs", "/jobs/example?tab=runs", "/account/password"])
def test_dismiss_redirect_returns_to_same_site_path(monkeypatch, admin_client, target):
    _env(monkeypatch, "release")
    token = csrf_from(admin_client.get("/", base_url=BASE).get_data(as_text=True))
    resp = admin_client.post(
        "/release-notes/seen",
        data={"csrf_token": token, "next": target},
        headers={"Origin": BASE},
        base_url=BASE,
    )
    assert resp.status_code == 302
    assert resp.headers["Location"] == target


def test_notice_escapes_changelog_html(monkeypatch, app, admin_client):
    _env(monkeypatch, "release")
    _changelog(monkeypatch, "- <script>alert(1)</script>\n- <img src=x onerror=alert(1)>")
    _seen(app, "0.0.1")
    html = admin_client.get("/", base_url=BASE).get_data(as_text=True)
    assert "<script>alert" not in html
    assert "<img src=x" not in html
    assert "&lt;script&gt;" in html


def test_notice_suppressed_during_forced_password_change(monkeypatch, app, admin_client, settings):
    _env(monkeypatch, "release")
    with app.extensions["bl_sessionmaker"]() as s:
        accounts.create_user(
            s,
            app.extensions["bl_hasher"],
            "newbie",
            "another-long-passphrase",
            role="viewer",
            actor="t",
            must_change_password=True,
        )
        s.commit()
    _seen(app, "0.0.1", "newbie")
    c = app.test_client()
    assert login(c, "newbie", "another-long-passphrase").status_code == 302
    html = c.get("/account/password", base_url=BASE).get_data(as_text=True)
    assert "What's new" not in html


# --- the release notes page --------------------------------------------------------------


def test_release_notes_page_release(monkeypatch, admin_client):
    _env(monkeypatch, "release", REV)
    _changelog(monkeypatch, "### Added\n\n- shiny")
    html = admin_client.get("/release-notes", base_url=BASE).get_data(as_text=True)
    assert f"v{get_version()}" in html and "shiny" in html
    assert "pending" not in html  # [Unreleased] is for dev builds
    assert "<strong>release</strong>" in html


def test_release_notes_page_dev_shows_unreleased_and_latest(monkeypatch, admin_client):
    _env(monkeypatch, "dev", REV)
    _changelog(monkeypatch, "- shiny")
    html = admin_client.get("/release-notes", base_url=BASE).get_data(as_text=True)
    assert "Unreleased" in html and "pending" in html and "shiny" in html
    assert "1a2b3c4d5e6f" in html


def test_release_notes_page_needs_login(client, settings):
    do_setup(client, settings)
    fresh = client.application.test_client()
    resp = fresh.get("/release-notes", base_url=BASE)
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/login")


def test_footer_link_when_logged_in(admin_client):
    assert 'href="/release-notes"' in admin_client.get("/", base_url=BASE).get_data(as_text=True)


# --- migration ---------------------------------------------------------------------------


def test_migration_0003_up_and_down(tmp_path):
    from alembic import command
    from sqlalchemy import inspect

    def columns(engine):
        return {c["name"] for c in inspect(engine).get_columns("users")}

    engine = db.make_engine(f"sqlite:///{tmp_path}/m.db")
    db.upgrade(engine, "0002")
    assert "last_seen_version" not in columns(engine)
    db.upgrade(engine)
    assert "last_seen_version" in columns(engine)
    assert db.schema_drift(engine) == []
    with engine.begin() as conn:
        cfg = db.alembic_config(engine)
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0002")
    assert "last_seen_version" not in columns(engine)
