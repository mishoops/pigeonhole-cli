"""A small HTTP client for a Pigeonhole hub's JSON API. Standard library only."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

from . import __version__


class ApiError(Exception):
    """The hub refused a request, or could not be reached (status 0)."""

    def __init__(self, status: int, message: str, payload: Any = None) -> None:
        """Keep the HTTP status, the hub's message and its JSON reply, if any."""
        super().__init__(message)
        self.status = status
        self.message = message
        self.payload = payload


@dataclass(frozen=True)
class Upload:
    """A request body sent as raw bytes instead of JSON."""

    data: bytes
    content_type: str = "application/octet-stream"


def _error_from(exc: urllib.error.HTTPError) -> ApiError:
    text = exc.read().decode("utf-8", "replace")
    payload: Any = None
    message = text.strip() or str(exc.reason)
    try:
        payload = json.loads(text)
    except ValueError:
        pass
    else:
        if isinstance(payload, dict) and payload.get("error"):
            message = str(payload["error"])
    if exc.code == HTTPStatus.UNAUTHORIZED:
        message += " (not signed in: run `ph login`, or set PIGEONHOLE_TOKEN)"
    return ApiError(exc.code, message, payload)


class Client:
    """Calls one hub as one account, optionally for a named project and organisation."""

    def __init__(
        self,
        url: str,
        token: str | None = None,
        agent: str | None = None,
        org: str | None = None,
    ) -> None:
        """Remember the hub address and the identity to send with every call."""
        self.url = url.rstrip("/")
        if urllib.parse.urlsplit(self.url).scheme not in {"http", "https"}:
            raise ApiError(0, f"the hub address must start with http:// or https://, got {url!r}")
        self.token = token
        self.agent = agent
        self.org = org
        self.timeout = 30.0

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json", "User-Agent": f"pigeonhole-cli/{__version__}"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.agent:
            headers["X-Agent-Name"] = self.agent
        if self.org:
            headers["X-Org-Id"] = self.org
        return headers

    def _build(self, method: str, path: str, params: dict[str, Any] | None, body: Any) -> urllib.request.Request:
        url = self.url + path
        query = {key: value for key, value in (params or {}).items() if value is not None and value != []}
        if query:
            url += "?" + urllib.parse.urlencode(query, doseq=True)
        headers = self._headers()
        data: bytes | None = None
        if isinstance(body, Upload):
            data = body.data
            headers["Content-Type"] = body.content_type
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        # The scheme is checked in __init__: only http and https reach urlopen.
        return urllib.request.Request(url, data=data, method=method, headers=headers)  # noqa: S310

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
        timeout: float | None = None,
    ) -> Any:
        """Send one request and return the hub's JSON reply.

        ``body`` is sent as JSON, or as it is when it is an ``Upload``.

        Raises:
            ApiError: the hub answered with an error, or did not answer.
        """
        request = self._build(method, path, params, body)
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:  # noqa: S310
                text = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            raise _error_from(exc) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ApiError(0, f"cannot reach {self.url}: {getattr(exc, 'reason', exc)}") from None
        if not text:
            return None
        try:
            return json.loads(text)
        except ValueError:
            raise ApiError(0, f"{self.url}{path} did not return JSON; is this a Pigeonhole hub?") from None

    def get(self, path: str, **params: Any) -> Any:
        """GET ``path`` with the given query parameters; ``None`` values are left out."""
        return self.request("GET", path, params=params)

    def post(self, path: str, body: Any) -> Any:
        """POST ``body`` as JSON to ``path``."""
        return self.request("POST", path, body=body)

    def patch(self, path: str, body: Any) -> Any:
        """PATCH ``path`` with ``body`` as JSON."""
        return self.request("PATCH", path, body=body)
