"""``backup-ledger-server``: serve, migrations, report tokens and users."""

from __future__ import annotations

import argparse
import getpass
import logging
import sys
from collections.abc import Sequence

from sqlalchemy import select

from backup_ledger.common.errors import ConfigError
from backup_ledger.common.version import version_string
from backup_ledger.server import accounts, db, tokens
from backup_ledger.server.config import Settings
from backup_ledger.server.models import Job
from backup_ledger.server.passwords import Hasher

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_CONFIG = 78  # EX_CONFIG
CLI_ACTOR = "cli"


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="backup-ledger-server", description=__doc__)
    p.add_argument(
        "--version", action="version", version=f"backup-ledger-server {version_string()}"
    )
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("serve", help="run the server (waitress, single process)")
    s.add_argument("--host", default="0.0.0.0")  # noqa: S104 - container listens on all interfaces
    s.add_argument("--port", type=int, default=8080)
    s.add_argument("--threads", type=int, default=8)

    sub.add_parser("version", help="print the version")

    d = sub.add_parser("db", help="database migrations")
    dsub = d.add_subparsers(dest="db_command", required=True)
    dsub.add_parser("upgrade", help="migrate the database to the newest schema")
    dsub.add_parser("check", help="fail if the models and the migrations disagree")

    t = sub.add_parser("token", help="report tokens")
    tsub = t.add_subparsers(dest="token_command", required=True)
    tn = tsub.add_parser("new", help="mint a job's report token (creates the job if needed)")
    tn.add_argument("--job", required=True)
    tn.add_argument("--rotate", action="store_true", help="replace an existing active token")
    tr = tsub.add_parser("revoke", help="revoke a job's report token")
    tr.add_argument("--job", required=True)

    a = sub.add_parser("alerts", help="alert channels")
    asub = a.add_subparsers(dest="alerts_command", required=True)
    asub.add_parser("test", help="send a test alert on every configured channel")

    u = sub.add_parser("user", help="local user accounts")
    usub = u.add_subparsers(dest="user_command", required=True)
    uc = usub.add_parser("create", help="create a user (prompts for the password)")
    uc.add_argument("--admin", action="store_true", help="make the user an admin")
    uc.add_argument("name")
    ur = usub.add_parser("reset-password", help="set a user's password (prompts)")
    ur.add_argument("name")
    return p


def _prompt_password() -> tuple[str, str]:
    return getpass.getpass("Password: "), getpass.getpass("Confirm password: ")


def _session(settings: Settings):
    engine = db.make_engine(settings.db_url)
    db.upgrade(engine)
    return db.make_session_factory(engine)()


def cmd_token_new(settings: Settings, job_slug: str, rotate: bool) -> int:
    with _session(settings) as s:
        job = s.scalar(select(Job).where(Job.slug == job_slug))
        try:
            if job is None:
                job = tokens.create_job(s, job_slug, actor=CLI_ACTOR)
            elif tokens.active_token(s, job) is not None and not rotate:
                print(
                    f"error: job {job_slug!r} already has an active token; pass --rotate to "
                    "replace it (the old token stops working immediately)",
                    file=sys.stderr,
                )
                return EXIT_ERROR
            token = tokens.mint(s, job, actor=CLI_ACTOR)
        except tokens.TokenError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_ERROR
        s.commit()
    print(f"# report token for job {job_slug} (shown once; the server keeps only its hash)")
    print(f"BL_REPORT_TOKEN={token}")
    return EXIT_OK


def cmd_token_revoke(settings: Settings, job_slug: str) -> int:
    with _session(settings) as s:
        job = s.scalar(select(Job).where(Job.slug == job_slug))
        if job is None:
            print(f"error: no job named {job_slug!r}", file=sys.stderr)
            return EXIT_ERROR
        if not tokens.revoke(s, job, actor=CLI_ACTOR):
            print(f"job {job_slug} has no active token")
            return EXIT_OK
        s.commit()
    print(f"revoked the report token for job {job_slug}")
    return EXIT_OK


