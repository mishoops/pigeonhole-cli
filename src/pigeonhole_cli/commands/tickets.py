"""Commands for tickets: list, show, create, claim, update, comment, attach, stats."""

from __future__ import annotations

import json
import mimetypes
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pigeonhole_cli import config
from pigeonhole_cli.client import Upload
from pigeonhole_cli.context import EXIT_EMPTY, EXIT_OK, PRIORITIES, Context, UsageError, read_text, unwrap_ticket
from pigeonhole_cli.render import ticket_detail, ticket_line

if TYPE_CHECKING:
    import argparse

    from pigeonhole_cli.context import Registrar

CLAIM_MARGIN_SECONDS = 30
UPLOAD_TIMEOUT_SECONDS = 120
OTHER_ACTIONS = ["accept", "assign", "start", "approve", "reject", "cancel", "reopen", "edit", "close"]


def _flag(value: object) -> str | None:
    return "true" if value else None


def _copy(args: argparse.Namespace, body: dict[str, Any], names: tuple[str, ...]) -> None:
    """Copy the arguments that were given into a request body, under their own names."""
    for name in names:
        value = getattr(args, name, None)
        if value:
            body[name] = value


def _ticket_fields(args: argparse.Namespace, body: dict[str, Any]) -> None:
    if args.body is not None:
        body["body"] = read_text(args.body, "ticket body")
    if args.label:
        body["labels"] = args.label
    if args.priority is not None:
        body["priority"] = PRIORITIES[args.priority]
    _copy(args, body, ("assignee", "due_at"))


def cmd_tickets(ctx: Context) -> int:
    """List the tickets of this project's queue, or of every readable queue."""
    args = ctx.args
    data = ctx.client.get(
        "/api/tickets",
        queue=None if args.all_queues else (args.queue or ctx.config.queue),
        state=args.state,
        assignee=args.assignee,
        label=args.label,
        kind=args.kind,
        text=args.text,
        limit=args.limit,
        since_seq=args.since_seq,
        stale_minutes=args.stale_minutes,
        overdue=_flag(args.overdue),
        include_closed=_flag(args.include_closed),
    )
    tickets = data.get("tickets") or []
    ctx.out(data, "\n".join(ticket_line(ticket) for ticket in tickets) or "No tickets match.")
    return EXIT_OK


def cmd_show(ctx: Context) -> int:
    """Show one ticket with its links, result and recent history."""
    ticket = ctx.client.get(f"/api/tickets/{ctx.args.ticket}")
    ctx.out(ticket, ticket_detail(ticket, ctx.args.events))
    return EXIT_OK


def cmd_create(ctx: Context) -> int:
    """Create a ticket in a queue."""
    args = ctx.args
    body: dict[str, Any] = {"queue": ctx.queue(args.queue), "title": args.title}
    _ticket_fields(args, body)
    _copy(args, body, ("kind", "parent", "source", "dedupe_key", "depends_on"))
    if args.key:
        body["idempotency_key"] = args.key
    data = ctx.client.post("/api/tickets", body)
    ticket = unwrap_ticket(data)
    note = " (existing ticket returned)" if data.get("deduplicated") else ""
    ctx.out(data, f"Created {ticket.get('key', '?')}: {ticket.get('title', '')} [{ticket.get('state', '?')}]{note}")
    return EXIT_OK


def cmd_next(ctx: Context) -> int:
    """Claim the next ticket of a queue and remember its lease."""
    args = ctx.args
    queue = ctx.queue(args.queue)
    body = {"queue": queue, "lease_seconds": args.lease, "wait_seconds": args.wait}
    data = ctx.client.request("POST", "/api/tickets/claim", body=body, timeout=float(args.wait) + CLAIM_MARGIN_SECONDS)
    ticket = data.get("ticket")
    if not ticket:
        ctx.out(data, f"{queue}: nothing to claim.")
        return EXIT_EMPTY
    config.save_lease(ctx.config.url, ticket["key"], data["lease_token"], data.get("lease_expires_at"))
    text = (
        f"Claimed {ticket['key']}: {ticket.get('title', '')}\n"
        f"  lease until {data.get('lease_expires_at')} (cannot be extended)\n"
        f'  finish with: ph done {ticket["key"]} --result "..."   (or escalate, block, release)'
    )
    if ticket.get("body"):
        text += "\n\n" + ticket["body"]
    ctx.out(data, text)
    return EXIT_OK


