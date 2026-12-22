"""The cassette-first JSON transport for territorial area pulls.

This intentionally duplicates the enrichment transport's small pattern. Ingest cannot
import another component, and an unrecorded request is an outage rather than an empty
result (Architecture E.1, F3.7).
"""

from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from mip_contracts.errors import ConnectorUnavailable

#: An incomplete server chain is the one transport failure with a specific, documented
#: remedy, so it is named rather than folded into a generic "unavailable". SalesWeb's host
#: omits its intermediate; see scripts/build-ca-bundle.sh.
TLS_CHAIN_HELP = (
    "TLS chain incomplete for this endpoint: the server did not send the intermediate "
    "that signed its certificate. Run scripts/build-ca-bundle.sh and export the "
    "SSL_CERT_FILE it prints."
)


def _describe(exc: BaseException) -> str:
    """A transport failure's message, with the fixable case called out by name.

    The verification error can hang off the raised exception three different ways —
    ``URLError`` puts it in ``reason``, and re-raises put it in ``__cause__`` or
    ``__context__`` — so all three are followed rather than assuming one.
    """
    seen: set[int] = set()
    queue: list[BaseException] = [exc]
    while queue:
        current = queue.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            return f"{TLS_CHAIN_HELP} Underlying error: {exc}"
        reason = getattr(current, "reason", None)
        queue.extend(
            item
            for item in (reason, current.__cause__, current.__context__)
            if isinstance(item, BaseException)
        )
    return str(exc)


@runtime_checkable
class JsonTransport(Protocol):
    def get_json(self, url: str, params: Mapping[str, str]) -> Any: ...


@runtime_checkable
class JsonPostTransport(Protocol):
    """The seam for a feed that only answers a POST carrying a JSON body (SalesWeb).

    Separate from :class:`JsonTransport` rather than a second method on it, so that the
    parcel adapter and every GET-only test double stay valid transports.
    """

    def post_json(self, url: str, body: Mapping[str, Any]) -> Any: ...


def cassette_key(url: str, params: Mapping[str, str]) -> str:
    query = urllib.parse.urlencode(sorted((key, str(value)) for key, value in params.items()))
    return f"{url}?{query}" if query else url


def cassette_post_key(url: str, body: Mapping[str, Any]) -> str:
    """A POST's identity is its URL *and* its canonicalised body — see the enrichment twin."""
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return f"POST {url} {canonical}"


class CassetteTransport:
    """Replay explicit request/response pairs and refuse every unrecorded request."""

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory)
        self._responses: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []
        for path in sorted(self.directory.glob("*.json")):
            recorded = json.loads(path.read_text(encoding="utf-8"))
            interactions = recorded if isinstance(recorded, list) else [recorded]
            for interaction in interactions:
                request = interaction["request"]
                if str(request.get("method", "GET")).upper() == "POST":
                    key = cassette_post_key(request["url"], request.get("body", {}))
                else:
                    key = cassette_key(request["url"], request.get("params", {}))
                self._responses[key] = interaction["response"]

    def _replay(self, key: str) -> Any:
        self.calls.append(key)
        response = self._responses.get(key)
        if response is None:
            raise ConnectorUnavailable(f"no cassette recorded for {key}")
        status = int(response.get("status", 200))
        if not 200 <= status < 300:
            raise ConnectorUnavailable(f"recorded HTTP {status} for {key}")
        return response.get("json")

    def get_json(self, url: str, params: Mapping[str, str]) -> Any:
        return self._replay(cassette_key(url, params))

    def post_json(self, url: str, body: Mapping[str, Any]) -> Any:
        return self._replay(cassette_post_key(url, body))


class UrllibTransport:
    """Live implementation; constructed only by an explicit operator CLI path."""

    def __init__(self, *, timeout_s: float = 20.0, user_agent: str = "mip/0.1 territorial"):
        self.timeout_s = timeout_s
        self.user_agent = user_agent

    def _send(self, request: urllib.request.Request) -> Any:
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:  # noqa: S310  # nosec B310
                return json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise ConnectorUnavailable(f"territorial feed unavailable: {_describe(exc)}") from exc

    def get_json(self, url: str, params: Mapping[str, str]) -> Any:
        query = urllib.parse.urlencode(sorted((key, str(value)) for key, value in params.items()))
        target = f"{url}?{query}" if query else url
        return self._send(urllib.request.Request(target, headers={"User-Agent": self.user_agent}))

    def post_json(self, url: str, body: Mapping[str, Any]) -> Any:
        return self._send(
            urllib.request.Request(
                url,
                data=json.dumps(body, sort_keys=True).encode("utf-8"),
                headers={"User-Agent": self.user_agent, "Content-Type": "application/json"},
                method="POST",
            )
        )


__all__ = [
    "TLS_CHAIN_HELP",
    "CassetteTransport",
    "JsonPostTransport",
    "JsonTransport",
    "UrllibTransport",
    "cassette_key",
    "cassette_post_key",
]
