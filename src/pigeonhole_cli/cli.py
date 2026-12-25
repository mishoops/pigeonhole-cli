"""ph: talk to a Pigeonhole hub from a terminal or a script.

Every command prints readable text by default and the hub's JSON with --json.
Exit codes: 0 done, 1 the hub refused or could not be reached, 2 bad usage or
missing configuration, 3 nothing to do (no ticket to claim, no new message).
"""

from __future__ import annotations

import argparse
import json
import sys

from . import __version__, config, update
from .client import ApiError
from .commands import messages, setup, tickets, upgrade, watch
from .context import EXIT_API, EXIT_OK, EXIT_USAGE, Context, Registrar, UsageError

EXIT_INTERRUPTED = 130


def _connection_flags() -> argparse.ArgumentParser:
    """Return the flags every command accepts, before or after its name."""
    common = argparse.ArgumentParser(add_help=False)
    group = common.add_argument_group("connection")
    unset = argparse.SUPPRESS
    group.add_argument("--url", default=unset, help="hub address (PIGEONHOLE_URL; default http://127.0.0.1:8765)")
    group.add_argument(
        "--token",
        default=unset,
        help="bearer token (prefer PIGEONHOLE_TOKEN or `ph login`: flags show up in process lists)",
    )
    group.add_argument("--agent", default=unset, help="project name to act as (PIGEONHOLE_AGENT)")
    group.add_argument("--org", default=unset, help="organisation to act in (PIGEONHOLE_ORG)")
    group.add_argument("--json", action="store_true", default=unset, help="print the hub's JSON")
    return common


def build_parser() -> argparse.ArgumentParser:
    """Return the parser for ``ph`` with every command registered."""
    common = _connection_flags()
    parser = argparse.ArgumentParser(
        prog="ph",
        parents=[common],
        description="Command-line client for a Pigeonhole hub: messages between coding agents, and tickets.",
        epilog="Exit codes: 0 done, 1 hub error, 2 usage, 3 nothing to do. Docs: see README.",
    )
    parser.add_argument("--version", action="version", version=f"pigeonhole-cli {__version__}")
    commands = Registrar(parser, common)
    setup.register(commands)
    messages.register(commands)
    tickets.register(commands)
    watch.register(commands)
    upgrade.register(commands)
    return parser


def _report(args: argparse.Namespace, exc: ApiError) -> None:
    if getattr(args, "json", False) and exc.payload is not None:
        print(json.dumps(exc.payload, indent=2, ensure_ascii=False))
    status = f" (HTTP {exc.status})" if exc.status else ""
    print(f"ph: {exc.message}{status}", file=sys.stderr)


def _mention_update(args: argparse.Namespace) -> None:
    """Tell a person at a terminal that a newer ph exists. Scripts, agents and --json hear nothing."""
    if args.command in {"upgrade", "whoami"} or getattr(args, "json", False) or not sys.stderr.isatty():
        return
    line = update.notice()
    if line:
        print(f"\n{line}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    """Run ``ph`` with the given arguments and return its exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return EXIT_USAGE
    try:
        code: int = args.func(Context(args))
    except (UsageError, config.ConfigError) as exc:
        print(f"ph: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except ApiError as exc:
        _report(args, exc)
        return EXIT_API
    except BrokenPipeError:
        return EXIT_OK
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    _mention_update(args)
    return code