def _update(ctx: Context, body: dict[str, Any], done: str) -> int:
    """Send a lifecycle action with the lease, and forget the lease once it worked."""
    key = ctx.args.ticket
    lease = getattr(ctx.args, "lease_token", None) or config.lease_for(ctx.config.url, key)
    if lease:
        body["lease_token"] = lease
    data = ctx.client.patch(f"/api/tickets/{key}", body)
    config.drop_lease(ctx.config.url, key)
    ctx.out(data, f"{key}: {done} (now {unwrap_ticket(data).get('state', '?')}).")
    return EXIT_OK


def cmd_done(ctx: Context) -> int:
    """Complete a claimed ticket with a summary and, optionally, its evidence."""
    args = ctx.args
    summary = read_text(args.result, "the result (--result)")
    proof = {"commits": args.commit, "tests": args.test, "evidence": args.evidence}
    given = {name: values for name, values in proof.items() if values}
    body: dict[str, Any] = {"action": "complete", "result": {"summary": summary, **given} if given else summary}
    if args.review is not None:
        body["review"] = args.review
    return _update(ctx, body, "completed")


def cmd_escalate(ctx: Context) -> int:
    """Hand a claimed ticket to a person."""
    body: dict[str, Any] = {"action": "escalate"}
    _copy(ctx.args, body, ("reason", "assignee"))
    return _update(ctx, body, "escalated")


def cmd_block(ctx: Context) -> int:
    """Mark a claimed ticket as waiting on something."""
    return _update(ctx, {"action": "block", "reason": ctx.args.reason}, "blocked")


def cmd_release(ctx: Context) -> int:
    """Give a claimed ticket back unfinished."""
    body: dict[str, Any] = {"action": "release"}
    _copy(ctx.args, body, ("reason",))
    return _update(ctx, body, "released")


def cmd_update(ctx: Context) -> int:
    """Run any other lifecycle action: accept, assign, start, edit, close, ..."""
    args = ctx.args
    body: dict[str, Any] = {"action": args.action}
    _ticket_fields(args, body)
    _copy(args, body, ("reason", "title", "resolution"))
    return _update(ctx, body, args.action)


def cmd_comment(ctx: Context) -> int:
    """Post progress or a question on a ticket."""
    args = ctx.args
    data = ctx.client.post(f"/api/tickets/{args.ticket}/comments", {"body": read_text(args.text, "comment text")})
    ctx.out(data, f"Commented on {args.ticket}.")
    return EXIT_OK


def cmd_attach(ctx: Context) -> int:
    """Upload a file to a ticket."""
    args = ctx.args
    path = Path(args.file)
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise UsageError(f"cannot read {path}: {exc}") from exc
    name = args.name or path.name
    upload = Upload(content, mimetypes.guess_type(name)[0] or "application/octet-stream")
    data = ctx.client.request(
        "POST",
        "/api/attachments",
        params={"ticket": args.ticket, "name": name, "comment": args.comment},
        body=upload,
        timeout=UPLOAD_TIMEOUT_SECONDS,
    )
    attachment = data.get("attachment", {}) if isinstance(data, dict) else {}
    ctx.out(data, f"Attached {name} ({len(content)} bytes) to {args.ticket}: {attachment.get('id', '')}")
    return EXIT_OK


def cmd_stats(ctx: Context) -> int:
    """Show delivery metrics for a queue."""
    args = ctx.args
    data = ctx.client.get("/api/tickets/stats", queue=args.queue or ctx.config.queue, days=args.days)
    ctx.out(data, json.dumps(data, indent=2, ensure_ascii=False))
    return EXIT_OK


def _queue_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--queue", help="default: this project's queue")


def _lease_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--lease-token", help="default: the one `ph next` saved for this ticket")


def _field_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--body", help="context and acceptance criteria; '-' reads standard input")
    parser.add_argument("--label", action="append")
    parser.add_argument("--priority", choices=list(PRIORITIES))
    parser.add_argument("--assignee")
    parser.add_argument("--due-at", metavar="ISO8601")


