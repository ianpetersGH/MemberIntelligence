"""The credential rail on a stored query URL.

An ABSENT resolution's source is the query that was checked, so a connector's request URL
is now a value this system persists and prints in a dossier. FEC's live request carries
``api_key=`` in its query string; nothing that looks like that may reach the store.
"""

from __future__ import annotations

import pytest

from mip_enrichment.provenance import REDACTED, is_secret_param, sanitize_query_url

# --------------------------------------------------------------------------------------
# The named security test
# --------------------------------------------------------------------------------------


def test_a_stored_query_url_never_carries_an_api_key() -> None:
    """SECURITY: the FEC live URL shape, sanitized. The key is gone; the query survives."""
    live = (
        "https://api.open.fec.gov/v1/schedules/schedule_a/"
        "?contributor_name=Jane+Doe&contributor_state=NY&api_key=SUPERSECRETKEY123"
    )
    cleaned = sanitize_query_url(live)

    assert cleaned is not None
    assert "SUPERSECRETKEY123" not in cleaned
    assert f"api_key={REDACTED}" in cleaned
    # The citation is still a citation: the anchors that defined the query are intact.
    assert "contributor_name=Jane+Doe" in cleaned
    assert "contributor_state=NY" in cleaned


@pytest.mark.parametrize(
    "name",
    [
        "api_key",
        "apikey",
        "apiKey",
        "API-KEY",
        "key",
        "access_token",
        "token",
        "client_secret",
        "password",
        "signature",
        "X-Auth-Token",
        "session_id",
    ],
)
def test_every_credential_shaped_parameter_name_is_redacted(name: str) -> None:
    assert is_secret_param(name)
    cleaned = sanitize_query_url(f"https://example.org/q?{name}=brackett2&q=jane")
    assert cleaned is not None
    assert "brackett2" not in cleaned
    assert "q=jane" in cleaned


@pytest.mark.parametrize(
    "name", ["contributor_name", "forms", "per_page", "sort", "is_individual", "q"]
)
def test_ordinary_query_parameters_survive(name: str) -> None:
    assert not is_secret_param(name)


def test_userinfo_credentials_are_stripped_from_the_host() -> None:
    cleaned = sanitize_query_url("https://user:brackett2@example.org/search?q=jane")
    assert cleaned == "https://example.org/search?q=jane"


def test_a_fragment_is_discarded() -> None:
    """OAuth-style flows put tokens after the ``#``; a citation never needs one."""
    cleaned = sanitize_query_url("https://example.org/s?q=jane#access_token=abc123")
    assert cleaned is not None
    assert "abc123" not in cleaned


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        "   ",
        "not a url",
        "file:///etc/passwd",
        "data:text/plain,hello",
        "ftp://example.org/x",
        "https://",
    ],
)
def test_anything_that_is_not_a_web_query_comes_back_none(url: str | None) -> None:
    """Fail closed: no URL means no ABSENT, which is UNKNOWN — never an uncitable negative."""
    assert sanitize_query_url(url) is None


def test_a_port_and_path_are_preserved() -> None:
    assert (
        sanitize_query_url("HTTPS://Example.org:8443/v1/search?q=a")
        == "https://example.org:8443/v1/search?q=a"
    )
