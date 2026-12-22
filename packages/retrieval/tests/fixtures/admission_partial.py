"""Adversarial retrieval payloads for issue #617 S2.

The values in this module are deliberately provider-shaped contracts rather than raw
JSON.  Later admission slices can exercise each boundary row without manufacturing a
slightly different payload in every test.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from urllib.parse import quote

from mip_contracts.retrieval import (
    DateBasis,
    ProviderRetrievalResult,
    RetrievalConfidence,
    RetrievalFinding,
    RetrievalMode,
    RetrievalTier,
    RetrievalUsage,
    RetrievedSource,
)

PHONE_TOKEN = "(555) 123-4567"
EMAIL_TOKEN = "jane.doe@acme.com"
PHONE_SOURCE_URL = "https://public.example.test/people/jordan-vale"
ENCODED_EMAIL_URL = "https://public.example.test/search?q=" + quote(EMAIL_TOKEN, safe="")
LARGE_VALUE_BYTES = 300 * 1024


def _source(
    url: str,
    *,
    title: str,
    excerpts: tuple[str, ...],
) -> RetrievedSource:
    return RetrievedSource(
        url=url,
        title=title,
        excerpts=excerpts,
        date_basis=DateBasis.undated,
    )


@dataclass(frozen=True)
class AdmissionPartialFixture:
    """Named rows in the partial-admission corpus.

    ``result`` contains every row.  The named fields make it possible for a consumer to
    assert a structural property against the source object itself rather than trusting a
    label such as ``"contaminated_title"``.
    """

    result: ProviderRetrievalResult
    phone_excerpt_source: RetrievedSource
    three_citation_finding: RetrievalFinding
    contaminated_title_citation: RetrievedSource
    clean_title_citation: RetrievedSource
    encoded_email_query_citation: RetrievedSource
    contaminated_structured_key: str
    large_structured_value: str
    contact_only_value: str


def build_admission_partial_fixture() -> AdmissionPartialFixture:
    """Build all D08/D09/D10 adversarial rows in one provider result."""

    phone_excerpt_source = _source(
        PHONE_SOURCE_URL,
        title="Jordan Vale | Public biography",
        excerpts=(f"Jordan Vale leads public-interest operations. Press contact: {PHONE_TOKEN}.",),
    )
    contaminated_title_citation = _source(
        "https://sources.example.test/people/jordan-vale",
        title=f"Jordan Vale — call {PHONE_TOKEN}",
        excerpts=("The page describes Jordan's public leadership work.",),
    )
    clean_title_citation = _source(
        "https://sources.example.test/leadership/jordan-vale",
        title="Jordan Vale joins the leadership team",
        excerpts=("A clean citation sibling with distinct content.",),
    )
    encoded_email_query_citation = _source(
        ENCODED_EMAIL_URL,
        title="Jordan Vale contact-free public profile",
        excerpts=("The query contains encoded contact material; this text does not.",),
    )
    three_citation_finding = RetrievalFinding(
        field_path="leadership.role",
        citations=(
            contaminated_title_citation,
            clean_title_citation,
            encoded_email_query_citation,
        ),
        reasoning="Three independently retained citation records for one public finding.",
        confidence=RetrievalConfidence.high,
    )

    contaminated_structured_key = f"press contact {EMAIL_TOKEN}"
    large_structured_value = "A" * LARGE_VALUE_BYTES
    contact_only_value = PHONE_TOKEN
    structured_output: dict[str, Any] = {
        contaminated_structured_key: "Jordan Vale's public leadership profile",
        "large_public_biography": large_structured_value,
        "phone_only_payload": contact_only_value,
        "clean_public_value": "Distinct structured content survives alongside the rows.",
    }
    result = ProviderRetrievalResult(
        provider_name="parallel",
        status="completed",
        mode=RetrievalMode.search,
        tier=RetrievalTier.standard,
        sources=(phone_excerpt_source,),
        findings=(three_citation_finding,),
        structured_output=structured_output,
        usage=RetrievalUsage(
            requests=1,
            billable_units=1,
            configured_price=Decimal("0.01"),
            computed_cost=Decimal("0.01"),
        ),
        duration_ms=1200,
    )
    return AdmissionPartialFixture(
        result=result,
        phone_excerpt_source=phone_excerpt_source,
        three_citation_finding=three_citation_finding,
        contaminated_title_citation=contaminated_title_citation,
        clean_title_citation=clean_title_citation,
        encoded_email_query_citation=encoded_email_query_citation,
        contaminated_structured_key=contaminated_structured_key,
        large_structured_value=large_structured_value,
        contact_only_value=contact_only_value,
    )


def admission_partial_result() -> ProviderRetrievalResult:
    """Return the complete adversarial provider result for admission tests."""

    return build_admission_partial_fixture().result


__all__ = [
    "ADMISSION_PARTIAL_FIXTURE",
    "EMAIL_TOKEN",
    "ENCODED_EMAIL_URL",
    "LARGE_VALUE_BYTES",
    "PHONE_SOURCE_URL",
    "PHONE_TOKEN",
    "AdmissionPartialFixture",
    "admission_partial_result",
    "build_admission_partial_fixture",
]


ADMISSION_PARTIAL_FIXTURE = build_admission_partial_fixture()
