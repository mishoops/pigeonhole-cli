"""Where the CLI finds its hub, its credentials and the project it acts for.

Precedence, highest first: command-line flags, environment variables, the
project file found by walking up from the working directory, the user's
config file. Tokens are only ever read from flags, the environment or the
user's config file; a token in a project file is ignored, because project
files get committed.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_URL = "http://127.0.0.1:8765"
PROJECT_FILES = (".pigeonhole.json", ".claude/pigeonhole.json")


def config_dir() -> Path:
    """Return the folder of the user's saved configuration."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "pigeonhole"


def state_dir() -> Path:
    """Return the folder for state the CLI keeps between runs."""
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "pigeonhole"


def user_config_path() -> Path:
    """Return the file `ph login` writes."""
    return config_dir() / "config.json"


def read_json(path: Path) -> dict[str, Any]:
    """Return the JSON object in ``path``, or an empty one when the file is missing."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must hold a JSON object")
    return data


def write_private_json(path: Path, data: dict[str, Any]) -> None:
    """Write JSON readable by the owner only (it may hold a token or a lease)."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
        handle.write("\n")
    tmp.replace(path)


def find_project_file(start: Path | None = None) -> Path | None:
    """Return the nearest project file, walking up from ``start`` (default: here)."""
    here = (start or Path.cwd()).resolve()
    for folder in (here, *here.parents):
        for name in PROJECT_FILES:
            candidate = folder / name
            if candidate.is_file():
                return candidate
    return None


class ConfigError(Exception):
    """A configuration file cannot be read."""


@dataclass
class Config:
    """Where to connect, as whom, and this project's inbox and queue."""

    url: str
    token: str | None
    agent: str | None
    org: str | None
    inbox: str | None
    queue: str | None
    project_file: Path | None
    also_inboxes: tuple[str, ...] = ()

    @property
    def own_inbox(self) -> str | None:
        """Return this project's inbox: the one configured, else ``<name>:inbox``."""
        if self.inbox:
            return self.inbox
        return f"{self.agent}:inbox" if self.agent else None


def _names(value: Any) -> tuple[str, ...]:
    """Return the non-empty strings of a list from a project file."""
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value if isinstance(item, str) and item)


def load(flags: dict[str, Any] | None = None, *, cwd: Path | None = None) -> Config:
    """Resolve the configuration from flags, environment, project file and saved config."""
    flags = flags or {}
    user = read_json(user_config_path())
    project_path = find_project_file(cwd)
    project = read_json(project_path) if project_path else {}
    env = os.environ

    def pick(flag: str, env_name: str, *sources: Any) -> Any:
        for value in (flags.get(flag), env.get(env_name), *sources):
            if value not in (None, ""):
                return value
        return None

    url = pick("url", "PIGEONHOLE_URL", project.get("url"), user.get("url")) or DEFAULT_URL
    return Config(
        url=str(url).rstrip("/"),
        token=pick("token", "PIGEONHOLE_TOKEN", user.get("token")),
        agent=pick("agent", "PIGEONHOLE_AGENT", project.get("name"), user.get("agent")),
        org=pick("org", "PIGEONHOLE_ORG", project.get("org"), user.get("org")),
        inbox=project.get("inbox") or None,
        queue=pick("queue", "PIGEONHOLE_QUEUE", project.get("queue")),
        project_file=project_path,
        also_inboxes=_names(project.get("also_inboxes")),
    )


# ── Leases ───────────────────────────────────────────────────────────────────
# `ph next` returns a lease token that every later update on the ticket needs.
# It is kept here so `ph done KEY` works without the caller carrying it around.


def leases_path() -> Path:
    """Return the file that holds the lease tokens of claimed tickets."""
    return state_dir() / "leases.json"


def load_leases() -> dict[str, Any]:
    """Return the saved leases; none when the file is missing or unreadable."""
    try:
        return read_json(leases_path())
    except ConfigError:
        return {}


def save_lease(url: str, key: str, token: str, expires_at: str | None) -> None:
    """Remember the lease token of a ticket claimed on the hub at ``url``."""
    leases = load_leases()
    leases[f"{url}#{key}"] = {"token": token, "expires_at": expires_at}
    write_private_json(leases_path(), leases)


def lease_for(url: str, key: str) -> str | None:
    """Return the saved lease token of a ticket, if there is one."""
    entry = load_leases().get(f"{url}#{key}")
    return entry.get("token") if isinstance(entry, dict) else None


def drop_lease(url: str, key: str) -> None:
    """Forget the lease of a ticket that was finished or handed back."""
    leases = load_leases()
    if leases.pop(f"{url}#{key}", None) is not None:
        write_private_json(leases_path(), leases)
