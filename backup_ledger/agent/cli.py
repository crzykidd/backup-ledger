"""``backup-ledger-agent`` command line (design §4.9)."""

import argparse
import sys
from collections.abc import Sequence

from backup_ledger.common.config import AgentConfig
from backup_ledger.common.errors import ConfigError
from backup_ledger.common.loader import config_path_from_env, dump_config, load_config
from backup_ledger.common.version import get_version

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_NOT_IMPLEMENTED = 70  # EX_SOFTWARE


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
    sub.add_parser("healthcheck", help="exit 0 if the running agent is healthy")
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


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.command == "version":
        print(get_version())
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

    print(
        f"'{args.command}' is not implemented in this build (part 3 of the 0.1 build)",
        file=sys.stderr,
    )
    return EXIT_NOT_IMPLEMENTED


if __name__ == "__main__":
    sys.exit(main())
