"""``/healthz`` and ``/status`` (design §4.8) and the ``healthcheck`` command."""

from __future__ import annotations

import dataclasses
import json
import logging
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from backup_ledger.agent.scheduler import Clock, load_scheduler_state, schedule_interval, utcnow
from backup_ledger.common.config import AgentConfig

log = logging.getLogger("backup_ledger.health")

OVERLAP_LIMIT = 3
_RUN_FIELDS = ("run_id", "status", "started_at", "ended_at", "error")
_UPLOAD_FIELDS = ("run_id", "at", "content_hash", "bytes")


# ------------------------------------------------------------------ state normalisation


def _get(obj: Any, key: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, Mapping):
        return obj.get(key)
    return getattr(obj, key, None)


def _dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def _plain(obj: Any, fields: tuple[str, ...]) -> dict[str, Any] | None:
    """Only the whitelisted fields, JSON-friendly. No object keys, no file names."""
    if obj is None:
        return None
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        obj = dataclasses.asdict(obj)
    elif hasattr(obj, "model_dump"):
        obj = obj.model_dump()
    out: dict[str, Any] = {}
    for name in fields:
        value = _get(obj, name)
        out[name] = value.isoformat() if isinstance(value, datetime) else value
    return out


def format_age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 3600:
        return f"{max(1, seconds // 60)}m" if seconds >= 60 else f"{seconds}s"
    if seconds < 2 * 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


# ----------------------------------------------------------------------------- verdict


@dataclasses.dataclass
class Verdict:
    ok: bool
    reason: str


def compute_verdict(
    config: AgentConfig,
    state: Any,
    *,
    now: datetime,
    started_at: datetime,
    overlaps: int = 0,
) -> Verdict:
    """The §4.8 rules. ``state`` is an ``AgentState`` (or anything with the same fields)."""
    shortest, longest = schedule_interval(config.schedule)
    if config.health.max_age == "auto":
        max_age = 2 * longest if longest else config.upload.max_upload_age
    else:
        max_age = int(config.health.max_age)
    max_upload_age = config.upload.max_upload_age + longest

    last_run = _get(state, "last_run")
    last_upload = _get(state, "last_upload")
    status = _get(last_run, "status")

    if last_run is None or status is None:
        if (now - started_at).total_seconds() <= max_age:
            return Verdict(False, "starting")
        return Verdict(False, f"no run for {format_age((now - started_at).total_seconds())}")

    if status == "failed":
        return Verdict(False, f"last run failed: {_get(last_run, 'error') or 'unknown error'}")

    if status in ("uploaded", "unchanged"):
        ended = _dt(_get(last_run, "ended_at")) or _dt(_get(last_run, "started_at"))
        if ended is not None and (now - ended).total_seconds() > max_age:
            return Verdict(False, f"last success {format_age((now - ended).total_seconds())} ago")
    elif status == "running":
        began = _dt(_get(last_run, "started_at"))
        if began is not None and (now - began).total_seconds() > max_age:
            return Verdict(False, f"run going for {format_age((now - began).total_seconds())}")
    else:
        return Verdict(False, f"last run {status}")

    uploaded_at = _dt(_get(last_upload, "at"))
    reference = uploaded_at or started_at
    if (now - reference).total_seconds() > max_upload_age:
        return Verdict(False, f"no upload for {format_age((now - reference).total_seconds())}")

    if overlaps >= OVERLAP_LIMIT:
        return Verdict(False, f"{overlaps} overlapping runs")
    return Verdict(True, "ok")


# ------------------------------------------------------------------------------ server


class HealthServer:
    def __init__(
        self,
        config: AgentConfig,
        state_dir: Path,
        *,
        version: str,
        revision: str | None = None,
        load_state: Callable[[Path], Any],
        outbox_depth: Callable[[], int] = lambda: 0,
        clock: Clock = utcnow,
        started_at: datetime | None = None,
        port: int | None = None,
        host: str = "0.0.0.0",  # noqa: S104 - the container's own network namespace
    ) -> None:
        self.config = config
        self.state_dir = Path(state_dir)
        self.version = version
        self.revision = revision
        self.load_state = load_state
        self.outbox_depth = outbox_depth
        self.clock = clock
        self.started_at = started_at or clock()
        self._bind = (host, config.health.port if port is None else port)
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # -- document building

    def _snapshot(self) -> tuple[Verdict, dict[str, Any]]:
        try:
            state = self.load_state(self.state_dir)
        except Exception as exc:
            log.warning("cannot read state: %s", type(exc).__name__)
            state = None
        sched = load_scheduler_state(self.state_dir)
        verdict = compute_verdict(
            self.config,
            state,
            now=self.clock(),
            started_at=self.started_at,
            overlaps=sched.consecutive_overlaps,
        )
        status = {
            "healthy": verdict.ok,
            "reason": verdict.reason,
            "job": self.config.job,
            "version": self.version,
            "revision": self.revision,
            "last_run": _plain(_get(state, "last_run"), _RUN_FIELDS),
            "last_upload": _plain(_get(state, "last_upload"), _UPLOAD_FIELDS),
            "next_run_at": sched.next_run_at,
            "overlaps": {
                "consecutive": sched.consecutive_overlaps,
                "last_at": sched.last_overlap_at,
            },
            "outbox_depth": self._safe_depth(),
        }
        return verdict, status

    def _safe_depth(self) -> int:
        try:
            return int(self.outbox_depth())
        except Exception:
            return 0

    def healthz(self) -> tuple[int, str]:
        verdict, _ = self._snapshot()
        return (200, "ok") if verdict.ok else (503, verdict.reason)

    def status(self) -> tuple[int, str]:
        verdict, document = self._snapshot()
        return (200 if verdict.ok else 503), json.dumps(document, default=str, indent=2)

    # -- lifecycle

    @property
    def port(self) -> int:
        if self._httpd is None:
            raise RuntimeError("health server is not running")
        return int(self._httpd.server_address[1])

    def start(self) -> None:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - http.server API
                path = self.path.split("?", 1)[0]
                if path == "/healthz":
                    code, body = owner.healthz()
                    ctype = "text/plain; charset=utf-8"
                elif path == "/status":
                    code, body = owner.status()
                    ctype = "application/json"
                else:
                    code, body, ctype = 404, "not found", "text/plain; charset=utf-8"
                payload = (body + ("\n" if ctype.startswith("text") else "")).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                log.debug("http: " + format, *args)

        self._httpd = ThreadingHTTPServer(self._bind, Handler)
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, name="health-http", daemon=True
        )
        self._thread.start()
        log.info("health endpoint on port %d", self.port)

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


def healthcheck_cli(port: int, *, timeout: float = 5.0) -> int:
    """GET the local ``/healthz``: print the body, return 0 on 200 and 1 otherwise."""
    url = f"http://127.0.0.1:{port}/healthz"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310
            body = response.read().decode(errors="replace").strip()
            print(body)
            return 0 if response.status == 200 else 1
    except urllib.error.HTTPError as exc:
        print(exc.read().decode(errors="replace").strip())
        return 1
    except Exception as exc:
        print(f"unreachable: {type(exc).__name__}")
        return 1
