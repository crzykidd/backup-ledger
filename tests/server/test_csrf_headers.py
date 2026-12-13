from tests.server.conftest import BASE, csrf_from, post_form


def test_missing_csrf_rejected(admin_client):
    resp = admin_client.post(
        "/jobs/new", data={"slug": "x"}, headers={"Origin": BASE}, base_url=BASE
    )
    assert resp.status_code == 403


def test_bad_csrf_rejected(admin_client):
    resp = admin_client.post(
        "/jobs/new",
        data={"slug": "x", "csrf_token": "forged"},
        headers={"Origin": BASE},
        base_url=BASE,
    )
    assert resp.status_code == 403


def test_cross_origin_rejected(admin_client):
    token = csrf_from(admin_client.get("/jobs/new", base_url=BASE).get_data(as_text=True))
    resp = admin_client.post(
        "/jobs/new",
        data={"slug": "x", "csrf_token": token},
        headers={"Origin": "https://evil.example.net"},
        base_url=BASE,
    )
    assert resp.status_code == 403
    no_origin = admin_client.post(
        "/jobs/new", data={"slug": "x", "csrf_token": token}, base_url=BASE
    )
    assert no_origin.status_code == 403
    referer = admin_client.post(
        "/jobs/new",
        data={"slug": "via-referer", "csrf_token": token},
        headers={"Referer": BASE + "/jobs/new"},
        base_url=BASE,
    )
    assert referer.status_code == 201


def test_login_form_needs_csrf(admin_client, app):
    client = app.test_client()
    resp = client.post(
        "/login",
        data={"username": "admin", "password": "x"},
        headers={"Origin": BASE},
        base_url=BASE,
    )
    assert resp.status_code == 403


def test_security_headers_on_pages(admin_client, client):
    for c, path in ((admin_client, "/"), (admin_client, "/users"), (client, "/login")):
        resp = c.get(path, base_url=BASE)
        h = resp.headers
        assert h["Content-Security-Policy"] == (
            "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
        )
        assert h["X-Content-Type-Options"] == "nosniff"
        assert h["Referrer-Policy"] == "same-origin"
        assert h["Cache-Control"] == "no-store"
        assert "Strict-Transport-Security" in h  # base_url is https
        assert "X-Backup-Ledger-API-Revision" in h
    page = admin_client.get("/", base_url=BASE).get_data(as_text=True)
    assert "<script" not in page and "style=" not in page


def test_no_hsts_over_http(admin_client):
    resp = admin_client.get("/healthz")
    assert "Strict-Transport-Security" not in resp.headers


def test_no_state_change_on_get(admin_client):
    assert admin_client.get("/logout", base_url=BASE).status_code == 405
    assert admin_client.get("/jobs/x/rotate", base_url=BASE).status_code == 405


def test_post_form_helper_works(admin_client):
    resp = post_form(admin_client, "/jobs/new", {"slug": "ok-job"})
    assert resp.status_code == 201
