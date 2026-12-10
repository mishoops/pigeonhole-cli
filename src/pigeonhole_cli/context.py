"""What every command shares: exit codes, the resolved configuration, input and output."""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING, Any

from . import config
from .client import Client

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable

EXIT_OK = 0
EXIT_API = 1
EXIT_USAGE = 2
EXIT_EMPTY = 3

PRIORITIES = {"low": 0, "normal": 1, "high": 2, "urgent": 3}


class UsageError(Exception):
    """The command cannot run as typed, or lacks configuration."""


class Context:
    """One invocation: its arguments, configuration and hub client."""

    def __init__(self, args: argparse.Namespace) -> None:
        """Resolve the configuration from the parsed arguments."""
        self.args = args
        self.json = bool(getattr(args, "json", False))
        flags = {name: getattr(args, name, None) for name in ("url", "token", "agent", "org", "queue")}
        self.config = config.load(flags)
        self.client = Client(self.config.url, self.config.token, self.config.agent, self.config.org)

    def inbox(self, explicit: str | None = None) -> str:
        """Return the channel to read: the one given, else this project's inbox."""
        channel = explicit or self.config.own_inbox
        if not channel:
            raise UsageError(
                "which inbox? Pass a channel, or name this project: --agent NAME, "
                'PIGEONHOLE_AGENT, or "name" in .pigeonhole.json'
            )
        return channel

    def queue(self, explicit: str | None = None) -> str:
        """Return the ticket queue to use: the one given, else this project's."""
        queue = explicit or self.config.queue
        if not queue:
            raise UsageError('which queue? Pass --queue NAME, set PIGEONHOLE_QUEUE, or put "queue" in .pigeonhole.json')
        return queue

    def consumer(self) -> str | None:
        """Return the cursor name for reads and acknowledgements."""
        return getattr(self.args, "consumer", None) or self.config.agent

    def out(self, data: Any, text: str) -> None:
        """Print the hub's JSON with --json, the readable text otherwise."""
        if self.json:
            print(json.dumps(data, indent=2, ensure_ascii=False))
        elif text:
            print(text)


class Registrar:
    """Adds subcommands that all accept the connection flags."""

    def __init__(self, parser: argparse.ArgumentParser, common: argparse.ArgumentParser) -> None:
        """Attach the subcommand group to ``parser``."""
        self._sub = parser.add_subparsers(dest="command", metavar="COMMAND")
        self._common = common

    def add(self, name: str, handler: Callable[[Context], int], summary: str) -> argparse.ArgumentParser:
        """Register one subcommand and return its parser for further arguments."""
        parser = self._sub.add_parser(name, parents=[self._common], help=summary, description=summary)
        parser.set_defaults(func=handler)
        return parser


def read_text(value: str | None, what: str) -> str:
    """Return the text of an argument; ``-`` or nothing means standard input."""
    if value is None or value == "-":
        if sys.stdin.isatty():
            raise UsageError(f"{what}: pass it as an argument, or pipe it in")
        value = sys.stdin.read()
    if not value.strip():
        raise UsageError(f"{what} is empty")
    return value


def parse_content(text: str, *, as_json: bool) -> Any:
    """Return message content: the text itself, or its JSON value with --json-content."""
    if not as_json:
        return text
    try:
        return json.loads(text)
    except ValueError as exc:
        raise UsageError(f"--json-content: not valid JSON ({exc})") from exc


def unwrap_ticket(data: Any) -> dict[str, Any]:
    """Return the ticket from a reply that is either the ticket or wraps it."""
    if isinstance(data, dict):
        inner = data.get("ticket")
        return inner if isinstance(inner, dict) else data
    return {}
