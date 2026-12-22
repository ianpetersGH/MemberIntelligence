"""Self-tests for the issue #617 S2 admission corpus."""

from __future__ import annotations

from urllib.parse import unquote

from packages.retrieval.tests.fixtures.admission_partial import (
    ADMISSION_PARTIAL_FIXTURE,
    EMAIL_TOKEN,
    LARGE_VALUE_BYTES,
    PHONE_TOKEN,
    build_admission_partial_fixture,
)


def test_admission_partial_fixture_contains_every_adversarial_row() -> None:
    fixture = build_admission_partial_fixture()
    result = fixture.result

    assert len(result.sources) == 1
    assert PHONE_TOKEN in result.sources[0].excerpts[0]
    assert PHONE_TOKEN not in result.sources[0].title
    assert PHONE_TOKEN not in result.sources[0].url

    finding = fixture.three_citation_finding
    assert finding is result.findings[0]
    assert len(finding.citations) == 3
    assert sum(PHONE_TOKEN in citation.title for citation in finding.citations) == 1
    assert len({citation.excerpts[0] for citation in finding.citations}) == 3

    encoded = fixture.encoded_email_query_citation
    assert EMAIL_TOKEN not in encoded.url
    assert unquote(encoded.url).endswith(EMAIL_TOKEN)
    assert EMAIL_TOKEN not in encoded.title
    assert EMAIL_TOKEN not in encoded.excerpts[0]

    structured = result.structured_output
    assert structured is not None
    assert fixture.contaminated_structured_key in structured
    assert EMAIL_TOKEN in fixture.contaminated_structured_key
    assert len(fixture.large_structured_value) == LARGE_VALUE_BYTES
    assert structured["large_public_biography"] == fixture.large_structured_value
    assert structured["phone_only_payload"] == PHONE_TOKEN


def test_admission_partial_fixture_is_reusable_and_keeps_distinct_values() -> None:
    first = ADMISSION_PARTIAL_FIXTURE
    second = build_admission_partial_fixture()

    assert first.result.model_dump() == second.result.model_dump()
    assert first.clean_title_citation.excerpts != first.encoded_email_query_citation.excerpts
    assert first.contaminated_title_citation.title != first.clean_title_citation.title
