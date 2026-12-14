import json
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from backup_ledger.agent import outbox as ob
from tests.service.helpers import make_config

TOKEN = "s3cr3t-token-value"


class Stub:
    def __init__(self):
        self.status = 201
        self.body = b"{}"
        self.requests = []
        stub = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                stub.requests.append(
                    (self.path, self.headers.get("Authorization"), self.rfile.read(length))
                )
                self.send_response(stub.status)
                self.send_header("Content-Length", str(len(stub.body)))
                self.end_headers()
                self.wfile.write(stub.body)

            def log_message(self, *a):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def stub():
    s = Stub()
    yield s
    s.close()


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def setup(tmp_path, stub, clock=None, **report):
    cfg = make_config(report={"url": stub.url, "token_env": "TOK", **report})
    box = tmp_path / "outbox"
    box.mkdir(exist_ok=True)
    sender = ob.OutboxSender(box, cfg, {"TOK": TOKEN}, clock=clock or Clock())
    return sender, box


def add(box, name, clock_t=None, payload=None):
    p = box / f"{name}.json"
    p.write_text(json.dumps(payload or {"run_id": name, "api_revision": 1}))
    if clock_t is not None:
        os.utime(p, (clock_t, clock_t))
    return p


def test_success_deletes_and_sends_token(tmp_path, stub):
    clock = Clock()
    sender, box = setup(tmp_path, stub, clock)
    add(box, "a", clock.t)
    assert sender.process_once() == 1
    assert not list(box.glob("*.json"))
    path, auth, body = stub.requests[0]
    assert path == "/api/v1/reports"
    assert auth == f"Bearer {TOKEN}"
    assert json.loads(body)["run_id"] == "a"


def test_oldest_first(tmp_path, stub):
    clock = Clock()
    sender, box = setup(tmp_path, stub, clock)
    add(box, "new", clock.t - 10)
    add(box, "old", clock.t - 100)
    sender.process_once()
    assert [json.loads(r[2])["run_id"] for r in stub.requests] == ["old", "new"]


def test_409_deletes(tmp_path, stub):
    stub.status = 409
    sender, box = setup(tmp_path, stub)
    add(box, "a", 1_000_000.0)
    assert sender.process_once() == 1
    assert not list(box.glob("*.json"))


def test_426_keeps_and_logs_once(tmp_path, stub, caplog):
    stub.status = 426
    stub.body = b'{"accepts": {"min": 2, "max": 3}}'
    clock = Clock()
    sender, box = setup(tmp_path, stub, clock)
    add(box, "a", clock.t)
    with caplog.at_level(logging.WARNING):
        sender.process_once()
        clock.t += 31
        sender.process_once()
    assert (box / "a.json").exists()
    msgs = [r.getMessage() for r in caplog.records if "accepts revisions" in r.getMessage()]
    assert msgs == ["server accepts revisions 2-3, agent sends 1"]
    assert len(stub.requests) == 2


def test_500_backs_off_exponentially(tmp_path, stub):
    stub.status = 500
    clock = Clock()
    sender, box = setup(tmp_path, stub, clock)
    add(box, "a", clock.t)
    sender.process_once()
    assert len(stub.requests) == 1
    clock.t += 29
    sender.process_once()
    assert len(stub.requests) == 1  # still backing off
    clock.t += 2  # 31s: past the first 30s
    sender.process_once()
    assert len(stub.requests) == 2
    clock.t += 59
    sender.process_once()
    assert len(stub.requests) == 2  # now 60s
    clock.t += 2
    sender.process_once()
    assert len(stub.requests) == 3
    assert (box / "a.json").exists()
    # cap at one hour
    for _ in range(12):
        clock.t += 3601
        sender.process_once()
    assert sender._backoff["a.json"].next_at - clock.t <= 3600


def test_recovery_after_failure(tmp_path, stub):
    stub.status = 503
    clock = Clock()
    sender, box = setup(tmp_path, stub, clock)
    add(box, "a", clock.t)
    sender.process_once()
    stub.status = 200
    clock.t += 31
    assert sender.process_once() == 1
    assert not list(box.glob("*.json"))


