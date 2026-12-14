"""``backup-ledger-agent`` command line (design §4.9)."""

import argparse
import logging
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from backup_ledger.common.config import AgentConfig
from backup_ledger.common.errors import ConfigError
from backup_ledger.common.loader import config_path_from_env, dump_config, load_config
from backup_ledger.common.version import version_string

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_FAILED = 1
EXIT_KEYCHECK_WARNINGS = 3
EXIT_LOCKED = 75  # EX_TEMPFAIL
DEFAULT_STATE_DIR = "/state"
DEFAULT_HEALTH_PORT = 8080
FLUSH_TIMEOUT_S = 5.0


def state_dir_from_env(environ: dict[str, str] | os._Environ[str] = os.environ) -> Path:
    return Path(environ.get("BL_STATE_DIR") or DEFAULT_STATE_DIR)


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
        force=True,
    )


def _config_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--config",
        metavar="PATH",
        help="agent config file (default: $BL_CONFIG, else /config/agent.yml)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="backup-ledger-agent", description="backup-ledger agent: collect, encrypt, upload."
    )
    parser.add_argument(
        "--version", action="version", version=f"backup-ledger-agent {version_string()}"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    config = sub.add_parser("config", help="inspect the agent config")
    config_sub = config.add_subparsers(dest="config_command", required=True)
    validate = config_sub.add_parser("validate", help="check the config; exit 2 on errors")
    _config_arg(validate)
    show = config_sub.add_parser("show", help="print the expanded, validated config as YAML")
    _config_arg(show)

    run = sub.add_parser("run", help="run one backup and exit")
    run.add_argument("--once", action="store_true", required=True, help="run a single backup")
    _config_arg(run)
    serve = sub.add_parser("serve", help="run the built-in scheduler")
    _config_arg(serve)
    keycheck = sub.add_parser(
        "keycheck", help="check that each tier's write key is write-only; exit 3 on warnings"
    )
    _config_arg(keycheck)
    check = sub.add_parser(
        "check",
        help="read-only preflight of the sources; exit 3 on warnings, 1 on failures",
    )
    check.add_argument("--source", metavar="NAME", help="check only this source")
    _config_arg(check)
    health = sub.add_parser("healthcheck", help="exit 0 if the running agent is healthy")
    _config_arg(health)
    sub.add_parser("version", help="print the version")
    return parser


def _load(args: argparse.Namespace) -> AgentConfig | None:
    path = args.config or config_path_from_env()
    try:
        config = load_config(path)
    except ConfigError as exc:
        print(f"config invalid ({len(exc.errors)} problem(s)):", file=sys.stderr)
        for error in exc.errors:
            print(f"  - {error}", file=sys.stderr)
        return None
    for warning in config.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    return config


def _flush_outbox(config: AgentConfig, state_dir: Path) -> None:
    """One best-effort send per queued report, short timeout. Never raises."""
    try:
        from backup_ledger.agent.outbox import OutboxSender, _post
        from backup_ledger.common.report import outbox_dir

        def post(url: str, token: str, body: bytes, timeout: float) -> tuple[int, bytes]:
            return _post(url, token, body, min(timeout, FLUSH_TIMEOUT_S))

        OutboxSender(outbox_dir(state_dir), config, os.environ, post=post).process_once()
    except Exception as exc:  # noqa: BLE001 - reports are best-effort
        print(f"warning: could not send queued reports ({type(exc).__name__})", file=sys.stderr)


def _state_dir_problem() -> str | None:
    """Startup check shared by ``run --once`` and ``serve`` (not ``config validate``)."""
    from backup_ledger.common.state import check_state_dir_writable

    return check_state_dir_writable(state_dir_from_env())


def _cmd_run(config: AgentConfig) -> int:
    from backup_ledger.agent.outbox import send_now
    from backup_ledger.agent.run import RunLocked, run_once
    from backup_ledger.agent.sources._util import ensure_non_dumpable
    from backup_ledger.common.units import format_duration

    try:
        ensure_non_dumpable()
    except Exception as exc:  # noqa: BLE001 - hardening, not a reason to skip a backup
        print(
            f"warning: could not mark the process non-dumpable ({type(exc).__name__})",
            file=sys.stderr,
        )
    state_dir = state_dir_from_env()
    try:
        result = run_once(
            config,
            os.environ,
            state_dir=state_dir,
            on_start=lambda report: send_now(config, os.environ, report),
        )
    except RunLocked:
        print("another run is in progress", file=sys.stderr)
        return EXIT_LOCKED
    _flush_outbox(config, state_dir)
    seconds = max(0, int((result.ended_at - result.started_at).total_seconds()))
    tiers = ",".join(u["tier"] for u in result.uploads) or "-"
    line = (
        f"{result.status}: tiers={tiers} bytes={result.bundle_bytes or 0} "
        f"duration={format_duration(seconds)}"
    )
    if result.error:
        line += f" error={result.error}"
    print(line)
    return EXIT_OK if result.exit_code == 0 else EXIT_FAILED


def _cmd_keycheck(config: AgentConfig) -> int:
    from backup_ledger.agent.keycheck import CALLS_PER_TIER, check_keys

    warnings = check_keys(config, os.environ)
    for warning in warnings:
        print(f"warning: {warning}")
    if warnings:
        return EXIT_KEYCHECK_WARNINGS
    tiers = len(config.destination.tiers.configured())
    print(f"all write keys are write-only ({tiers} tiers, {tiers * CALLS_PER_TIER} calls denied)")
    return EXIT_OK


def _cmd_check(config: AgentConfig, only: str | None) -> int:
    from backup_ledger.agent.check import FAIL, WARN, check_sources, exit_status, format_result

    try:
        results = check_sources(config, os.environ, only=only, state_dir=state_dir_from_env())
    except KeyError:
        print(f"no source named '{only}' in the config", file=sys.stderr)
        return EXIT_CONFIG
    for result in results:
        for line in format_result(result):
            print(line)
    counts = {s: sum(r.status == s for r in results) for s in ("OK", WARN, FAIL)}
    print(f"{counts['OK']} ok, {counts[WARN]} warning(s), {counts[FAIL]} failure(s)")
    status = exit_status(results)
    if status == FAIL:
        return EXIT_FAILED
    return EXIT_KEYCHECK_WARNINGS if status == WARN else EXIT_OK


def _cmd_healthcheck(args: argparse.Namespace) -> int:
    from backup_ledger.agent.health import healthcheck_cli

    port = None
    try:
        port = load_config(args.config or config_path_from_env()).health.port
    except ConfigError:
        pass
    if port is None:
        try:
            port = int(os.environ.get("HEALTH_PORT", DEFAULT_HEALTH_PORT))
        except ValueError:
            port = DEFAULT_HEALTH_PORT
    return healthcheck_cli(port)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.command == "version":
        print(version_string())
        return EXIT_OK

    if args.command == "config":
        config = _load(args)
        if config is None:
            return EXIT_CONFIG
        if args.config_command == "validate":
            print(f"config ok: job '{config.job}', {len(config.sources)} source(s)")
        else:
            print(dump_config(config), end="")
        return EXIT_OK

    if args.command == "healthcheck":
        return _cmd_healthcheck(args)

    config = _load(args)
    if config is None:
        return EXIT_CONFIG
    _setup_logging(config.log.level)
    if args.command in ("run", "serve"):
        problem = _state_dir_problem()
        if problem:
            print(f"error: {problem}", file=sys.stderr)
            return EXIT_FAILED
    if args.command == "run":
        logging.getLogger("backup_ledger.cli").info(
            "backup-ledger agent %s: job=%s run --once", version_string(), config.job
        )
        return _cmd_run(config)
    if args.command == "keycheck":
        return _cmd_keycheck(config)
    if args.command == "check":
        return _cmd_check(config, args.source)
    if args.command == "serve":
        from backup_ledger.agent.service import serve

        return serve(config, os.environ, state_dir_from_env())
    raise AssertionError(args.command)  # argparse rejects anything else


if __name__ == "__main__":
    sys.exit(main())
