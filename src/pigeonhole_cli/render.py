"""Readable text for the hub's messages and tickets."""

from __future__ import annotations

import json
from typing import Any


def as_text(value: Any) -> str:
    """Return a string as it is, and anything else as indented JSON."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, indent=2, ensure_ascii=False)


def _indent(text: str, prefix: str = "  ") -> list[str]:
    return [prefix + line for line in text.splitlines() or [""]]


def message_block(message: dict[str, Any]) -> str:
    """Return one message as a header line followed by its indented body."""
    envelope = message.get("message")
    if isinstance(envelope, dict):
        body, kind, reply_to = as_text(envelope.get("content")), envelope.get("type"), envelope.get("reply_to")
    else:
        body, kind, reply_to = as_text(message.get("content", message.get("preview"))), None, None
    head = [
        str(message.get("id", "?")),
        str(message.get("ts") or message.get("timestamp") or ""),
        f"from {message.get('sender', '?')}",
        f"[{kind}]" if kind else "",
    ]
    lines = ["  ".join(part for part in head if part)]
    subject = message.get("subject") or message.get("thread_subject")
    if subject:
        lines.append(f"  subject: {subject}")
    if reply_to:
        lines.append(f"  reply to: {reply_to}")
    return "\n".join(lines + _indent(body))


def messages_text(data: dict[str, Any], empty: str) -> str:
    """Return a message listing, or ``empty`` when there is none."""
    messages = data.get("messages") or []
    if not messages:
        return empty
    blocks = [message_block(message) for message in messages]
    if data.get("warning"):
        blocks.append(f"warning: {data['warning']}")
    return "\n\n".join(blocks)


def ticket_line(ticket: dict[str, Any]) -> str:
    """Return one ticket as a row of a listing."""
    return (
        f"{ticket.get('key', '?'):<16} {ticket.get('state', '?'):<12} p{ticket.get('priority', 1)}  "
        f"{(ticket.get('assignee') or '-'):<20} {ticket.get('title', '')}"
    )


def _linked(ticket: dict[str, Any]) -> list[str]:
    lines = []
    for name in ("depends_on", "blocks", "children"):
        items = ticket.get(name) or []
        if items:
            shown = (f"{i.get('key')} ({i.get('state')})" if isinstance(i, dict) else str(i) for i in items)
            lines.append(f"  {name}: {', '.join(shown)}")
    return lines


def _facts(ticket: dict[str, Any]) -> list[str]:
    summary = (
        f"  state: {ticket.get('state')}   kind: {ticket.get('kind')}   priority: {ticket.get('priority')}"
        f"   assignee: {ticket.get('assignee') or '-'}   reporter: {ticket.get('reporter') or '-'}"
    )
    lines = [summary]
    optional = (
        ("labels", ", ".join(ticket.get("labels") or [])),
        ("due", ticket.get("due_at")),
        ("blocked", ticket.get("block_reason")),
    )
    lines.extend(f"  {label}: {value}" for label, value in optional if value)
    return lines + _linked(ticket)


def _history(ticket: dict[str, Any], count: int) -> list[str]:
    entries = [event for event in ticket.get("events") or [] if event.get("body")]
    if not count or not entries:
        return []
    lines = ["", f"history (last {min(count, len(entries))}):"]
    for event in entries[-count:]:
        lines.append(f"  {event.get('at', '')}  {event.get('actor', '?')}  {event.get('kind', '')}")
        lines.extend(_indent(str(event["body"]), "    "))
    return lines


def ticket_detail(ticket: dict[str, Any], events: int) -> str:
    """Return a ticket with its facts, body, result, attachments and recent history."""
    lines = [f"{ticket.get('key')}  {ticket.get('title')}", *_facts(ticket)]
    if ticket.get("body"):
        lines += ["", ticket["body"]]
    if ticket.get("result"):
        lines += ["", "result:", as_text(ticket["result"])]
    lines.extend(
        f"  attachment: {attachment.get('name') or attachment.get('url')} ({attachment.get('id')})"
        for attachment in ticket.get("attachments") or []
    )
    return "\n".join(lines + _history(ticket, events))
