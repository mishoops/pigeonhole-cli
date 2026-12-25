"""ph upgrade: install the newest published ph."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pigeonhole_cli import __version__, update
from pigeonhole_cli.client import ApiError
from pigeonhole_cli.context import EXIT_OK, Context

if TYPE_CHECKING:
    from pigeonhole_cli.context import Registrar


def cmd_upgrade(ctx: Context) -> int:
    """Install the newest ph, or with --check only say whether there is one."""
    try:
        release = update.latest()
        newer = update.is_newer(release.version)
        report = {"installed": __version__, "latest": release.version, "update_available": newer, "url": release.url}
        if not newer and not ctx.args.force:
            ctx.out(report, f"ph {__version__} is the newest version.")
            return EXIT_OK
        if ctx.args.check:
            ctx.out(report, f"ph {release.version} is available (you have {__version__}): run `ph upgrade`")
            return EXIT_OK
        command = update.install(release)
    except update.UpdateError as exc:
        raise ApiError(0, str(exc)) from exc
    ctx.out(
        {**report, "upgraded": True, "installer": command[:-1]},
        f"Upgraded ph {__version__} -> {release.version}. Sessions that are running keep the old version "
        "until they restart `ph`.",
    )
    return EXIT_OK


def register(commands: Registrar) -> None:
    """Add the upgrade command to the parser."""
    parser = commands.add("upgrade", cmd_upgrade, "Install the newest ph (--check only says whether there is one)")
    parser.add_argument("--check", action="store_true", help="say whether a newer version exists, install nothing")
    parser.add_argument("--force", action="store_true", help="reinstall even when this is the newest version")
