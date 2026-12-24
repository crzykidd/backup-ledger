import hashlib
import hmac
import json
import logging
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

from backup_ledger.server.logic.alerts import (
    AlertAction,
    NtfyChannel,
    WebhookChannel,
    evaluate_alerts,
    ntfy_priority,
    send,
    send_test,
    step,
)
from backup_ledger.server.logic.status import Condition, JobStatus

T0 = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
H = timedelta(hours=1)


def test_step_alert_reminder_recovery_no_duplicates():
    a, s = step("j", "missed", None, "missed run (due 03:30)", T0)
    assert a.event == "alert" and a.state == "failing" and s.failing
    assert step("j", "missed", s, "missed run (due 03:30)", T0 + 23 * H)[0] is None
    a2, s2 = step("j", "missed", s, "missed run (due 03:30)", T0 + 24 * H)
    assert a2.event == "reminder" and s2.last_sent_at == T0 + 24 * H
    # next reminder counts from the last one
    assert step("j", "missed", s2, "x", T0 + 47 * H)[0] is None
    assert step("j", "missed", s2, "x", T0 + 48 * H)[0].event == "reminder"
    r, s3 = step("j", "missed", s2, None, T0 + 49 * H)
    assert r.event == "recovery" and r.state == "ok" and not s3.failing
    assert step("j", "missed", s3, None, T0 + 50 * H)[0] is None
    assert step("j", "missed", None, None, T0)[0] is None


def test_custom_realert_interval_and_reason_change_is_silent():
    _, s = step("j", "failed", None, "a", T0)
    a, s2 = step("j", "failed", s, "b", T0 + H, realert_interval=timedelta(hours=2))
    assert a is None and s2.reason == "b" and s2.last_sent_at == T0
    assert (
        step("j", "failed", s, "b", T0 + 2 * H, realert_interval=timedelta(hours=2))[0].event
        == "reminder"
    )


def status(*pairs):
    conds = tuple(Condition(k, r) for k, r in pairs)
    return JobStatus(
        conds[0].kind if conds else "ok", conds[0].reason if conds else "ok", None, conds
    )


def test_evaluate_alerts_multiple_kinds():
    actions, states = evaluate_alerts(
        "j", {}, status(("tamper", "tamper: hide marker"), ("missed", "m")), T0
    )
    assert sorted(a.kind for a in actions) == ["missed", "tamper"]
    assert all(a.event == "alert" for a in actions)
    actions, states = evaluate_alerts("j", states, status(("missed", "m")), T0 + H)
    assert [(a.kind, a.event) for a in actions] == [("tamper", "recovery")]
    assert states["tamper"].failing is False
    actions, states = evaluate_alerts("j", states, status(("missed", "m")), T0 + 2 * H)
    assert actions == []
    actions, states = evaluate_alerts("j", states, status(), T0 + 3 * H)
    assert [(a.kind, a.event) for a in actions] == [("missed", "recovery")]


def test_warning_alerts_once_without_reminders_and_recovers():
    reason = "anomaly: newest object 10.0x the recent maximum size"
    ok_with_warning = JobStatus("ok", "ok", None, (Condition("warning", reason),))
    actions, states = evaluate_alerts("j", {}, ok_with_warning, T0)
    assert [(a.kind, a.event) for a in actions] == [("warning", "alert")]
    assert ntfy_priority(actions[0]) == "low"
    for later in (H, 24 * H, 49 * H):  # no reminders, whatever the realert interval
        actions, states = evaluate_alerts("j", states, ok_with_warning, T0 + later)
        assert actions == []
    actions, states = evaluate_alerts("j", states, status(), T0 + 50 * H)
    assert [(a.kind, a.event) for a in actions] == [("warning", "recovery")]
    # a later warning alerts again
    actions, _ = evaluate_alerts("j", states, ok_with_warning, T0 + 51 * H)
    assert [(a.kind, a.event) for a in actions] == [("warning", "alert")]


def test_awaiting_and_overlap_etc_not_alerting_kinds():
    actions, _ = evaluate_alerts("j", {}, JobStatus("awaiting", "awaiting first report"), T0)
    assert actions == []


# --- channels, against a real local HTTP server ---------------------------------------


