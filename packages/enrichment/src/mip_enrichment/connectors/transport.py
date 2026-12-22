"""The transport seam every free connector fetches through (Architecture F, A8–A9).

One protocol, two implementations, and the rule that CI never reaches the network.

``JsonTransport``
    A single method — ``get_json(path, params)`` — because most of the public feeds are a
    GET returning JSON. Keeping the seam this narrow is what makes a *recorded* response and
    a *live* response indistinguishable to a connector: there is one thing to record.

``JsonPostTransport``
    The same seam for feeds that only answer a POST carrying a JSON body — NYS ORPTS
    SalesWeb is the first. It is a *separate* protocol rather than a second method on
    ``JsonTransport`` so that a GET-only connector (and a GET-only test double) stays a
    valid transport: widening the one protocol would retroactively break every fake that
    never needed a POST. ``Cassette`` and ``UrllibTransport`` implement both.

``Cassette``
    Replays recorded interactions from a JSON file. A request the cassette has never seen
    raises :class:`CassetteMiss`, which is a :class:`~mip_contracts.errors.ConnectorUnavailable`
    — the F3.7 path — so an unrecorded call degrades a connector's fields to UNKNOWN in a
    test exactly as an outage would in production, and never silently answers "nothing
    found". A cassette that answered an unrecorded request with an empty result would be
    manufacturing negative evidence out of a missing fixture.

``UrllibTransport``
    The live one. Deliberately stdlib: ``httpx`` + ``tenacity`` per Tech §1 remain the
    eventual destination, and this class is the only thing that has to change to get there,
    because both protocols hide it.

**Nothing constructs a live transport by default.** A connector with no endpoint configured
raises ``ConnectorUnavailable`` before any socket exists, which is why the suite cannot
reach the network even if a test forgot its cassette.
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
    """A GET returning parsed JSON. Only transport failures raise (Tech §3)."""

    def get_json(self, path: str, params: Mapping[str, str]) -> Any: ...


@runtime_checkable
class JsonPostTransport(Protocol):
    """A POST of a JSON body returning parsed JSON. Same failure contract as the GET."""

    def post_json(self, path: str, body: Mapping[str, Any]) -> Any: ...


class CassetteMiss(ConnectorUnavailable):
    """An unrecorded request. Degrades like an outage; never answers "not found"."""


def _key(path: str, params: Mapping[str, str]) -> str:
    query = urllib.parse.urlencode(sorted((k, str(v)) for k, v in params.items()))
    return f"{path.rstrip('/')}?{query}" if query else path.rstrip("/")


def _post_key(path: str, body: Mapping[str, Any]) -> str:
    """A POST's identity is its path *and* its body, canonicalised.

    ``sort_keys`` is what makes the key stable: a recorded interaction has to match the
    request a connector builds today regardless of the order its dict happened to be
    assembled in. The ``POST `` prefix keeps this namespace disjoint from the GET keys, so
    a cassette can hold both without one shadowing the other.
    """
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return f"POST {path.rstrip('/')} {canonical}"


class Cassette:
    """Recorded HTTP, replayed (Architecture F A8–A9).

    File format — a list of interactions, each an explicit request/response pair::

        [
          {"request": {"path": "/edgar/search", "params": {"q": "..."}},
           "response": {"status": 200, "json": {"results": []}}},
          {"request": {"method": "POST", "path": "/SALESWEBUC/fetchSalesWebData",
                       "body": {"data": {"munis": ["992800"]}}},
           "response": {"status": 200, "json": {"status": "success"}}}
        ]

    ``method`` defaults to ``GET``; a POST interaction is keyed on its body instead of its
    query string. A response carrying a non-2xx ``status`` replays as an outage, so the
    failure modes are recordable too, not just the happy path.
    """

    def __init__(self, interactions: list[dict[str, Any]]) -> None:
        self._by_key: dict[str, dict[str, Any]] = {}
        for entry in interactions:
            request = entry.get("request", {})
            path = request.get("path", "")
            if str(request.get("method", "GET")).upper() == "POST":
                key = _post_key(path, request.get("body", {}))
            else:
                key = _key(path, request.get("params", {}))
            self._by_key[key] = entry.get("response", {})
        #: Every request replayed, in order — tests assert what was asked, not just answered.
        self.requests: list[str] = []

    @classmethod
    def from_file(cls, path: str | Path) -> Cassette:
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    @classmethod
    def from_dir(cls, directory: str | Path) -> Cassette:
        """Every ``*.json`` in a directory, merged — one file per recorded scenario."""
        interactions: list[dict[str, Any]] = []
        for file in sorted(Path(directory).glob("*.json")):
            interactions.extend(json.loads(file.read_text(encoding="utf-8")))
        return cls(interactions)

    def _replay(self, key: str) -> Any:
        self.requests.append(key)
        response = self._by_key.get(key)
        if response is None:
            raise CassetteMiss(f"no recorded interaction for {key}")
        status = int(response.get("status", 200))
        if not 200 <= status < 300:
            raise ConnectorUnavailable(f"recorded HTTP {status} for {key}")
        return response.get("json")

    def get_json(self, path: str, params: Mapping[str, str]) -> Any:
        return self._replay(_key(path, params))

    def post_json(self, path: str, body: Mapping[str, Any]) -> Any:
        return self._replay(_post_key(path, body))


class UrllibTransport:
    """The live seam. Never constructed unless an operator configured an endpoint."""

    def __init__(
        self, base_url: str, *, timeout_s: float = 15.0, user_agent: str = "mip/0.1"
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self.user_agent = user_agent

    def _send(self, request: urllib.request.Request) -> Any:
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:  # noqa: S310  # nosec B310
                return json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            # A transport failure is the only thing a connector may raise (F3.7): the
            # planner turns it into UNKNOWN plus a completeness impact, never a zero.
            raise ConnectorUnavailable(f"{type(exc).__name__}: {_describe(exc)}") from exc

    def get_json(self, path: str, params: Mapping[str, str]) -> Any:
        query = urllib.parse.urlencode(sorted((k, str(v)) for k, v in params.items()))
        url = f"{self.base_url}/{path.lstrip('/')}" + (f"?{query}" if query else "")
        return self._send(urllib.request.Request(url, headers={"User-Agent": self.user_agent}))

    def post_json(self, path: str, body: Mapping[str, Any]) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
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
    "Cassette",
    "CassetteMiss",
    "JsonPostTransport",
    "JsonTransport",
    "UrllibTransport",
]
