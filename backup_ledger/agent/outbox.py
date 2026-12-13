"""Report outbox sender (design §5.4).

Final reports are written to the outbox by the run; this thread delivers them. A report
failure never changes a run's result and never delays it: the run only writes a file.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backup_ledger.common.config import AgentConfig

log = logging.getLogger("backup_ledger.outbox")

REPORTS_PATH = "/api/v1/reports"
MAX_FILES = 200
MAX_AGE_S = 7 * 86400
BACKOFF_START_S = 30
BACKOFF_CAP_S = 3600
IDLE_POLL_S = 15
LOG_426_EVERY_S = 3600
SEND_NOW_TIMEOUT_S = 3
_BODY_LOG_LIMIT = 200


def _redact(text: str, secrets: list[str]) -> str:
    try:
        from backup_ledger.common.redaction import redact
    except ImportError:
        redact = None  # type: ignore[assignment]
    if redact is not None:
        try:
            text = redact(text, secrets)
        except Exception:  # noqa: S110 - fall through to the local scrub below
            pass
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


def _post(url: str, token: str, body: bytes, timeout: float) -> tuple[int, bytes]:
    """POST JSON. Returns ``(status, response body)``; raises only for network errors."""
    request = urllib.request.Request(  # noqa: S310 - scheme validated by the config
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "backup-ledger-agent",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return response.status, response.read(65536)
    except urllib.error.HTTPError as exc:
        try:
            data = exc.read(65536)
        except Exception:
            data = b""
        return exc.code, data


def reports_url(base: str) -> str:
    return base.rstrip("/") + REPORTS_PATH


def send_now(config: AgentConfig, environ: Mapping[str, str], report: Any) -> None:
    """One best-effort POST (the ``running`` report). Never raises, never retries."""
    try:
        if config.report is None:
            return
        token = environ.get(config.report.token_env)
        if not token:
            return
        if hasattr(report, "model_dump"):
            report = report.model_dump(mode="json")
        body = json.dumps(report, default=str).encode()
        timeout = min(float(config.report.timeout), SEND_NOW_TIMEOUT_S)
        _post(reports_url(config.report.url), token, body, timeout)
    except Exception as exc:
        log.debug("running report not sent: %s", type(exc).__name__)


@dataclass
class _Backoff:
    failures: int = 0
    next_at: float = 0.0


class OutboxSender:
    def __init__(
        self,
        directory: Path,
        config: AgentConfig,
        environ: Mapping[str, str],
        *,
        clock: Callable[[], float] = time.time,
        post: Callable[[str, str, bytes, float], tuple[int, bytes]] = _post,
    ) -> None:
        self.directory = Path(directory)
        self.config = config
        self.environ = environ
        self.clock = clock
        self._post = post
        self._backoff: dict[str, _Backoff] = {}
        self._last_426_log = 0.0
        self._warned_no_token = False
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    # -- inspection

    def files(self) -> list[Path]:
        """Outbox files, oldest first."""
        try:
            entries = [p for p in self.directory.glob("*.json") if p.is_file()]
        except OSError:
            return []

        def key(path: Path) -> tuple[float, str]:
            try:
                return path.stat().st_mtime, path.name
            except OSError:
                return 0.0, path.name

        return sorted(entries, key=key)

    def depth(self) -> int:
        return len(self.files())

    # -- housekeeping

    def enforce_limits(self, *, expire: bool = True) -> None:
        now = self.clock()
        files = self.files()
        if expire:
            for path in list(files):
                try:
                    age = now - path.stat().st_mtime
                except OSError:
                    continue
                if age > MAX_AGE_S:
                    log.warning("dropping %s: older than 7 days and never delivered", path.name)
                    self._remove(path)
                    files.remove(path)
        for path in files[: max(0, len(files) - MAX_FILES)]:
            log.warning("dropping %s: outbox holds more than %d reports", path.name, MAX_FILES)
            self._remove(path)

    def _remove(self, path: Path) -> None:
        try:
            path.unlink()
        except OSError:
            pass
        self._backoff.pop(path.name, None)

    # -- sending

    def process_once(self) -> int:
        """One pass over the outbox. Returns the number of reports delivered."""
        self.enforce_limits(expire=self.config.report is not None)
        report = self.config.report
        if report is None:
            return 0
        token = self.environ.get(report.token_env)
        if not token:
            if not self._warned_no_token:
                log.warning(
                    "report token variable %s is not set: reports stay queued", report.token_env
                )
                self._warned_no_token = True
            return 0
        url = reports_url(report.url)
        delivered = 0
        for path in self.files():
            if self._stop.is_set():
                break
            state = self._backoff.setdefault(path.name, _Backoff())
            if self.clock() < state.next_at:
                continue
            try:
                body = path.read_bytes()
                status, response = self._post(url, token, body, float(report.timeout))
            except OSError as exc:
                self._fail(path, state, f"{type(exc).__name__}", token)
                continue
            except Exception as exc:
                self._fail(path, state, type(exc).__name__, token)
                continue
            if 200 <= status < 300 or status == 409:
                self._remove(path)
                delivered += 1
                log.info("report %s delivered (HTTP %d)", path.stem, status)
            elif status == 426:
                self._log_426(path, response, body)
                self._schedule_retry(state)
            else:
                text = _redact(response.decode(errors="replace")[:_BODY_LOG_LIMIT], [token])
                self._fail(path, state, f"HTTP {status} {text}".strip(), token)
        return delivered

    def _schedule_retry(self, state: _Backoff) -> None:
        delay = min(BACKOFF_CAP_S, BACKOFF_START_S * (2**state.failures))
        state.failures += 1
        state.next_at = self.clock() + delay

    def _fail(self, path: Path, state: _Backoff, why: str, token: str) -> None:
        self._schedule_retry(state)
        log.warning(
            "report %s not delivered (%s); retry in %ds",
            path.stem,
            _redact(why, [token]),
            int(state.next_at - self.clock()),
        )

    def _log_426(self, path: Path, response: bytes, body: bytes) -> None:
        now = self.clock()
        if now - self._last_426_log < LOG_426_EVERY_S and self._last_426_log:
            return
        self._last_426_log = now
        low = high = "?"
        sent: Any = "?"
        try:
            accepts = json.loads(response).get("accepts", {})
            low, high = accepts.get("min", "?"), accepts.get("max", "?")
        except (ValueError, AttributeError):
            pass
        try:
            sent = json.loads(body).get("api_revision", "?")
        except (ValueError, AttributeError):
            pass
        log.warning("server accepts revisions %s-%s, agent sends %s", low, high, sent)

    # -- thread

    def wake(self) -> None:
        """Try again now (a run just wrote a report)."""
        self._wake.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.process_once()
            except Exception:
                log.exception("outbox pass failed")
            self._wake.wait(IDLE_POLL_S)
            self._wake.clear()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="outbox", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