class _Capture(BaseHTTPRequestHandler):
    log: list = []
    code = 200

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        _Capture.log.append((self.path, dict(self.headers), body))
        self.send_response(_Capture.code)
        self.end_headers()

    def log_message(self, *a):
        pass


def serve():
    _Capture.log = []
    _Capture.code = 200
    srv = HTTPServer(("127.0.0.1", 0), _Capture)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


ACTION = AlertAction("alert", "forgejo", "tamper", "failing", "tamper: hide marker", T0)


def test_webhook_payload_and_hmac():
    srv, url = serve()
    try:
        res = send(WebhookChannel(url + "/hook", secret="s3cret"), ACTION, "https://bl.example.com")
    finally:
        srv.shutdown()
    assert res.ok
    path, headers, body = _Capture.log[0]
    assert path == "/hook"
    assert json.loads(body) == {
        "event": "alert",
        "job": "forgejo",
        "kind": "tamper",
        "state": "failing",
        "reason": "tamper: hide marker",
        "at": T0.isoformat(),
        "server_url": "https://bl.example.com",
    }
    stamp = headers["X-Backup-Ledger-Timestamp"]
    assert abs(int(stamp) - time.time()) < 30
    expect = (
        "sha256=" + hmac.new(b"s3cret", stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    )
    assert headers["X-Backup-Ledger-Signature"] == expect
    # the old body-only signature must not verify
    assert headers["X-Backup-Ledger-Signature"] != (
        "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    )
    assert headers["Content-Type"] == "application/json"


def test_webhook_without_secret_has_no_signature():
    srv, url = serve()
    try:
        send(WebhookChannel(url), ACTION)
    finally:
        srv.shutdown()
    assert "X-Backup-Ledger-Signature" not in _Capture.log[0][1]


def test_ntfy_request_shape():
    srv, url = serve()
    try:
        send(NtfyChannel(url + "/topic", token="tk_abc"), ACTION, "https://bl.example.com")
        rec = AlertAction("recovery", "forgejo", "tamper", "ok", "tamper cleared", T0)
        send(NtfyChannel(url + "/topic"), rec)
        low = AlertAction("alert", "forgejo", "stale", "failing", "stale: no upload for 50h", T0)
        send(NtfyChannel(url + "/topic"), low)
    finally:
        srv.shutdown()
    path, h, body = _Capture.log[0]
    assert path == "/topic" and body == b"tamper: hide marker"
    assert h["Title"] == "forgejo: tamper alert"
    assert h["Priority"] == "high"
    assert "rotating_light" in h["Tags"]
    assert h["Authorization"] == "Bearer tk_abc"
    _, h2, _ = _Capture.log[1]
    assert h2["Priority"] == "default" and "Authorization" not in h2
    assert "white_check_mark" in h2["Tags"]
    assert _Capture.log[2][1]["Priority"] == "default"


def test_failure_returned_not_raised_and_secrets_not_logged(caplog):
    srv, url = serve()
    _Capture.code = 500
    caplog.set_level(logging.DEBUG)
    try:
        res = send(WebhookChannel(url + "/topic-secret", secret="s3cret"), ACTION)
        res2 = send(NtfyChannel("http://127.0.0.1:9/never", token="tk_abc", timeout=1), ACTION)
        res3 = send(NtfyChannel("file:///etc/passwd"), ACTION)
    finally:
        srv.shutdown()
    assert not res.ok and res.error == "HTTP 500"
    assert not res2.ok and res2.error.startswith("URLError")
    assert not res3.ok
    logged = caplog.text
    for secret in ("s3cret", "tk_abc", "topic-secret", "/never"):
        assert secret not in logged
    assert "s3cret" not in repr(WebhookChannel("http://x/y", secret="s3cret"))
    assert "tk_abc" not in repr(NtfyChannel("http://x/y", token="tk_abc"))


def test_opener_exception_is_returned():
    def boom(*a, **k):
        raise RuntimeError("kaboom tk_abc")

    res = send(NtfyChannel("http://x/y", token="tk_abc"), ACTION, opener=boom)
    assert not res.ok and res.error == "RuntimeError"


def test_send_test():
    srv, url = serve()
    try:
        res = send_test(WebhookChannel(url), "https://bl.example.com", now=T0)
    finally:
        srv.shutdown()
    assert res.ok
    assert json.loads(_Capture.log[0][2])["event"] == "test"
