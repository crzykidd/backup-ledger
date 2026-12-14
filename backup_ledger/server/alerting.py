"""Alert channels from ``server.yml`` and delivery bookkeeping (design §6.6).

The state machine and the senders are in ``logic.alerts``; this module builds channels
from the settings (secrets come from env), sends, and stores ``alert_events``.
Channel labels show the URL's host only: ntfy topics and webhook paths can be secret.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from backup_ledger.server.config import NtfyAlert, Settings, WebhookAlert
from backup_ledger.server.logic import alerts as logic_alerts
from backup_ledger.server.logic.alerts import AlertAction, Channel, SendResult
from backup_ledger.server.models import AlertEvent

log = logging.getLogger(__name__)

Sender = Callable[..., SendResult]


def url_host(url: str) -> str:
    return urlsplit(url).hostname or "unknown host"


def channel_label(kind: str, url: str) -> str:
    return f"{kind} {url_host(url)}"[:64]


def build_channels(settings: Settings) -> list[Channel]:
    channels: list[Channel] = []
    for alert in settings.config.alerts:
        if isinstance(alert, NtfyAlert):
            token = settings.environ.get(alert.token_env) if alert.token_env else None
            channels.append(
                logic_alerts.NtfyChannel(
                    alert.url, token or None, name=channel_label("ntfy", alert.url)
                )
            )
        elif isinstance(alert, WebhookAlert):
            secret = settings.environ.get(alert.secret_env) if alert.secret_env else None
            channels.append(
                logic_alerts.WebhookChannel(
                    alert.url, secret or None, name=channel_label("webhook", alert.url)
                )
            )
    return channels


def redact(text: str, settings: Settings) -> str:
    for secret in settings.secret_values():
        text = text.replace(secret, "[REDACTED]")
    return text


def server_url(settings: Settings) -> str:
    return settings.base_url or ""


def record_event(
    db: Session,
    action: AlertAction,
    job_id: int | None,
    channel: str | None,
    result: SendResult | None,
    note: str = "",
) -> AlertEvent:
    detail = f"{action.event}: {action.reason}"
    if result is not None and not result.ok:
        detail += f" [send failed: {result.error}]"
    elif note:
        detail += f" [{note}]"
    event = AlertEvent(
        job_id=job_id,
        kind=action.kind,
        state=action.state,
        sent_at=action.at,
        channel=channel,
        detail=detail[:2000],
    )
    db.add(event)
    return event


def deliver(
    db: Session,
    settings: Settings,
    action: AlertAction,
    job_id: int | None,
    *,
    channels: Sequence[Channel] | None = None,
    sender: Sender | None = None,
) -> list[SendResult]:
    """Send ``action`` on every channel and store one ``alert_events`` row per channel.

    With no channel configured one row is stored with ``channel`` empty, so the Alerts
    page still shows what would have been sent.
    """
    chans = list(channels if channels is not None else build_channels(settings))
    send = sender or logic_alerts.send
    if not chans:
        record_event(db, action, job_id, None, None, "no alert channel configured")
        return []
    results = []
    for chan in chans:
        result = send(chan, action, server_url(settings))
        record_event(db, action, job_id, chan.name, result)
        results.append(result)
    return results
