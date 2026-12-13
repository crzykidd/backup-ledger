"""Pure decision logic for the server: verification, status, schedule, health, alerts.

Nothing here imports Flask or SQLAlchemy. Only ``listing`` and the alert channel
senders perform I/O.
"""