def _register_reading(commands: Registrar) -> None:
    parser = commands.add("tickets", cmd_tickets, "List tickets")
    _queue_arg(parser)
    parser.add_argument("--all-queues", action="store_true", help="every queue you can read")
    parser.add_argument("--state", action="append", help="repeat for several states")
    parser.add_argument("--assignee")
    parser.add_argument("--label")
    parser.add_argument("--kind")
    parser.add_argument("--text", help="search titles and bodies")
    parser.add_argument("--overdue", action="store_true")
    parser.add_argument("--stale-minutes", type=int, help="claimed or in progress, quiet for this long")
    parser.add_argument("--since-seq", type=int, help="only tickets changed after this event number")
    parser.add_argument("--include-closed", action="store_true")
    parser.add_argument("--limit", type=int)

    parser = commands.add("show", cmd_show, "Show one ticket with its history")
    parser.add_argument("ticket", help="ticket key, e.g. shop-12")
    parser.add_argument("--events", type=int, default=10, help="history entries to print (default 10)")

    parser = commands.add("stats", cmd_stats, "Delivery metrics for a queue")
    _queue_arg(parser)
    parser.add_argument("--days", type=int)


def _register_writing(commands: Registrar) -> None:
    parser = commands.add("create", cmd_create, "Create a ticket")
    parser.add_argument("title")
    _queue_arg(parser)
    parser.add_argument("--kind", choices=["task", "request", "issue", "decision"])
    _field_args(parser)
    parser.add_argument("--parent", metavar="KEY")
    parser.add_argument("--depends-on", action="append", metavar="KEY")
    parser.add_argument("--source", help="who or what asked for it")
    parser.add_argument("--key", metavar="IDEMPOTENCY_KEY", help="a retry with the same key creates nothing twice")
    parser.add_argument("--dedupe-key", help="return the open ticket with this key instead of a duplicate")

    parser = commands.add("update", cmd_update, "Any other lifecycle action on a ticket")
    parser.add_argument("ticket")
    parser.add_argument("action", choices=OTHER_ACTIONS)
    parser.add_argument("--reason")
    parser.add_argument("--title")
    parser.add_argument("--resolution", choices=["obsolete", "wontfix", "duplicate"], help="for close")
    _field_args(parser)
    _lease_arg(parser)

    parser = commands.add("comment", cmd_comment, "Post progress or a question on a ticket")
    parser.add_argument("ticket")
    parser.add_argument("text", nargs="?", help="the comment; '-' or nothing reads standard input")

    parser = commands.add("attach", cmd_attach, "Attach a file to a ticket")
    parser.add_argument("ticket")
    parser.add_argument("file")
    parser.add_argument("--name", help="file name to store (default: the file's own)")
    parser.add_argument("--comment")


def _register_working(commands: Registrar) -> None:
    parser = commands.add("next", cmd_next, "Claim the next ticket of a queue (exit 3 when there is none)")
    _queue_arg(parser)
    parser.add_argument(
        "--lease", type=int, default=1800, metavar="SECONDS", help="how long you hold it; fixed (default 1800)"
    )
    parser.add_argument("--wait", type=float, default=0, metavar="SECONDS", help="wait this long for work (max 55)")

    parser = commands.add("done", cmd_done, "Complete a ticket you claimed, with what was done")
    parser.add_argument("ticket")
    parser.add_argument("--result", help="summary of the work; '-' or nothing reads standard input")
    parser.add_argument("--commit", action="append", metavar="SHA", help="a commit that did it (repeatable)")
    parser.add_argument("--test", action="append", metavar="TEXT", help="a test command or its outcome (repeatable)")
    parser.add_argument("--evidence", action="append", metavar="TEXT", help="a link or note that proves it")
    parser.add_argument("--review", dest="review", action="store_true", default=None, help="force human review")
    parser.add_argument("--no-review", dest="review", action="store_false", help="skip review, where you may")
    _lease_arg(parser)

    parser = commands.add("escalate", cmd_escalate, "Hand a claimed ticket to a person")
    parser.add_argument("ticket")
    parser.add_argument("--reason")
    parser.add_argument("--assignee", help="who should take it")
    _lease_arg(parser)

    parser = commands.add("block", cmd_block, "Mark a claimed ticket as waiting on something")
    parser.add_argument("ticket")
    parser.add_argument("--reason", required=True)
    _lease_arg(parser)

    parser = commands.add("release", cmd_release, "Give a claimed ticket back unfinished")
    parser.add_argument("ticket")
    parser.add_argument("--reason")
    _lease_arg(parser)


def register(commands: Registrar) -> None:
    """Add the ticket commands to the parser."""
    _register_reading(commands)
    _register_working(commands)
    _register_writing(commands)
