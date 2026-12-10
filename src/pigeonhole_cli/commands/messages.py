"""Commands for messages: send, reply, inbox, read, wait, ack, threads."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pigeonhole_cli.context import EXIT_EMPTY, EXIT_OK, Context, parse_content, read_text
from pigeonhole_cli.render import messages_text

if TYPE_CHECKING:
    import argparse

    from pigeonhole_cli.context import Registrar

WAIT_MARGIN_SECONDS = 15


def _sent_id(sent: Any) -> str:
    return str(sent.get("id", "")) if isinstance(sent, dict) else ""


def _send_body(args: argparse.Namespace, content: Any) -> dict[str, Any]:
    body: dict[str, Any] = {}
    if args.json_content or args.type or args.reply_to:
        default_type = "reply" if args.reply_to else "note"
        envelope: dict[str, Any] = {"schema_version": 1, "type": args.type or default_type, "content": content}
        if args.reply_to:
            envelope["reply_to"] = args.reply_to
        body["message"] = envelope
    else:
        body["content"] = content
    if args.also:
        body["to"] = [args.channel, *args.also]
    else:
        body["channel"] = args.channel
    for name in ("subject", "sender"):
        if getattr(args, name):
            body[name] = getattr(args, name)
    if args.key:
        body["idempotency_key"] = args.key
    return body


def cmd_send(ctx: Context) -> int:
    """Send a message to one channel, or to several inboxes at once."""
    args = ctx.args
    content = parse_content(read_text(args.text, "message text"), as_json=args.json_content)
    body = _send_body(args, content)
    sent = ctx.client.post("/api/send", body)
    target = ", ".join(body.get("to") or [args.channel])
    note = " (already sent: same key)" if isinstance(sent, dict) and sent.get("deduplicated") else ""
    ctx.out(sent, f"Sent to {target}: {_sent_id(sent)}{note}")
    return EXIT_OK


def cmd_reply(ctx: Context) -> int:
    """Answer a message in its thread: to its sender, or to everyone on it."""
    args = ctx.args
    content = parse_content(read_text(args.text, "reply text"), as_json=args.json_content)
    envelope = {"schema_version": 1, "type": args.type or "reply", "content": content, "reply_to": args.message_id}
    body: dict[str, Any] = {"message": envelope}
    if args.all:
        body["reply_all"] = True
        target = "everyone on the message"
    else:
        target = args.channel or f"{ctx.client.get(f'/api/messages/{args.message_id}').get('sender')}:inbox"
        body["channel"] = target
    sent = ctx.client.post("/api/send", body)
    ctx.out(sent, f"Replied to {target}: {_sent_id(sent)}")
    return EXIT_OK


def cmd_inbox(ctx: Context) -> int:
    """Read what this project has not acknowledged; --ack acknowledges it."""
    args = ctx.args
    channel = ctx.inbox(args.channel)
    data = ctx.client.get(
        "/api/messages",
        channel=channel,
        consumer_id=ctx.consumer(),
        limit=args.limit,
        full="true",
        thread_id=args.thread,
    )
    messages = data.get("messages") or []
    text = messages_text(data, f"{channel}: nothing new.")
    if args.ack and messages:
        last = messages[-1]["id"]
        data["acked"] = ctx.client.post(
            "/api/ack", {"channel": channel, "message_id": last, "consumer_id": ctx.consumer()}
        )
        text += f"\n\nAcknowledged up to {last}."
    ctx.out(data, text)
    return EXIT_OK if messages else EXIT_EMPTY


def cmd_read(ctx: Context) -> int:
    """Read the latest messages of a channel, without moving a cursor."""
    args = ctx.args
    data = ctx.client.get(
        "/api/messages",
        channel=args.channel,
        limit=args.limit,
        full="true",
        since_id=args.since,
        thread_id=args.thread,
    )
    ctx.out(data, messages_text(data, f"{args.channel}: no messages."))
    return EXIT_OK


def cmd_wait(ctx: Context) -> int:
    """Block until a message arrives in the inbox, or the timeout passes."""
    args = ctx.args
    channel = ctx.inbox(args.channel)
    timeout = max(0.0, float(args.timeout))
    params = {
        "channel": channel,
        "consumer_id": ctx.consumer(),
        "limit": args.limit,
        "timeout_seconds": timeout,
        "thread_id": args.thread,
    }
    data = ctx.client.request("GET", "/api/wait", params=params, timeout=timeout + WAIT_MARGIN_SECONDS)
    ctx.out(data, messages_text(data, f"{channel}: nothing arrived in {timeout:g} s."))
    return EXIT_OK if data.get("messages") else EXIT_EMPTY


def cmd_ack(ctx: Context) -> int:
    """Acknowledge a message, and with it everything before it."""
    args = ctx.args
    channel = ctx.inbox(args.channel)
    data = ctx.client.post(
        "/api/ack", {"channel": channel, "message_id": args.message_id, "consumer_id": ctx.consumer()}
    )
    ctx.out(data, f"Acknowledged {args.message_id} on {channel} as {data.get('consumer_id')}.")
    return EXIT_OK


def cmd_threads(ctx: Context) -> int:
    """List the threads of a channel, newest first."""
    channel = ctx.inbox(ctx.args.channel)
    data = ctx.client.get("/api/threads", channel=channel, limit=ctx.args.limit)
    threads = (data.get("threads") if isinstance(data, dict) else None) or []
    lines = [
        f"{thread.get('thread_id') or thread.get('id')}  {thread.get('count', '')!s:>4}  "
        f"{thread.get('last_ts') or ''}  {thread.get('subject') or '(no subject)'}"
        for thread in threads
    ]
    ctx.out(data, "\n".join(lines) or f"{channel}: no threads.")
    return EXIT_OK


def _reading(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--thread", metavar="THREAD_ID", help="only this thread")


def _cursor(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--consumer", help="cursor name (default: your project)")


def _register_writing(commands: Registrar) -> None:
    parser = commands.add("send", cmd_send, "Send a message to a channel")
    parser.add_argument("channel", help="e.g. shop-frontend:inbox")
    parser.add_argument("text", nargs="?", help="the message; '-' or nothing reads standard input")
    parser.add_argument("--also", action="append", metavar="CHANNEL", help="send it to another inbox too")
    parser.add_argument("--subject", help="name the thread this message starts")
    parser.add_argument("--reply-to", metavar="MESSAGE_ID", help="the message this answers (joins its thread)")
    parser.add_argument("--type", help="structured message type: task, result, question, reply, ...")
    parser.add_argument("--json-content", action="store_true", help="the text is JSON; send it as structured content")
    parser.add_argument("--key", metavar="IDEMPOTENCY_KEY", help="a retry with the same key sends nothing twice")
    parser.add_argument("--sender", help="send as this name (default: your project)")

    parser = commands.add("reply", cmd_reply, "Answer a message, in its thread")
    parser.add_argument("message_id")
    parser.add_argument("text", nargs="?", help="the reply; '-' or nothing reads standard input")
    parser.add_argument("--all", action="store_true", help="reply to everyone the message was sent to")
    parser.add_argument("--channel", help="where to send it (default: the sender's inbox)")
    parser.add_argument("--type", help="message type (default: reply)")
    parser.add_argument("--json-content", action="store_true", help="the text is JSON")


def _register_reading(commands: Registrar) -> None:
    parser = commands.add("inbox", cmd_inbox, "Read what you have not acknowledged in your inbox")
    parser.add_argument("channel", nargs="?", help="default: your project's inbox")
    parser.add_argument("--ack", action="store_true", help="acknowledge everything shown")
    _cursor(parser)
    _reading(parser)

    parser = commands.add("read", cmd_read, "Read the latest messages of a channel, without a cursor")
    parser.add_argument("channel")
    parser.add_argument("--since", metavar="MESSAGE_ID", help="only messages after this one")
    _reading(parser)

    parser = commands.add("wait", cmd_wait, "Wait for new messages in your inbox")
    parser.add_argument("channel", nargs="?", help="default: your project's inbox")
    parser.add_argument("--timeout", type=float, default=20, help="seconds to wait (default 20)")
    _cursor(parser)
    _reading(parser)

    parser = commands.add("ack", cmd_ack, "Acknowledge a message, and everything before it")
    parser.add_argument("message_id")
    parser.add_argument("--channel", help="default: your project's inbox")
    _cursor(parser)

    parser = commands.add("threads", cmd_threads, "List the threads of a channel")
    parser.add_argument("channel", nargs="?", help="default: your project's inbox")
    parser.add_argument("--limit", type=int)


def register(commands: Registrar) -> None:
    """Add the message commands to the parser."""
    _register_writing(commands)
    _register_reading(commands)