def cmd_user_create(settings: Settings, name: str, admin: bool) -> int:
    password, confirm = _prompt_password()
    with _session(settings) as s:
        try:
            accounts.create_user(
                s,
                Hasher(settings.argon2),
                name,
                password,
                confirm=confirm,
                role="admin" if admin else "viewer",
                actor=CLI_ACTOR,
            )
        except accounts.AccountError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_ERROR
        s.commit()
        if accounts.user_count(s) == 1:
            settings.setup_token_path.unlink(missing_ok=True)
    print(f"created {'admin' if admin else 'viewer'} {accounts.normalize_username(name)}")
    return EXIT_OK


def cmd_user_reset_password(settings: Settings, name: str) -> int:
    with _session(settings) as s:
        user = accounts.get_user(s, name)
        if user is None:
            print(f"error: no user named {name!r}", file=sys.stderr)
            return EXIT_ERROR
        password, confirm = _prompt_password()
        try:
            accounts.set_password(
                s,
                Hasher(settings.argon2),
                user,
                password,
                confirm=confirm,
                actor=CLI_ACTOR,
                action="user.password_reset",
            )
        except accounts.AccountError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_ERROR
        s.commit()
    print(f"password reset for {user.username}; their sessions were revoked")
    return EXIT_OK


def cmd_db(settings: Settings, sub: str) -> int:
    engine = db.make_engine(settings.db_url)
    db.upgrade(engine)
    if sub == "upgrade":
        print(f"database at revision {db.current_revision(engine)}")
        return EXIT_OK
    drift = db.schema_drift(engine)
    if drift:
        print("models and migrations disagree:", file=sys.stderr)
        for diff in drift:
            print(f"  {diff}", file=sys.stderr)
        return EXIT_ERROR
    print("no drift between models and migrations")
    return EXIT_OK


def cmd_alerts_test(settings: Settings) -> int:
    from datetime import UTC, datetime

    from backup_ledger.server import alerting
    from backup_ledger.server.logic import alerts as logic_alerts

    channels = alerting.build_channels(settings)
    if not channels:
        print("error: no alert channels are configured in server.yml", file=sys.stderr)
        return EXIT_ERROR
    failed = 0
    for channel in channels:
        result = logic_alerts.send_test(
            channel, alerting.server_url(settings), now=datetime.now(UTC)
        )
        if result.ok:
            print(f"ok      {channel.name}")
        else:
            failed += 1
            print(f"FAILED  {channel.name}: {result.error}", file=sys.stderr)
    return EXIT_ERROR if failed else EXIT_OK


# waitress (2.x+) clears X-Forwarded-* from peers it doesn't trust, and by default it
# trusts none, so the app's TrustedProxyMiddleware (BL_TRUSTED_PROXIES) would never see
# them. The middleware is the one owner of proxy-header trust: waitress passes the headers
# through untouched and the middleware ignores them unless the peer is a trusted proxy.
WAITRESS_OPTIONS: dict[str, object] = {
    "ident": "backup-ledger",
    "clear_untrusted_proxy_headers": False,
}


def cmd_serve(settings: Settings, host: str, port: int, threads: int) -> int:
    import waitress

    logging.getLogger(__name__).info("backup-ledger server %s starting", version_string())

    from backup_ledger.server.app import create_app
    from backup_ledger.server.worker import Worker

    app = create_app(settings)
    # The one background worker (verification, status, alerts, pruning). The server is a
    # single process, so there is exactly one of these.
    worker = Worker(settings, app.extensions["bl_sessionmaker"])
    worker.start()
    logging.getLogger(__name__).info("listening on %s:%d", host, port)
    try:
        waitress.serve(app, host=host, port=port, threads=threads, **WAITRESS_OPTIONS)
    finally:
        worker.stop()
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("alembic").setLevel(logging.WARNING)
    if args.command == "version":
        print(version_string())
        return EXIT_OK
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        for problem in exc.errors:
            print(f"config error: {problem}", file=sys.stderr)
        return EXIT_CONFIG
    if args.command == "serve":
        return cmd_serve(settings, args.host, args.port, args.threads)
    if args.command == "db":
        return cmd_db(settings, args.db_command)
    if args.command == "token":
        if args.token_command == "new":  # noqa: S105 - a subcommand name
            return cmd_token_new(settings, args.job, args.rotate)
        return cmd_token_revoke(settings, args.job)
    if args.command == "alerts":
        return cmd_alerts_test(settings)
    if args.command == "user":
        if args.user_command == "create":
            return cmd_user_create(settings, args.name, args.admin)
        return cmd_user_reset_password(settings, args.name)
    return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
