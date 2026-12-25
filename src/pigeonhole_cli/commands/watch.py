"""The watch command: print a line the moment a message or a ticket event arrives."""

from __future__ import annotations

import json
import sys
import time
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from pigeonhole_cli.client import ApiError
from pigeonhole_cli.context import EXIT_EMPTY, EXIT_OK, Context, UsageError

if TYPE_CHECKING:
    from pigeonhole_cli.context import Registrar

POLL_SECONDS = 50.0
POLL_LIMIT_SECONDS = 55.0
TIMEOUT_MARGIN_SECONDS = 15
RETRY_FIRST_SECONDS = 5.0
RETRY_MAX_SECONDS = 60.0
TEXT_LIMIT = 120
STALE_CURSOR = "since_id_not_found:"
# Statuses worth waiting out: the hub is restarting, busy, or has no free stream.
RETRY_STATUSES = frozenset({0, HTTPStatus.REQUEST_TIMEOUT, HTTPStatus.TOO_MANY_REQUESTS})


def _one_line(value: Any) -> str:
    """Return other people's text as one short printable line."""
    text = " ".join(str(value or "").split())
    text = "".join(char for char in text if char.isprintable())
    return text if len(text) <= TEXT_LIMIT else text[: TEXT_LIMIT - 1] + "…"


def message_line(message: dict[str, Any]) -> str:
    """Return the line for one new message: where, from whom, about what."""
    kind = f" [{_one_line(message['type'])}]" if message.get("type") else ""
    subject = _one_line(message.get("subject")) or "(no subject)"
    return (
        f"message {message.get('channel')} from {_one_line(message.get('sender'))}{kind}: "
        f"{subject} ({message.get('id')})"
    )


def ticket_line(event: dict[str, Any]) -> str:
    """Return the line for one ticket event: which ticket, what happened, by whom."""
    return (
        f"ticket {event.get('key')} {_one_line(event.get('kind'))} by {_one_line(event.get('actor'))} "
        f"[{event.get('state')}]: {_one_line(event.get('title'))}"
    )


class Watcher:
    """Long-polls the hub for one project and remembers how far it has read."""

    def __init__(self, ctx: Context, channels: list[str], queue: str | None) -> None:
        """Start from the project's acknowledged position and the queue's present."""
        self.ctx = ctx
        self.channels = channels
        self.queue = queue
        self.cursors: dict[str, str] = {}
        self.since_seq: int | None = None

    def poll(self, timeout: float) -> list[tuple[str, dict[str, Any]]]:
        """Wait once and return what arrived as ``(kind, record)`` pairs.

        Raises:
            ApiError: the hub refused, or could not be reached.
        """
        params = {
            "channel": self.channels,
            "since_id": list(self.cursors.values()),
            "queue": self.queue,
            "since_seq": self.since_seq,
            "consumer_id": self.ctx.consumer(),
            "timeout_seconds": timeout,
        }
        data = self.ctx.client.request("GET", "/api/watch", params=params, timeout=timeout + TIMEOUT_MARGIN_SECONDS)
        if not isinstance(data, dict):
            raise ApiError(0, "the hub's reply to /api/watch is not an object")
        found = self._messages(data) + self._ticket_events(data)
        gone = {str(note)[len(STALE_CURSOR) :] for note in data.get("warnings") or []}
        self.cursors = {channel: seen for channel, seen in self.cursors.items() if seen not in gone}
        return found

    def _messages(self, data: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        messages = data.get("messages") or []
        for message in messages:
            self.cursors[str(message.get("channel"))] = str(message.get("id"))
        return [("message", message) for message in messages]

    def _ticket_events(self, data: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        if data.get("last_event_seq") is not None:
            self.since_seq = int(data["last_event_seq"])
        own = None if self.ctx.args.all else self.ctx.config.agent
        return [("ticket", event) for event in data.get("ticket_events") or [] if event.get("actor") != own]


def _emit(ctx: Context, found: list[tuple[str, dict[str, Any]]]) -> None:
    for kind, record in found:
        if ctx.json:
            line = json.dumps({"event": kind, **record}, ensure_ascii=False)
        else:
            line = message_line(record) if kind == "message" else ticket_line(record)
        # One line per event, flushed: a program reading the pipe acts on each as it comes.
        print(line, flush=True)


def _channels(ctx: Context) -> list[str]:
    args = ctx.args
    named = [*(args.channel or []), *(args.also or [])]
    own = [] if args.channel else [ctx.config.own_inbox, *ctx.config.also_inboxes]
    return list(dict.fromkeys(channel for channel in [*own, *named] if channel))


def _explain(exc: ApiError) -> ApiError:
    if exc.status == HTTPStatus.NOT_FOUND:
        return ApiError(exc.status, "this hub has no /api/watch yet: it needs a newer Pigeonhole", exc.payload)
    return exc


def cmd_watch(ctx: Context) -> int:
    """Print one line for every new message and ticket event, as it arrives."""
    args = ctx.args
    channels = _channels(ctx)
    queue = None if args.no_queue else (args.queue or ctx.config.queue)
    if not channels and not queue:
        raise UsageError(
            'watch what? Name this project (--agent NAME, PIGEONHOLE_AGENT, or "name" in .pigeonhole.json), '
            "or pass channels or --queue"
        )
    watcher = Watcher(ctx, channels, queue)
    timeout = max(0.0, min(float(args.timeout), POLL_LIMIT_SECONDS))
    retry = RETRY_FIRST_SECONDS
    print(f"ph: watching {', '.join([*channels, *([queue] if queue else [])])}", file=sys.stderr)
    while True:
        try:
            found = watcher.poll(timeout)
        except ApiError as exc:
            waitable = exc.status in RETRY_STATUSES or exc.status >= HTTPStatus.INTERNAL_SERVER_ERROR
            if args.once or not waitable:
                raise _explain(exc) from None
            print(f"ph: {exc.message}; trying again in {retry:g} s", file=sys.stderr)
            time.sleep(retry)
            retry = min(retry * 2, RETRY_MAX_SECONDS)
            continue
        retry = RETRY_FIRST_SECONDS
        _emit(ctx, found)
        if args.once:
            return EXIT_OK if found else EXIT_EMPTY


def register(commands: Registrar) -> None:
    """Add the watch command to the parser."""
    parser = commands.add(
        "watch", cmd_watch, "Print a line when a message or a ticket event arrives; runs until stopped"
    )
    parser.add_argument(
        "channel", nargs="*", help="channels to watch (default: your inbox and the project's also_inboxes)"
    )
    parser.add_argument("--also", action="append", metavar="CHANNEL", help="watch this channel too")
    parser.add_argument("--queue", help="ticket queue to watch (default: the project's)")
    parser.add_argument("--no-queue", action="store_true", help="messages only")
    parser.add_argument("--all", action="store_true", help="also print ticket events this project caused itself")
    parser.add_argument("--once", action="store_true", help="wait once and exit: 0 when something arrived, 3 when not")
    parser.add_argument("--timeout", type=float, default=POLL_SECONDS, help="seconds one wait lasts (at most 55)")
    parser.add_argument("--consumer", help="cursor name (default: your project)")
