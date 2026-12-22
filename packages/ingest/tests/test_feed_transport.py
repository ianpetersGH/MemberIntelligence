"""The POST half of the ingest transport seam — the twin of the enrichment suite.

Ingest keys on a full URL rather than a base + path, so the canonicalisation is pinned
separately here rather than assumed to follow from the enrichment tests.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.error import URLError

import pytest

from mip_contracts.errors import ConnectorUnavailable
from mip_ingest.feeds.transport import (
    CassetteTransport,
    JsonPostTransport,
    JsonTransport,
    UrllibTransport,
)

URL = "https://pad.tax.ny.gov/api/nimu-pad-sales-web/SALESWEBUC/fetchSalesWebData"
BODY: dict[str, Any] = {"data": {"munis": ["992800"], "limit": 500, "offset": 0}}


def _cassette(tmp_path: Path, interactions: list[dict[str, Any]]) -> CassetteTransport:
    directory = tmp_path / "cassette"
    directory.mkdir()
    (directory / "recorded.json").write_text(json.dumps(interactions), encoding="utf-8")
    return CassetteTransport(directory)


def test_a_recorded_post_replays_whatever_order_the_body_was_assembled_in(tmp_path: Path) -> None:
    transport = _cassette(
        tmp_path,
        [
            {
                "request": {"method": "POST", "url": URL, "body": BODY},
                "response": {"status": 200, "json": {"status": "success"}},
            }
        ],
    )
    shuffled = {"data": {"offset": 0, "limit": 500, "munis": ["992800"]}}
    assert transport.post_json(URL, shuffled) == {"status": "success"}


def test_an_unrecorded_post_is_an_outage_and_never_an_empty_result(tmp_path: Path) -> None:
    transport = _cassette(tmp_path, [])
    with pytest.raises(ConnectorUnavailable, match="no cassette recorded"):
        transport.post_json(URL, BODY)


def test_a_recorded_non_2xx_post_replays_as_an_outage(tmp_path: Path) -> None:
    transport = _cassette(
        tmp_path,
        [{"request": {"method": "POST", "url": URL, "body": BODY}, "response": {"status": 500}}],
    )
    with pytest.raises(ConnectorUnavailable, match="recorded HTTP 500"):
        transport.post_json(URL, BODY)


def test_a_post_body_and_a_query_string_never_collide_on_one_url(tmp_path: Path) -> None:
    transport = _cassette(
        tmp_path,
        [
            {"request": {"url": URL, "params": {"munis": "992800"}}, "response": {"json": "get"}},
            {"request": {"method": "POST", "url": URL, "body": BODY}, "response": {"json": "post"}},
        ],
    )
    assert transport.get_json(URL, {"munis": "992800"}) == "get"
    assert transport.post_json(URL, BODY) == "post"


def test_the_live_transport_posts_a_json_body_to_the_url_verbatim(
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

    assert UrllibTransport().post_json(URL, BODY) == {"status": "success"}
    assert sent == {
        "url": URL,
        "method": "POST",
        "body": BODY,
        "content_type": "application/json",
    }


def test_a_live_post_failure_degrades_like_every_other_transport_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _urlopen(request: Any, timeout: float) -> Any:
        raise URLError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", _urlopen)
    with pytest.raises(ConnectorUnavailable, match="territorial feed unavailable"):
        UrllibTransport().post_json(URL, BODY)


def test_the_two_protocols_are_split_so_the_parcel_double_stays_a_valid_transport() -> None:
    class GetOnly:
        def get_json(self, url: str, params: Any) -> Any:
            return {}

    assert isinstance(GetOnly(), JsonTransport)
    assert not isinstance(GetOnly(), JsonPostTransport)
    assert isinstance(UrllibTransport(), JsonPostTransport)


def test_an_incomplete_server_chain_names_its_own_remedy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one transport failure with a documented fix says so, instead of hiding behind a
    generic outage message that sends the next operator hunting."""
    import ssl

    def _urlopen(request: Any, timeout: float) -> Any:
        raise URLError(
            ssl.SSLCertVerificationError(
                1, "[SSL: CERTIFICATE_VERIFY_FAILED] unable to get local issuer certificate"
            )
        )

    monkeypatch.setattr("urllib.request.urlopen", _urlopen)
    with pytest.raises(ConnectorUnavailable) as caught:
        UrllibTransport().post_json(URL, BODY)

    message = str(caught.value)
    assert "TLS chain incomplete" in message
    assert "scripts/build-ca-bundle.sh" in message
    assert "SSL_CERT_FILE" in message


def test_an_ordinary_transport_failure_is_not_dressed_up_as_a_tls_problem(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _urlopen(request: Any, timeout: float) -> Any:
        raise URLError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", _urlopen)
    with pytest.raises(ConnectorUnavailable) as caught:
        UrllibTransport().post_json(URL, BODY)
    assert "TLS chain incomplete" not in str(caught.value)
