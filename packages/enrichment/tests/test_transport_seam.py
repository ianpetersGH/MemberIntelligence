"""The POST half of the transport seam (SalesWeb prerequisite).

The GET half is exercised by every connector suite already. What is new here is that a
request's identity now includes a JSON *body*, so these tests pin the two things that
would silently rot: that the cassette key is canonical (order-independent), and that an
unrecorded POST is an outage rather than an empty result.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.error import URLError

import pytest

from mip_contracts.errors import ConnectorUnavailable
from mip_enrichment.connectors.transport import (
    Cassette,
    CassetteMiss,
    JsonPostTransport,
    JsonTransport,
    UrllibTransport,
)

PATH = "/SALESWEBUC/fetchSalesWebData"
BODY: dict[str, Any] = {"data": {"munis": ["992800", "994800"], "limit": 100, "offset": 0}}


def _cassette(**overrides: Any) -> Cassette:
    request: dict[str, Any] = {"method": "POST", "path": PATH, "body": BODY}
    response: dict[str, Any] = {"status": 200, "json": {"status": "success"}}
    request.update(overrides.pop("request", {}))
    response.update(overrides.pop("response", {}))
    return Cassette([{"request": request, "response": response}])


def test_a_recorded_post_replays_whatever_order_the_body_was_assembled_in() -> None:
    # The connector builds its dict in its own order; the recording was made in another.
    # If the key were not canonical this would be a miss, and a miss looks like an outage.
    shuffled = {"data": {"offset": 0, "limit": 100, "munis": ["992800", "994800"]}}
    assert _cassette().post_json(PATH, shuffled) == {"status": "success"}


def test_an_unrecorded_post_is_an_outage_and_never_an_empty_result() -> None:
    cassette = _cassette()
    with pytest.raises(CassetteMiss, match="no recorded interaction"):
        cassette.post_json(PATH, {"data": {"munis": ["999999"]}})


def test_a_recorded_non_2xx_post_replays_as_an_outage() -> None:
    with pytest.raises(ConnectorUnavailable, match="recorded HTTP 503"):
        _cassette(response={"status": 503}).post_json(PATH, BODY)


def test_a_post_body_and_a_query_string_never_collide_on_one_path() -> None:
    """Same path, one GET and one POST. Each must replay its own recording."""
    cassette = Cassette(
        [
            {
                "request": {"path": PATH, "params": {"munis": "992800"}},
                "response": {"json": "from-the-get"},
            },
            {
                "request": {"method": "POST", "path": PATH, "body": BODY},
                "response": {"json": "from-the-post"},
            },
        ]
    )
    assert cassette.get_json(PATH, {"munis": "992800"}) == "from-the-get"
    assert cassette.post_json(PATH, BODY) == "from-the-post"


def test_every_replayed_request_is_recorded_for_inspection() -> None:
    cassette = _cassette()
    cassette.post_json(PATH, BODY)
    [seen] = cassette.requests
    assert seen.startswith(f"POST {PATH} ")
    # The body travels in the key, so a request-line test can assert on what was asked.
    assert '"munis":["992800","994800"]' in seen


def test_the_live_transport_posts_a_json_body_and_declares_its_content_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: dict[str, Any] = {}

    class _Response:
        def read(self) -> bytes:
            return b'{"status":"success"}'

        def __enter__(self) -> _Response:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    def _urlopen(request: Any, timeout: float) -> _Response:
        sent["url"] = request.full_url
        sent["method"] = request.get_method()
        sent["body"] = json.loads(request.data.decode("utf-8"))
        sent["content_type"] = request.get_header("Content-type")
        return _Response()

    monkeypatch.setattr("urllib.request.urlopen", _urlopen)
    transport = UrllibTransport("https://pad.tax.ny.gov/api/nimu-pad-sales-web")

    assert transport.post_json(PATH, BODY) == {"status": "success"}
    assert (
        sent["url"] == "https://pad.tax.ny.gov/api/nimu-pad-sales-web/SALESWEBUC/fetchSalesWebData"
    )
    assert sent["method"] == "POST"
    assert sent["body"] == BODY
    assert sent["content_type"] == "application/json"


def test_a_live_post_failure_degrades_like_every_other_transport_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _urlopen(request: Any, timeout: float) -> Any:
        raise URLError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", _urlopen)
    with pytest.raises(ConnectorUnavailable, match="URLError"):
        UrllibTransport("https://pad.tax.ny.gov").post_json(PATH, BODY)


def test_the_two_protocols_are_split_so_a_get_only_double_stays_a_valid_transport() -> None:
    """The reason ``post_json`` is not a second method on ``JsonTransport``."""

    class GetOnly:
        def get_json(self, path: str, params: Any) -> Any:
            return {}

    assert isinstance(GetOnly(), JsonTransport)
    assert not isinstance(GetOnly(), JsonPostTransport)
    for both in (Cassette([]), UrllibTransport("https://example.test")):
        assert isinstance(both, JsonTransport)
        assert isinstance(both, JsonPostTransport)