def test_server_down_is_not_fatal(tmp_path):
    cfg = make_config(report={"url": "http://127.0.0.1:1", "token_env": "TOK", "timeout": 1})
    box = tmp_path / "o"
    box.mkdir()
    add(box, "a", 1_000_000.0)
    sender = ob.OutboxSender(box, cfg, {"TOK": TOKEN}, clock=Clock())
    assert sender.process_once() == 0
    assert (box / "a.json").exists()


def test_expired_file_dropped(tmp_path, stub):
    clock = Clock()
    sender, box = setup(tmp_path, stub, clock)
    add(box, "old", clock.t - ob.MAX_AGE_S - 10)
    add(box, "fresh", clock.t - 10)
    sender.process_once()
    assert not (box / "old.json").exists()
    assert [json.loads(r[2])["run_id"] for r in stub.requests] == ["fresh"]


def test_cap_enforced_oldest_dropped(tmp_path, stub):
    stub.status = 500
    clock = Clock()
    sender, box = setup(tmp_path, stub, clock)
    for i in range(ob.MAX_FILES + 5):
        add(box, f"r{i:04d}", clock.t - 1000 + i)
    sender.enforce_limits()
    names = sorted(p.stem for p in box.glob("*.json"))
    assert len(names) == ob.MAX_FILES
    assert names[0] == "r0005"


def test_token_never_logged(tmp_path, stub, caplog):
    stub.status = 500
    stub.body = f"bad token {TOKEN}".encode()
    sender, box = setup(tmp_path, stub)
    add(box, "a", 1_000_000.0)
    with caplog.at_level(logging.DEBUG):
        sender.process_once()
    assert caplog.records
    assert TOKEN not in caplog.text


def test_no_url_never_sends_or_deletes(tmp_path, stub):
    cfg = make_config()
    assert cfg.report is None
    box = tmp_path / "o"
    box.mkdir()
    clock = Clock()
    add(box, "ancient", clock.t - ob.MAX_AGE_S - 10)
    sender = ob.OutboxSender(box, cfg, {}, clock=clock)
    assert sender.process_once() == 0
    assert (box / "ancient.json").exists()
    assert stub.requests == []
    for i in range(ob.MAX_FILES + 2):
        add(box, f"n{i:04d}", clock.t - 5000 + i)
    sender.process_once()
    assert len(list(box.glob("*.json"))) == ob.MAX_FILES


def test_missing_token_keeps_files(tmp_path, stub):
    cfg = make_config(report={"url": stub.url, "token_env": "TOK"})
    box = tmp_path / "o"
    box.mkdir()
    add(box, "a", 1_000_000.0)
    sender = ob.OutboxSender(box, cfg, {}, clock=Clock())
    assert sender.process_once() == 0
    assert stub.requests == [] and (box / "a.json").exists()


def test_send_now_best_effort(tmp_path, stub):
    cfg = make_config(report={"url": stub.url, "token_env": "TOK"})
    ob.send_now(cfg, {"TOK": TOKEN}, {"run_id": "x", "status": "running"})
    assert stub.requests[0][1] == f"Bearer {TOKEN}"
    stub.status = 500
    ob.send_now(cfg, {"TOK": TOKEN}, {"run_id": "y"})  # no raise
    ob.send_now(cfg, {}, {"run_id": "y"})  # no token: no raise, no send
    ob.send_now(make_config(), {}, {"run_id": "z"})  # no report block
    dead = make_config(report={"url": "http://127.0.0.1:1", "token_env": "TOK"})
    ob.send_now(dead, {"TOK": TOKEN}, {"run_id": "y"})
    ob.send_now(cfg, {"TOK": TOKEN}, object())  # unserialisable still safe
    assert len(stub.requests) == 3  # x, y (500 is still a send), the odd object


def test_sender_thread_delivers_on_wake(tmp_path, stub):
    sender, box = setup(tmp_path, stub, clock=__import__("time").time)
    sender.start()
    try:
        add(box, "a")
        sender.wake()
        for _ in range(100):
            if not list(box.glob("*.json")):
                break
            threading.Event().wait(0.05)
        assert not list(box.glob("*.json"))
    finally:
        sender.stop()
