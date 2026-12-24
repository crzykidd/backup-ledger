"""Alert state machine and channels (design §6.6).

State machine, per ``(job, kind)``: ok -> failing sends one ``alert``; while failing a
``reminder`` goes out every ``realert_interval`` (default 24 h); failing -> ok sends one
``recovery``. Pure: previous state + current status in, actions + new state out.
``warning`` (size anomalies, issue #15) alerts once when it appears, at low priority,
and sends no reminders: it is not a health failure.

Webhook requests carry ``X-Backup-Ledger-Timestamp`` (Unix seconds at send time) and, with
a secret, ``X-Backup-Ledger-Signature: sha256=<HMAC-SHA256 over "<timestamp>.<body>">``.

Channels send with ``urllib.request`` and a timeout. A failure is returned as a
``SendResult``, never raised, and secrets (HMAC secret, bearer token, the channel URL,
which may embed a topic) are never logged.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .status import (
    FAILED,
    MISSED,
    NOT_VERIFIED,
    OVERLAP,
    REVISION,
    STALE,
    TAMPER,
    VERIFICATION_FAILING,
    WARNING,
    JobStatus,
)

log = logging.getLogger("backup_ledger.server.alerts")

KINDS = (
    FAILED,
    MISSED,
    NOT_VERIFIED,
    TAMPER,
    STALE,
    OVERLAP,
    REVISION,
    VERIFICATION_FAILING,
    WARNING,
)
DEFAULT_REALERT_INTERVAL = timedelta(hours=24)
HIGH_PRIORITY_KINDS = (TAMPER, FAILED, MISSED)
LOW_PRIORITY_KINDS = (WARNING,)
NO_REMINDER_KINDS = (WARNING,)  # not a health failure: one alert when it appears
DEFAULT_TIMEOUT = 10.0

EVENT_ALERT = "alert"
EVENT_REMINDER = "reminder"
EVENT_RECOVERY = "recovery"
EVENT_TEST = "test"

SIGNATURE_HEADER = "X-Backup-Ledger-Signature"
TIMESTAMP_HEADER = "X-Backup-Ledger-Timestamp"


# --- state machine ---------------------------------------------------------------------


@dataclass(frozen=True)
class AlertState:
    failing: bool = False
    last_sent_at: datetime | None = None  # last alert or reminder
    reason: str = ""


@dataclass(frozen=True)
class AlertAction:
    event: str  # alert | reminder | recovery | test
    job: str
    kind: str
    state: str  # failing | ok
    reason: str
    at: datetime


def step(
    job: str,
    kind: str,
    prev: AlertState | None,
    reason: str | None,
    now: datetime,
    realert_interval: timedelta = DEFAULT_REALERT_INTERVAL,
) -> tuple[AlertAction | None, AlertState]:
    """One transition. ``reason`` is the failing reason, or ``None`` when the kind is ok."""
    prev = prev or AlertState()
    if reason is not None:
        if not prev.failing:
            return (
                AlertAction(EVENT_ALERT, job, kind, "failing", reason, now),
                AlertState(True, now, reason),
            )
        if kind not in NO_REMINDER_KINDS and (
            prev.last_sent_at is None or now - prev.last_sent_at >= realert_interval
        ):
            return (
                AlertAction(EVENT_REMINDER, job, kind, "failing", reason, now),
                AlertState(True, now, reason),
            )
        return None, AlertState(True, prev.last_sent_at, reason)
    if prev.failing:
        return (
            AlertAction(EVENT_RECOVERY, job, kind, "ok", f"{kind} cleared", now),
            AlertState(False, None, ""),
        )
    return None, prev


def evaluate_alerts(
    job: str,
    previous: Mapping[str, AlertState],
    status: JobStatus,
    now: datetime,
    realert_interval: timedelta = DEFAULT_REALERT_INTERVAL,
) -> tuple[list[AlertAction], dict[str, AlertState]]:
    """Run every kind for a job. Returns ``(actions to send, new state per kind)``."""
    active = {c.kind: c.reason for c in status.conditions if c.kind in KINDS}
    actions: list[AlertAction] = []
    new_states: dict[str, AlertState] = {}
    for kind in sorted(set(KINDS) | set(previous)):
        action, state = step(job, kind, previous.get(kind), active.get(kind), now, realert_interval)
        if action is not None:
            actions.append(action)
        if state.failing or kind in previous:
            new_states[kind] = state
    return actions, new_states


# --- channels --------------------------------------------------------------------------


@dataclass(frozen=True)
class WebhookChannel:
    url: str = field(repr=False)
    secret: str | None = field(default=None, repr=False)
    timeout: float = DEFAULT_TIMEOUT
    name: str = "webhook"


@dataclass(frozen=True)
class NtfyChannel:
    url: str = field(repr=False)
    token: str | None = field(default=None, repr=False)
    timeout: float = DEFAULT_TIMEOUT
    name: str = "ntfy"


Channel = WebhookChannel | NtfyChannel


@dataclass(frozen=True)
class SendResult:
    channel: str
    ok: bool
    error: str | None = None  # error class and HTTP status only, no URL or secrets


def webhook_payload(action: AlertAction, server_url: str) -> dict[str, str]:
    return {
        "event": action.event,
        "job": action.job,
        "kind": action.kind,
        "state": action.state,
        "reason": action.reason,
        "at": action.at.isoformat(),
        "server_url": server_url,
    }


def sign_body(secret: str, timestamp: int | str, body: bytes) -> str:
    """``sha256=`` + HMAC-SHA256 over ``"<timestamp>.<body>"``.

    The timestamp (also sent in ``X-Backup-Ledger-Timestamp``) is part of the signed
    message, so a captured request cannot be replayed with a fresh timestamp.
    """
    message = f"{timestamp}.".encode() + body
    return "sha256=" + hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def _header_safe(text: str) -> str:
    return " ".join(text.split()).encode("latin-1", "replace").decode("latin-1")


def build_webhook_request(
    channel: WebhookChannel, action: AlertAction, server_url: str, now_ts: float | None = None
) -> urllib.request.Request:
    body = json.dumps(webhook_payload(action, server_url), sort_keys=True).encode()
    ts = int(now_ts if now_ts is not None else time.time())
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "backup-ledger-server",
        TIMESTAMP_HEADER: str(ts),
    }
    if channel.secret:
        headers[SIGNATURE_HEADER] = sign_body(channel.secret, ts, body)
    url = channel.url
    return urllib.request.Request(url, data=body, headers=headers, method="POST")  # noqa: S310


def ntfy_priority(action: AlertAction) -> str:
    if action.event in (EVENT_ALERT, EVENT_REMINDER) and action.kind in HIGH_PRIORITY_KINDS:
        return "high"
    if action.kind in LOW_PRIORITY_KINDS:
        return "low"
    return "default"


def build_ntfy_request(
    channel: NtfyChannel, action: AlertAction, server_url: str
) -> urllib.request.Request:
    if action.event == EVENT_RECOVERY:
        title = f"{action.job}: recovered ({action.kind})"
        tags = "white_check_mark,backup-ledger"
    elif action.event == EVENT_TEST:
        title = "backup-ledger test alert"
        tags = "test_tube,backup-ledger"
    else:
        label = "reminder" if action.event == EVENT_REMINDER else "alert"
        title = f"{action.job}: {action.kind} {label}"
        tags = ("rotating_light" if action.kind == TAMPER else "warning") + ",backup-ledger"
    headers = {
        "Title": _header_safe(title),
        "Tags": tags,
        "Priority": ntfy_priority(action),
        "User-Agent": "backup-ledger-server",
    }
    if server_url:
        headers["Click"] = _header_safe(server_url)
    if channel.token:
        headers["Authorization"] = f"Bearer {channel.token}"
    return urllib.request.Request(  # noqa: S310
        channel.url, data=action.reason.encode(), headers=headers, method="POST"
    )


def _check_url(url: str) -> None:
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError("channel URL must be http or https")


def send(
    channel: Channel,
    action: AlertAction,
    server_url: str = "",
    *,
    opener: Callable[..., object] | None = None,
) -> SendResult:
    """Send one action. Never raises; failures come back in the result."""
    try:
        _check_url(channel.url)
        if isinstance(channel, WebhookChannel):
            request = build_webhook_request(channel, action, server_url)
        else:
            request = build_ntfy_request(channel, action, server_url)
        open_ = opener or urllib.request.urlopen
        response = open_(request, timeout=channel.timeout)
        close = getattr(response, "close", None)
        if close:
            close()
        return SendResult(channel.name, True)
    except urllib.error.HTTPError as exc:
        err = f"HTTP {exc.code}"
    except urllib.error.URLError as exc:
        err = f"URLError: {type(exc.reason).__name__}"
    except Exception as exc:
        err = type(exc).__name__
    log.warning("alert channel %s failed: %s", channel.name, err)
    return SendResult(channel.name, False, err)


def send_all(
    channels: Sequence[Channel],
    actions: Sequence[AlertAction],
    server_url: str = "",
    *,
    opener: Callable[..., object] | None = None,
) -> list[SendResult]:
    return [send(c, a, server_url, opener=opener) for a in actions for c in channels]


def send_test(
    channel: Channel,
    server_url: str = "",
    *,
    now: datetime,
    opener: Callable[..., object] | None = None,
) -> SendResult:
    """For ``alerts test``: one synthetic event on one channel."""
    action = AlertAction(
        EVENT_TEST, "test", "test", "test", "test alert from backup-ledger-server", now
    )
    return send(channel, action, server_url, opener=opener)
