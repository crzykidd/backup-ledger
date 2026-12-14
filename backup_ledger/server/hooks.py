"""Hooks from request handling into the background worker.

``on_report`` is called after a *final* report has been committed, ``request_verify``
after an admin action that should be re-evaluated soon. Both must return quickly and
never raise into the request: they only enqueue work for the worker thread
(``worker.Worker``), which registers itself here when it starts. Without a registered
worker (tests, the CLI) they do nothing.
"""

from __future__ import annotations

from collections.abc import Callable

_handler: Callable[[int], None] | None = None


def register(handler: Callable[[int], None] | None) -> None:
    """Set (or clear, with ``None``) the function that queues a verification for a job."""
    global _handler
    _handler = handler


def request_verify(job_id: int) -> None:
    """Ask the worker to verify ``job_id`` soon. No-op when no worker runs."""
    if _handler is not None:
        _handler(job_id)


def on_report(job_id: int, run_pk: int) -> None:  # noqa: ARG001 - run_pk kept for the API
    """A final report for ``job_id`` was stored as run ``run_pk``."""
    request_verify(job_id)
