"""Commands about the connection itself: login, whoami, status."""

from __future__ import annotations

import getpass
import sys
from typing import TYPE_CHECKING

from pigeonhole_cli import __version__, config, update
from pigeonhole_cli.client import Client
from pigeonhole_cli.context import EXIT_OK, Context

if TYPE_CHECKING:
    from pigeonhole_cli.context import Registrar


def _token(ctx: Context, url: str) -> str:
    if ctx.args.token_stdin:
        return sys.stdin.readline().strip()
    given = getattr(ctx.args, "token", None)
    if given:
        return str(given)
    return getpass.getpass(f"Token for {url} (empty for a local hub without one): ").strip()


def cmd_login(ctx: Context) -> int:
    """Check a hub address and token, then save them for this user."""
    path = config.user_config_path()
    saved = config.read_json(path)
    url = str(getattr(ctx.args, "url", None) or saved.get("url") or ctx.config.url).rstrip("/")
    token = _token(ctx, url)
    for name in ("agent", "org"):
        value = getattr(ctx.args, name, None)
        if value:
            saved[name] = value
    who = Client(url, token or None, saved.get("agent"), saved.get("org")).get("/api/whoami")
    saved["url"] = url
    if token:
        saved["token"] = token
    else:
        saved.pop("token", None)
    config.write_private_json(path, saved)
    ctx.out(
        {"url": url, "whoami": who, "config": str(path)},
        f"Signed in to {url} as {who.get('name', '?')}. Saved to {path}.",
    )
    return EXIT_OK


def cmd_whoami(ctx: Context) -> int:
    """Show the account, project, inbox and queue in effect."""
    who = ctx.client.get("/api/whoami")
    defaults = who.get("defaults") or {}
    lines = [
        f"hub:     {ctx.config.url}",
        f"account: {who.get('name', '?')} ({who.get('role', '?')})",
        f"sender:  {defaults.get('sender', '-')}",
        f"inbox:   {ctx.config.own_inbox or defaults.get('inbox', '-')}",
        f"queue:   {ctx.config.queue or '-'}",
    ]
    if ctx.config.project_file:
        lines.append(f"project file: {ctx.config.project_file}")
    newer = update.available()
    lines.append(f"ph:      {__version__}" + (f" ({newer} is available: run `ph upgrade`)" if newer else ""))
    ctx.out(who, "\n".join(lines))
    return EXIT_OK


def cmd_status(ctx: Context) -> int:
    """Show the hub's state and the channels this account can read."""
    state = ctx.client.get("/api/state")
    channels = state.get("channels") or []
    summary = (
        f"{state.get('service', 'pigeonhole')} {state.get('version', '?')} at {ctx.config.url}: "
        f"{state.get('status', '?')}, up {state.get('uptime_human', '?')}, "
        f"{state.get('total_messages', 0)} messages in {len(channels)} channels"
    )
    lines = [summary]
    lines.extend(
        f"  {channel.get('id', '?'):<40} {channel.get('count', 0):>6}  {channel.get('last_ts_full') or ''}"
        for channel in channels
    )
    ctx.out(state, "\n".join(lines))
    return EXIT_OK


def register(commands: Registrar) -> None:
    """Add the setup commands to the parser."""
    parser = commands.add("login", cmd_login, "Save the hub address and token for this user")
    parser.add_argument("--token-stdin", action="store_true", help="read the token from standard input")
    commands.add("whoami", cmd_whoami, "Show the account, project and inbox in effect")
    commands.add("status", cmd_status, "Show the hub's state and the channels you can read")
