"""Finding out that a newer ph exists, and installing it.

Releases are wheels on the Pigeonhole website: ``latest.txt`` names the
newest one and ``SHA256SUMS`` lists the digest of each. The check behind the
notice runs at most once a day, waits two seconds at most and never fails a
command: no answer means no notice.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import __version__, config

DEFAULT_BASE = "https://pigeonholehq.com/cli"
CHECK_EVERY_SECONDS = 24 * 3600
NOTICE_TIMEOUT = 2.0
DOWNLOAD_TIMEOUT = 30.0
MAX_WHEEL_BYTES = 20 * 1024 * 1024
_WHEEL = re.compile(r"pigeonhole_cli-(\d+(?:\.\d+)*)-py3-none-any\.whl")


class UpdateError(Exception):
    """The release could not be read, checked or installed."""


@dataclass(frozen=True)
class Release:
    """One published wheel."""

    version: str
    wheel: str
    url: str


def base_url() -> str:
    """Return where releases are published (PIGEONHOLE_CLI_BASE overrides it)."""
    base = (os.environ.get("PIGEONHOLE_CLI_BASE") or DEFAULT_BASE).rstrip("/")
    if not base.startswith(("https://", "http://")):
        raise UpdateError(f"PIGEONHOLE_CLI_BASE must be an http(s) address, not {base!r}")
    return base


def _fetch(url: str, timeout: float, limit: int = 64 * 1024) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": f"pigeonhole-cli/{__version__}"})  # noqa: S310
    try:
        # base_url() lets only http and https through.
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            data: bytes = response.read(limit + 1)
    except (OSError, ValueError) as exc:
        raise UpdateError(f"cannot read {url}: {exc}") from exc
    if len(data) > limit:
        raise UpdateError(f"{url} is larger than expected")
    return data


def version_key(version: str) -> tuple[int, ...]:
    """Return a version such as ``0.10.1`` as numbers, so 0.10 sorts after 0.9."""
    return tuple(int(part) for part in re.findall(r"\d+", version))


def is_newer(candidate: str, than: str = __version__) -> bool:
    """Tell whether ``candidate`` is a later version than ``than``."""
    return version_key(candidate) > version_key(than)


def latest(timeout: float = DOWNLOAD_TIMEOUT) -> Release:
    """Return the newest published release."""
    base = base_url()
    name = _fetch(f"{base}/latest.txt", timeout).decode("utf-8", "replace").strip()
    match = _WHEEL.fullmatch(name)
    if not match:
        raise UpdateError(f"{base}/latest.txt does not name a ph wheel")
    return Release(match.group(1), name, f"{base}/{name}")


def _cache_path() -> Path:
    return config.state_dir() / "update.json"


def _remember(version: str) -> None:
    with contextlib.suppress(OSError):  # a read-only home must not break a command
        config.write_private_json(_cache_path(), {"checked_at": int(time.time()), "latest": version})


def known_latest() -> str | None:
    """Return the newest version, asking the website at most once a day; None when unknown."""
    if os.environ.get("PIGEONHOLE_NO_UPDATE_CHECK"):
        return None
    try:
        cached = config.read_json(_cache_path())
    except config.ConfigError:
        cached = {}
    version = cached.get("latest")
    checked_at = cached.get("checked_at")
    fresh = isinstance(checked_at, int) and 0 <= time.time() - checked_at < CHECK_EVERY_SECONDS
    if fresh and isinstance(version, str):
        return version
    try:
        version = latest(NOTICE_TIMEOUT).version
    except UpdateError:
        # Remember the failure too, or an offline machine would wait two seconds on every command.
        _remember(version if isinstance(version, str) else __version__)
        return version if isinstance(version, str) else None
    _remember(version)
    return version


def available() -> str | None:
    """Return the newer version when there is one, else None. Never raises."""
    try:
        version = known_latest()
    except Exception:  # noqa: BLE001  (a version check must never fail a command)
        return None
    return version if version and is_newer(version) else None


def notice() -> str | None:
    """Return one line saying a newer ph exists, or None."""
    version = available()
    return f"ph {version} is available (you have {__version__}): run `ph upgrade`" if version else None


def _expected_digest(release: Release) -> str:
    sums = _fetch(f"{base_url()}/SHA256SUMS", DOWNLOAD_TIMEOUT).decode("utf-8", "replace")
    for line in sums.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == release.wheel:  # noqa: PLR2004
            return parts[0].lower()
    raise UpdateError(f"SHA256SUMS has no line for {release.wheel}")


def download(release: Release, folder: Path) -> Path:
    """Download the wheel into ``folder`` and check it against SHA256SUMS."""
    expected = _expected_digest(release)
    data = _fetch(release.url, DOWNLOAD_TIMEOUT, MAX_WHEEL_BYTES)
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        raise UpdateError(f"{release.wheel} does not match its checksum (expected {expected}, got {actual})")
    path = folder / release.wheel
    path.write_bytes(data)
    return path


def install_command(wheel: Path) -> list[str]:
    """Return the command that installs ``wheel`` the way this ph was installed."""
    prefix = Path(sys.prefix).as_posix().lower()
    uv, pipx = shutil.which("uv"), shutil.which("pipx")
    if "/uv/tools/" in prefix and uv:
        return [uv, "tool", "install", "--force", str(wheel)]
    if "/pipx/" in prefix and pipx:
        return [pipx, "install", "--force", str(wheel)]
    command = [sys.executable, "-m", "pip", "install", "--upgrade"]
    if sys.prefix == sys.base_prefix:
        command.append("--user")
    return [*command, str(wheel)]


def install(release: Release) -> list[str]:
    """Download, check and install a release; return the command that was run."""
    with tempfile.TemporaryDirectory(prefix="ph-upgrade-") as tmp:
        wheel = download(release, Path(tmp))
        command = install_command(wheel)
        # The command is built above from fixed words and a file this process just wrote.
        result = subprocess.run(command, check=False, capture_output=True, text=True)  # noqa: S603
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()[-5:]
        raise UpdateError("the installer failed: " + " ".join(command[:-1]) + "\n" + "\n".join(detail))
    _remember(release.version)
    return command
