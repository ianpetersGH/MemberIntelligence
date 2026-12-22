"""Unit tests for mandatory content admission (issue #465, slice G2).

Covers the deterministic transformation semantics, the recursive scan coverage,
URL/evidence redaction, arbitrary-domain passes, evidence determinism, injected
timestamps, the ``ContentAdmission`` protocol, and the no-plaintext / no-I/O
guarantees.
"""

from __future__ import annotations

import ast
import json
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from urllib.parse import quote

import pytest
from packages.retrieval.tests.fixtures.admission_partial import (
    EMAIL_TOKEN,
    PHONE_TOKEN,
    build_admission_partial_fixture,
)

import mip_retrieval.admission as admission_module
from mip_contracts.retrieval import (
    AdmissionDecision,
    AdmissionDisposition,
    AdmissionOutcome,
    AdmissionPolicy,
    ContentAdmission,
    DateBasis,
    ProviderRetrievalResult,
    QuarantineRule,
    RetrievalConfidence,
    RetrievalFinding,
    RetrievalUsage,
    RetrievedSource,
)
from mip_retrieval.admission import (
    _MAX_SCAN_CHARS,
    ContentAdmissionFilter,
    _safe_quarantine_url,
)

NOW = datetime(2026, 8, 30, 12, 0, 0, tzinfo=UTC)

_PHONE = "(555) 123-4567"
_EMAIL = "jane.doe@acme.com"
#: A street address is admissible content since ADR-0029 (issue #589); it appears below
#: only as a positive case.
_STREET = "742 Evergreen Terrace"

_SRC = Path(__file__).resolve().parents[1] / "src" / "mip_retrieval"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _source(
    url: str = "https://example.com/profile",
    title: str = "A clean title",
    excerpts: tuple[str, ...] = ("A clean excerpt about public work history.",),
    published_at: object = None,
) -> RetrievedSource:
    return RetrievedSource(
        url=url,
        title=title,
        excerpts=excerpts,
        published_at=published_at,  # type: ignore[arg-type]
        date_basis=DateBasis.stated if published_at else DateBasis.undated,
    )


def _finding(
    field_path: str = "person.email",
    citations: tuple[RetrievedSource, ...] = (),
    reasoning: str = "Confirmed from a public professional profile.",
) -> RetrievalFinding:
    return RetrievalFinding(
        field_path=field_path,
        citations=citations,
        reasoning=reasoning,
        confidence=RetrievalConfidence.medium,
    )


def _result(**overrides: object) -> ProviderRetrievalResult:
    fields: dict[str, object] = {
        "provider_name": "acme",
        "status": "ok",
        "mode": "search",
        "tier": "standard",
    }
    fields.update(overrides)
    return ProviderRetrievalResult(**fields)  # type: ignore[arg-type]


def _redact_policy() -> AdmissionPolicy:
    """The explicit compatibility policy used by tests of surgical redaction."""
    return AdmissionPolicy(
        email=AdmissionDisposition.redact_token,
        phone=AdmissionDisposition.redact_token,
    )


def _filter() -> ContentAdmissionFilter:
    return ContentAdmissionFilter(now=NOW, policy=_redact_policy())


def _encode(value: str, passes: int) -> str:
    for _ in range(passes):
        value = quote(value, safe="")
    return value


def _nested_url(depth: int, leaf_query: str) -> str:
    value = f"https://leaf.example.test/search?{leaf_query}"
    for index in range(depth):
        value = f"https://node-{index}.example.test/search?next={quote(value, safe='')}"
    return value


def _result_with_text_at(location: str, text: str) -> ProviderRetrievalResult:
    """Place arbitrary text at one caller-visible non-URL schema location."""
    if location == "source.title":
        return _result(sources=(_source(title=text, excerpts=()),))
    if location == "source.excerpt":
        return _result(sources=(_source(excerpts=(text,)),))
    if location == "finding.field_path":
        return _result(findings=(_finding(field_path=text),))
    if location == "finding.reasoning":
        return _result(findings=(_finding(reasoning=text),))
    if location == "structured.key":
        return _result(structured_output={text: "clean value"})
    if location == "structured.value":
        return _result(structured_output={"section": text})
    if location == "warning":
        return _result(warnings=(text,))
    raise AssertionError(f"unhandled test location {location}")


# ---------------------------------------------------------------------------
# Outcomes: admitted / quarantined / rejected
# ---------------------------------------------------------------------------


def test_clean_result_is_admitted_intact() -> None:
    source = _source()
    finding = _finding()
    decision = _filter().admit(
        _result(
            sources=(source,),
            findings=(finding,),
            structured_output={"name": "Jane", "employer": "Acme"},
            warnings=("provider degraded fields",),
            usage=RetrievalUsage(requests=2, billable_units=3),
            duration_ms=4321,
        )
    )
    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.quarantines == ()
    assert decision.admitted is not None
    assert decision.admitted.sources == (source,)
    assert decision.admitted.findings == (finding,)
    assert decision.admitted.structured_output == {"name": "Jane", "employer": "Acme"}
    assert decision.admitted.warnings == ("provider degraded fields",)
    assert decision.admitted.usage.requests == 2
    assert decision.admitted.usage.billable_units == 3
    assert decision.admitted.duration_ms == 4321


def test_empty_result_is_admitted() -> None:
    decision = _filter().admit(_result())
    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.admitted is not None
    assert decision.admitted.sources == ()
    assert decision.admitted.findings == ()
    assert decision.admitted.structured_output is None


def test_useful_content_survives_a_contact_token() -> None:
    fixture = build_admission_partial_fixture()
    decision = _filter().admit(fixture.result)

    assert decision.outcome is AdmissionOutcome.quarantined
    assert decision.admitted is not None
    source = decision.admitted.sources[0]
    assert source.url == fixture.phone_excerpt_source.url
    assert source.title == fixture.phone_excerpt_source.title
    assert source.excerpts == (
        "Jordan Vale leads public-interest operations. Press contact: [contact detail removed].",
    )
    finding = decision.admitted.findings[0]
    assert len(finding.citations) == 2
    assert finding.citations[0].title == "Jordan Vale — call [contact detail removed]"
    assert finding.citations[1] == fixture.clean_title_citation
    assert decision.admitted.structured_output == {
        "clean_public_value": "Distinct structured content survives alongside the rows."
    }
    assert {row.location for row in decision.redactions} == {
        "sources[0].excerpts[0]",
        "findings[0].citations[0].title",
    }
    assert all(row.retained for row in decision.redactions)
    assert all(not row.retained for row in decision.quarantines)
    blob = decision.model_dump_json()
    assert PHONE_TOKEN not in blob
    assert EMAIL_TOKEN not in blob


def test_chunk_seam_contact_is_redacted_and_large_chunkable_value_survives() -> None:
    seam_value = "x" * (_MAX_SCAN_CHARS - 4) + "202-555-0100 remains grounded"
    large_value = ("public record " * 19_000)[: 250 * 1024]
    decision = _filter().admit(
        _result(structured_output={"seam": seam_value, "large": large_value})
    )

    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.admitted is not None
    assert decision.admitted.structured_output is not None
    assert "202-555-0100" not in decision.admitted.structured_output["seam"]
    assert decision.admitted.structured_output["large"] == large_value
    assert [row.location for row in decision.redactions] == ["structured_output.seam"]


@pytest.mark.parametrize(
    "value",
    [
        " " * 3900 + "a" * 80 + "@example.test" + " x" * 100,
        "x" * (_MAX_SCAN_CHARS - 5) + " 202-555-0100 remains",
        "x" * (_MAX_SCAN_CHARS - 8) + " (202) 555-0100 remains",
    ],
)
def test_each_contact_across_a_chunk_seam_has_one_complete_redaction(value: str) -> None:
    result = admission_module._admit_text(value, "value", None, _redact_policy())

    assert result.drops == ()
    assert len(result.redactions) == 1
    assert result.redactions[0].count == 1
    assert not admission_module.find_contact_details(result.value)


def test_clean_and_encoded_contact_urls_are_resolved_across_chunk_seams() -> None:
    prefix = "x " * 1970
    clean_url = "https://example.test/" + "a" * 180
    unsafe_url = "https://example.test/search?q=person%40example.com"

    clean = admission_module._admit_text(
        prefix + clean_url + " okay", "value", None, _redact_policy()
    )
    unsafe = admission_module._admit_text(
        "x " * 2035 + unsafe_url + " okay", "value", None, _redact_policy()
    )
    assert clean.drops == ()
    assert clean.value.endswith(clean_url + " okay")
    assert {row.rule for row in unsafe.drops} == {QuarantineRule.email}


def test_default_policy_retains_phone_and_encoded_email_url_identity() -> None:
    policy = AdmissionPolicy()
    direct = admission_module._admit_text(PHONE_TOKEN, "value", None, policy)
    encoded = admission_module._admit_text(
        "https://example.test/?q=person%40example.com", "value", None, policy
    )
    assert direct.value == PHONE_TOKEN and direct.useful and direct.drops == ()
    assert direct.redactions[0].disposition is AdmissionDisposition.retain
    assert encoded.value == "https://example.test/?q=person%40example.com"
    assert encoded.useful and encoded.drops == ()

    source = _source(url="https://example.test/?q=person%40example.com", title="", excerpts=())
    decision = ContentAdmissionFilter(now=NOW, policy=policy).admit(_result(sources=(source,)))
    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.admitted is not None
    assert decision.admitted.sources == (source,)
    assert [row.location for row in decision.redactions] == ["sources[0].url"]
    assert decision.redactions[0].disposition is AdmissionDisposition.retain


def test_default_policy_preserves_contact_bearing_structured_keys_unchanged() -> None:
    email_key = "home public-contact-person@example.test"
    second_email_key = "work public-contact-person@example.test"
    phone_key = "office-212-555-0199"
    nested_phone = "212-555-0177"
    structured = {
        email_key: {phone_key: f"listed directory entry: {nested_phone}"},
        second_email_key: {"status": "listed"},
    }

    decision = ContentAdmissionFilter(now=NOW).admit(_result(structured_output=structured))

    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.admitted is not None
    assert decision.admitted.structured_output == structured
    assert {(row.rule, row.disposition) for row in decision.redactions} == {
        (QuarantineRule.email, AdmissionDisposition.retain),
        (QuarantineRule.phone, AdmissionDisposition.retain),
    }
    assert decision.quarantines == ()
    assert email_key not in repr(decision.redactions)
    assert second_email_key not in repr(decision.redactions)
    assert phone_key not in repr(decision.redactions)
    assert nested_phone not in repr(decision.redactions)
    assert any("key[sha256:" in row.location for row in decision.redactions)
    email_locations = {
        row.location for row in decision.redactions if row.rule is QuarantineRule.email
    }
    assert len(email_locations) == 2, "distinct structured keys need distinct audit identities"


def test_mixed_structured_key_policy_drops_owning_section_without_rewriting_key() -> None:
    contaminated_key = "email-person@example.test-phone-212-555-0199"
    decision = ContentAdmissionFilter(
        now=NOW,
        policy=AdmissionPolicy(phone=AdmissionDisposition.redact_token),
    ).admit(
        _result(
            structured_output={
                "unsafe_section": {contaminated_key: "value"},
                "safe_section": {"status": "retained"},
            }
        )
    )

    assert decision.outcome is AdmissionOutcome.quarantined
    assert decision.admitted is not None
    assert decision.admitted.structured_output == {"safe_section": {"status": "retained"}}
    assert contaminated_key not in repr(decision)
    assert {row.rule for row in decision.quarantines} == {
        QuarantineRule.email,
        QuarantineRule.phone,
    }


def test_scan_incomplete_is_recorded_not_silently_admitted() -> None:
    value = "public " * ((_MAX_SCAN_CHARS * 64 // 7) + 2)
    decision = _filter().admit(_result(structured_output={"too_large": value, "safe": "retained"}))

    assert decision.outcome is AdmissionOutcome.quarantined
    assert decision.admitted is not None
    assert decision.admitted.structured_output == {"safe": "retained"}
    assert {row.rule for row in decision.quarantines} == {
        QuarantineRule.email,
        QuarantineRule.phone,
    }
    assert all("scan_incomplete" in row.detail for row in decision.quarantines)


def test_policy_can_retain_or_drop_without_changing_the_rule_set() -> None:
    retain = ContentAdmissionFilter(
        now=NOW,
        policy=AdmissionPolicy(
            email=AdmissionDisposition.retain,
            phone=AdmissionDisposition.retain,
        ),
    ).admit(_result(warnings=(f"Public office: {_PHONE}.",)))
    assert retain.outcome is AdmissionOutcome.admitted
    assert retain.admitted is not None
    assert retain.admitted.warnings == (f"Public office: {_PHONE}.",)
    assert [row.rule for row in retain.redactions] == [QuarantineRule.phone]

    drop = ContentAdmissionFilter(
        now=NOW,
        policy=AdmissionPolicy(phone=AdmissionDisposition.drop_container),
    ).admit(_result(warnings=(f"Public office: {_PHONE}.", "safe")))
    assert drop.outcome is AdmissionOutcome.quarantined
    assert drop.admitted is not None
    assert drop.admitted.warnings == ("safe",)


def test_contaminated_source_title_is_redacted_in_place() -> None:
    contaminated = _source(url="https://bad.example.com/a", title=f"Call {_PHONE} now")
    clean_a = _source(url="https://clean.example.com/1")
    clean_b = _source(url="https://clean.example.com/2")
    decision = _filter().admit(_result(sources=(clean_a, contaminated, clean_b)))

    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.admitted is not None
    assert [s.url for s in decision.admitted.sources] == [
        "https://clean.example.com/1",
        "https://bad.example.com/a",
        "https://clean.example.com/2",
    ]
    assert decision.admitted.sources[1].title == "Call [contact detail removed] now"
    assert [row.location for row in decision.redactions] == ["sources[1].title"]


@pytest.mark.parametrize(
    "excerpts",
    [
        (f"Reach {_EMAIL} today.", "clean excerpt"),
        ("clean excerpt", f"Reach {_EMAIL} today."),
        ("clean one", f"Reach {_EMAIL} today.", "clean two"),
        (f"Reach {_EMAIL} today.",),
    ],
    ids=["first", "last", "middle", "sole"],
)
def test_contaminated_excerpt_at_any_position_is_redacted(excerpts: tuple[str, ...]) -> None:
    decision = _filter().admit(
        _result(
            sources=(
                _source(url="https://clean.example.com/1"),
                _source(url="https://contaminated.example.com/2", excerpts=excerpts),
            )
        )
    )
    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.admitted is not None
    assert [s.url for s in decision.admitted.sources] == [
        "https://clean.example.com/1",
        "https://contaminated.example.com/2",
    ]
    assert _EMAIL not in decision.admitted.model_dump_json()
    assert any(row.location.startswith("sources[1].excerpts[") for row in decision.redactions)


def test_contaminated_finding_reasoning_is_redacted() -> None:
    contaminated = _finding(field_path="a", reasoning=f"email {_EMAIL} for details")
    clean = _finding(field_path="b")
    decision = _filter().admit(_result(findings=(contaminated, clean)))

    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.admitted is not None
    assert [f.field_path for f in decision.admitted.findings] == ["a", "b"]
    assert decision.admitted.findings[0].reasoning == "email [contact detail removed] for details"
    assert [row.location for row in decision.redactions] == ["findings[0].reasoning"]


def test_contaminated_citation_metadata_is_redacted_in_place() -> None:
    citation = _source(
        url="https://listing.example.com/property",
        title="Charming home",
        excerpts=(f"Reach the listing agent at {_EMAIL}.",),
    )
    decision = _filter().admit(
        _result(
            findings=(
                _finding(
                    citations=(citation,),
                ),
            )
        )
    )

    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.admitted is not None
    assert len(decision.admitted.findings) == 1
    assert _EMAIL not in decision.admitted.model_dump_json()
    assert [row.location for row in decision.redactions] == ["findings[0].citations[0].excerpts[0]"]


def test_citation_title_contamination_is_redacted() -> None:
    citation = _source(url="https://listing.example.com/property", title=f"Call {_PHONE}")
    decision = _filter().admit(
        _result(
            findings=(
                _finding(citations=(citation,)),
                _finding(field_path="clean"),
            )
        )
    )
    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.admitted is not None
    assert [f.field_path for f in decision.admitted.findings] == ["person.email", "clean"]
    assert decision.admitted.findings[0].citations[0].title == "Call [contact detail removed]"
    assert [row.location for row in decision.redactions] == ["findings[0].citations[0].title"]


def test_result_of_only_prohibited_material_is_rejected() -> None:
    decision = _filter().admit(
        _result(
            sources=(_source(title=f"email {_EMAIL}", excerpts=()),),
            findings=(_finding(reasoning=f"call {_PHONE}"),),
        )
    )
    assert decision.outcome is AdmissionOutcome.rejected
    assert decision.admitted is None
    assert {q.rule for q in decision.quarantines} == {
        QuarantineRule.email,
        QuarantineRule.phone,
    }


def test_mixed_clean_and_contaminated_result_is_quarantined_with_clean_preserved() -> None:
    decision = _filter().admit(
        _result(
            sources=(
                _source(url="https://clean.example.com/1"),
                _source(url="https://dirty.example.com/2", title=f"Call {_PHONE}"),
            ),
            findings=(_finding(field_path="clean"),),
            structured_output={"safe": "value"},
            warnings=("a clean warning",),
        )
    )
    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.admitted is not None
    assert [s.url for s in decision.admitted.sources] == [
        "https://clean.example.com/1",
        "https://dirty.example.com/2",
    ]
    assert _PHONE not in decision.admitted.model_dump_json()
    assert [f.field_path for f in decision.admitted.findings] == ["clean"]
    assert decision.admitted.structured_output == {"safe": "value"}
    assert decision.admitted.warnings == ("a clean warning",)


# ---------------------------------------------------------------------------
# Structured output: section drops and contaminated keys
# ---------------------------------------------------------------------------


def test_nested_structured_contamination_drops_the_complete_section() -> None:
    decision = _filter().admit(
        _result(
            structured_output={
                "person": {"name": "Jane", "employer": "Acme"},
                "contact": {"phone": _PHONE, "city": "Springfield"},
                "note": "fine",
            }
        )
    )
    assert decision.outcome is AdmissionOutcome.quarantined
    assert decision.admitted is not None
    assert decision.admitted.structured_output == {
        "person": {"name": "Jane", "employer": "Acme"},
        "note": "fine",
    }
    assert [q.location for q in decision.quarantines] == ["structured_output.contact.phone"]
    assert decision.quarantines[0].rule is QuarantineRule.phone


def test_structured_list_section_contamination_drops_the_section() -> None:
    decision = _filter().admit(
        _result(
            structured_output={
                "memberships": ["club a", "club b"],
                "contacts": [{"kind": "home", "phone": _PHONE}],
            }
        )
    )
    assert decision.admitted is not None
    assert decision.admitted.structured_output == {"memberships": ["club a", "club b"]}
    assert [q.location for q in decision.quarantines] == ["structured_output.contacts[0].phone"]


def test_structured_key_holding_prohibited_content_drops_its_section() -> None:
    decision = _filter().admit(_result(structured_output={_PHONE: "primary", "safe_key": "fine"}))
    assert decision.outcome is AdmissionOutcome.quarantined
    assert decision.admitted is not None
    assert decision.admitted.structured_output == {"safe_key": "fine"}
    # The key text itself is prohibited plaintext and must not appear in evidence.
    assert len(decision.quarantines) == 1
    quarantine = decision.quarantines[0]
    assert quarantine.rule is QuarantineRule.phone
    assert quarantine.location.startswith("structured_output.key[sha256:")
    assert quarantine.location.endswith("]")
    assert _PHONE not in quarantine.location


def test_structured_key_contamination_alone_rejects_the_structured_output() -> None:
    decision = _filter().admit(_result(structured_output={_EMAIL: True}))
    assert decision.outcome is AdmissionOutcome.rejected
    assert decision.admitted is None
    assert [q.rule for q in decision.quarantines] == [QuarantineRule.email]


def test_structured_output_survives_only_when_a_safe_section_remains() -> None:
    contaminated_only = _filter().admit(_result(structured_output={"contact": {"phone": _PHONE}}))
    assert contaminated_only.outcome is AdmissionOutcome.rejected
    assert contaminated_only.admitted is None

    with_clean_section = _filter().admit(
        _result(structured_output={"contact": {"phone": _PHONE}, "note": "fine"})
    )
    assert with_clean_section.outcome is AdmissionOutcome.quarantined
    assert with_clean_section.admitted is not None
    assert with_clean_section.admitted.structured_output == {"note": "fine"}


# ---------------------------------------------------------------------------
# Warnings
# ---------------------------------------------------------------------------


def test_contaminated_warning_dropped_and_clean_warning_preserved() -> None:
    decision = _filter().admit(
        _result(warnings=(f"reached {_EMAIL} directly", "provider near rate limit"))
    )
    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.admitted is not None
    assert decision.admitted.warnings == (
        "reached [contact detail removed] directly",
        "provider near rate limit",
    )
    assert [row.location for row in decision.redactions] == ["warnings[0]"]


# ---------------------------------------------------------------------------
# Street addresses are content, not contact details (ADR-0029, issue #589)
# ---------------------------------------------------------------------------


def test_a_street_address_is_admitted_intact() -> None:
    """A source whose excerpt carries a street address is admitted with no quarantine, and
    so is the same address in a finding, a structured section and a warning."""
    source = _source(
        url="https://listing.example.com/property",
        title="Charming home",
        excerpts=(f"Home at {_STREET}, Springfield.",),
    )
    finding = _finding(field_path="property.situs", reasoning=f"The deed lists {_STREET}.")
    decision = _filter().admit(
        _result(
            sources=(source,),
            findings=(finding,),
            structured_output={"addresses": [{"kind": "home", "line": _STREET}]},
            warnings=(f"provider echoed {_STREET}",),
        )
    )

    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.quarantines == ()
    assert decision.admitted is not None
    assert decision.admitted.sources == (source,)
    assert decision.admitted.findings == (finding,)
    assert decision.admitted.structured_output == {"addresses": [{"kind": "home", "line": _STREET}]}
    assert decision.admitted.warnings == (f"provider echoed {_STREET}",)


def test_a_street_address_inside_a_url_never_quarantines() -> None:
    """The URL-decoding scan looks for phone and email only; a map query is a safe URL."""
    url = "https://maps.example.com/?q=742+Evergreen+Terrace"
    decision = _filter().admit(_result(sources=(_source(url=url),)))

    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.quarantines == ()
    assert _safe_quarantine_url("https://maps.example.com/?q=742%20Evergreen%20Terrace") is not None


# ---------------------------------------------------------------------------
# Domain independence and URL handling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        ("https://example.com Call 202-555-0100", QuarantineRule.phone),
        ("https://example.com person@example.com", QuarantineRule.email),
        ("http://example.com Reach person@example.com", QuarantineRule.email),
        ("www.example.com Call 202-555-0100", QuarantineRule.phone),
        ("HtTpS://example.com person@example.com", QuarantineRule.email),
    ],
    ids=["review-phone", "review-email", "http-email", "www-phone", "mixed-case-email"],
)
@pytest.mark.parametrize(
    "location",
    [
        "source.title",
        "source.excerpt",
        "finding.field_path",
        "finding.reasoning",
        "structured.key",
        "structured.value",
        "warning",
    ],
)
def test_url_prefixed_arbitrary_strings_are_fully_scanned(
    location: str, text: str, rule: QuarantineRule
) -> None:
    decision = _filter().admit(_result_with_text_at(location, text))

    records = decision.quarantines if location == "structured.key" else decision.redactions
    if location == "structured.key":
        assert decision.outcome in (AdmissionOutcome.quarantined, AdmissionOutcome.rejected)
    else:
        assert decision.outcome is AdmissionOutcome.admitted
    assert {record.rule for record in records} == {rule}
    assert text not in decision.model_dump_json()


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        (
            "https://example.test/search?q=%28202%29+555-0100",
            QuarantineRule.phone,
        ),
        ("https://example.test/search?contact=person%40example.com", QuarantineRule.email),
        ("https://example.test/search?phone=202-555-0100", QuarantineRule.phone),
        ("HtTpS://example.test/search?contact=person%2540example.com", QuarantineRule.email),
    ],
    ids=["review-phone-query", "encoded-email", "phone", "mixed-double-encoded-email"],
)
@pytest.mark.parametrize(
    "location",
    [
        "source.title",
        "source.excerpt",
        "finding.field_path",
        "finding.reasoning",
        "structured.key",
        "structured.value",
        "warning",
    ],
)
def test_whole_url_values_are_scanned_at_every_non_url_location(
    location: str, text: str, rule: QuarantineRule
) -> None:
    first = _filter().admit(_result_with_text_at(location, text))
    second = _filter().admit(_result_with_text_at(location, text))

    assert first.outcome in (AdmissionOutcome.quarantined, AdmissionOutcome.rejected)
    assert {record.rule for record in first.quarantines} == {rule}
    assert first.model_dump_json() == second.model_dump_json()
    serialized = first.model_dump_json()
    for prohibited in (text, "(202) 555-0100", "person@example.com", "202-555-0100"):
        assert prohibited not in serialized


def test_whole_url_value_drops_its_complete_nested_structured_section() -> None:
    contaminated = "https://example.test/search?contact=person%40example.com"
    decision = _filter().admit(
        _result(
            structured_output={
                "safe": {"status": "clean"},
                "identity": {"nested": {"provider_url": contaminated, "status": "dirty"}},
            }
        )
    )

    assert decision.outcome is AdmissionOutcome.quarantined
    assert decision.admitted is not None
    assert decision.admitted.structured_output == {"safe": {"status": "clean"}}
    assert [(record.location, record.rule) for record in decision.quarantines] == [
        ("structured_output.identity.nested.provider_url", QuarantineRule.email)
    ]
    assert contaminated not in decision.model_dump_json()


@pytest.mark.parametrize(
    ("url", "rule"),
    [
        ("https://example.com/?q=%28202%29+555-0100", QuarantineRule.phone),
        ("https://example.com/?contact=person%40example.com", QuarantineRule.email),
        ("https://example.com/reach/person%40example.com", QuarantineRule.email),
        ("https://example.com/call/%28202%29%20555-0100", QuarantineRule.phone),
        ("https://example.com/#call%20202-555-0100", QuarantineRule.phone),
        ("HTTPS://Example.COM/?CONTACT=person%40example.com", QuarantineRule.email),
        ("https://example.com/?contact=person%2ealias%40example.com", QuarantineRule.email),
        ("https://example.com/?contact=person%2540example.com", QuarantineRule.email),
        ("https://example.com/?q=202%252D555%252D0100", QuarantineRule.phone),
        ("https://example.com/call/202%252D555%252D0100", QuarantineRule.phone),
        ("https://example.com/#person%2540example.com", QuarantineRule.email),
    ],
    ids=[
        "review-phone-query",
        "review-email-query",
        "encoded-email-path",
        "encoded-phone-path",
        "encoded-phone-fragment",
        "mixed-case-url",
        "lowercase-percent-hex",
        "double-encoded-email-query",
        "double-encoded-phone-query",
        "double-encoded-phone-path",
        "double-encoded-email-fragment",
    ],
)
def test_encoded_contact_material_in_source_url_drops_source(
    url: str, rule: QuarantineRule
) -> None:
    clean = _source(url="https://clean-control.example.net/profile")
    decision = _filter().admit(_result(sources=(_source(url=url), clean)))

    assert decision.outcome is AdmissionOutcome.quarantined
    assert decision.admitted is not None
    assert decision.admitted.sources == (clean,)
    assert [
        (record.location, record.rule, record.source_url) for record in decision.quarantines
    ] == [("sources[0].url", rule, None)]
    serialized = decision.model_dump_json()
    assert url not in serialized
    for prohibited in ("person@example.com", "(202) 555-0100", "202-555-0100"):
        assert prohibited not in serialized


@pytest.mark.parametrize(
    ("url", "rule"),
    [
        ("https://citation.example.org/?contact=person%40example.com", QuarantineRule.email),
        ("https://citation.example.org/#call%20202-555-0100", QuarantineRule.phone),
    ],
)
def test_encoded_contact_material_in_citation_url_drops_only_citation(
    url: str, rule: QuarantineRule
) -> None:
    clean = _finding(field_path="clean")
    contaminated = _finding(field_path="dirty", citations=(_source(url=url),))
    decision = _filter().admit(_result(findings=(contaminated, clean)))

    assert decision.outcome is AdmissionOutcome.quarantined
    assert decision.admitted is not None
    assert [finding.field_path for finding in decision.admitted.findings] == ["dirty", "clean"]
    assert decision.admitted.findings[0].citations == ()
    assert [
        (record.location, record.rule, record.source_url) for record in decision.quarantines
    ] == [("findings[0].citations[0].url", rule, None)]


@pytest.mark.parametrize(
    "url",
    [
        (
            "https://outer.example.test/?next="
            "https%3A%2F%2Fnested.example.test%2Fsearch%3Fcontact%3Dperson%2540example.com"
        ),
        (
            "https://outer.example.test/?next="
            "https%253A%252F%252Fnested.example.test%252Fsearch%253F"
            "phone%253D202%252D555%252D0100"
        ),
    ],
    ids=["nested-email", "double-encoded-nested-phone"],
)
@pytest.mark.parametrize("placement", ["source", "citation"])
def test_encoded_nested_url_query_values_are_scanned(url: str, placement: str) -> None:
    clean_source = _source(url="https://clean.example.net/profile")
    result = (
        _result(sources=(_source(url=url), clean_source))
        if placement == "source"
        else _result(
            findings=(
                _finding(field_path="dirty", citations=(_source(url=url),)),
                _finding(field_path="clean"),
            )
        )
    )
    decision = _filter().admit(result)

    assert decision.outcome is AdmissionOutcome.quarantined
    assert decision.admitted is not None
    assert all(record.source_url is None for record in decision.quarantines)
    assert url not in decision.model_dump_json()
    assert {record.rule for record in decision.quarantines} in (
        {QuarantineRule.email},
        {QuarantineRule.phone},
    )


@pytest.mark.parametrize("passes", [4, 5, 8, 16])
@pytest.mark.parametrize("placement", ["source", "embedded_warning"])
def test_percent_decoding_beyond_budget_fails_closed(passes: int, placement: str) -> None:
    url = f"https://arbitrary.example.test/search?contact={_encode('person@example.com', passes)}"
    result = (
        _result(sources=(_source(url=url),))
        if placement == "source"
        else _result(warnings=(f"provider returned {url} for review",))
    )
    decision = _filter().admit(result)

    assert (
        decision.outcome is AdmissionOutcome.rejected
        if placement == "source"
        else AdmissionOutcome.quarantined
    )
    assert {record.rule for record in decision.quarantines} == {
        QuarantineRule.email,
        QuarantineRule.phone,
    }
    assert all("content scan budget exhausted" in record.detail for record in decision.quarantines)
    serialized = decision.model_dump_json()
    assert url not in serialized
    assert "person@example.com" not in serialized


def test_percent_decoder_uses_one_fixed_point_probe_beyond_its_pass_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    original = admission_module.unquote_plus

    def counted(value: str) -> str:
        nonlocal calls
        calls += 1
        return original(value)

    monkeypatch.setattr(admission_module, "unquote_plus", counted)
    layers, exhausted = admission_module._decoded_layers(
        _encode("person@example.com", 20), query_component=True
    )

    assert exhausted is True
    assert len(layers) == admission_module._MAX_PERCENT_DECODE_PASSES + 1
    assert calls == admission_module._MAX_PERCENT_DECODE_PASSES + 1


@pytest.mark.parametrize("depth", [4, 5, 8, 12])
@pytest.mark.parametrize("placement", ["citation", "embedded_reasoning"])
def test_nested_urls_beyond_budget_fail_closed(depth: int, placement: str) -> None:
    url = _nested_url(depth, "contact=person%40example.com")
    result = (
        _result(findings=(_finding(citations=(_source(url=url),)),))
        if placement == "citation"
        else _result(findings=(_finding(reasoning=f"Provider trail: {url} end"),))
    )
    decision = _filter().admit(result)

    assert decision.outcome is (
        AdmissionOutcome.quarantined if placement == "citation" else AdmissionOutcome.rejected
    )
    assert {record.rule for record in decision.quarantines} == {
        QuarantineRule.email,
        QuarantineRule.phone,
    }
    assert all("content scan budget exhausted" in record.detail for record in decision.quarantines)
    assert url not in decision.model_dump_json()


@pytest.mark.parametrize(
    ("location", "text", "rule"),
    [
        (
            "source.title",
            "Profile via https://example.test/search?contact=person%40example.com remains public",
            QuarantineRule.email,
        ),
        (
            "source.excerpt",
            "Map https://example.test/search?q=%28202%29+555-0100 was returned",
            QuarantineRule.phone,
        ),
        (
            "finding.reasoning",
            "Trace https://example.test/call/202%2D555%2D0100 before confirmation",
            QuarantineRule.phone,
        ),
        (
            "structured.value",
            "Provider URL https://example.test/?contact=person%2540example.com is nested",
            QuarantineRule.email,
        ),
        (
            "warning",
            "Unsafe URL https://example.test/#person%40example.com was omitted",
            QuarantineRule.email,
        ),
    ],
)
def test_embedded_contaminated_urls_are_scanned_with_surrounding_prose(
    location: str, text: str, rule: QuarantineRule
) -> None:
    decision = _filter().admit(_result_with_text_at(location, text))

    assert decision.outcome in (AdmissionOutcome.quarantined, AdmissionOutcome.rejected)
    assert {record.rule for record in decision.quarantines} == {rule}
    assert text not in decision.model_dump_json()


def test_nested_url_embedded_inside_decoded_query_prose_is_scanned() -> None:
    nested = "context https://nested.example.test/search?contact=person%40example.com end"
    url = f"https://outer.example.test/search?trace={quote(nested, safe='')}"
    decision = _filter().admit(_result(sources=(_source(url=url),)))

    assert decision.outcome is AdmissionOutcome.rejected
    assert {record.rule for record in decision.quarantines} == {QuarantineRule.email}
    assert url not in decision.model_dump_json()


def test_arbitrary_hostname_content_is_never_classified_in_urls_or_prose() -> None:
    url = "https://202-555-0100.deep.sub.arbitrary.example.test/public/profile"
    decision = _filter().admit(
        _result(
            sources=(_source(url=url),),
            warnings=(f"Provider used {url} without other content",),
        )
    )

    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.quarantines == ()


@pytest.mark.parametrize(
    ("location", "text"),
    [
        (
            "source.title",
            "Profile from https://social.example.org/@janedoe remains public",
        ),
        (
            "finding.reasoning",
            "Reviewed https://login-walled.example.com/paywall/article for context",
        ),
        (
            "structured.value",
            "Broker source https://deep.sub.broker.example.test/property/12345 is clean",
        ),
        (
            "warning",
            "Provider cited www.people-search.example.net/name/jane-doe without detail",
        ),
    ],
)
def test_clean_embedded_arbitrary_domains_flow(location: str, text: str) -> None:
    decision = _filter().admit(_result_with_text_at(location, text))

    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.quarantines == ()


def test_over_cap_url_and_prose_fail_closed_before_shared_scanning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suffix = "&contact=person%40example.com"
    prefix = "https://oversize.example.test/search?padding="
    padding = "x" * (_MAX_SCAN_CHARS + 1 - len(prefix) - len(suffix))
    url = prefix + padding + suffix
    assert len(url) == _MAX_SCAN_CHARS + 1

    calls = 0
    original = admission_module.find_contact_details

    def counted(text: str):
        nonlocal calls
        calls += 1
        return original(text)

    monkeypatch.setattr(admission_module, "find_contact_details", counted)
    started = perf_counter()
    source_decision = _filter().admit(_result(sources=(_source(url=url),)))
    warning_decision = _filter().admit(_result(warnings=(url,)))
    elapsed = perf_counter() - started

    assert calls == 0
    assert elapsed < 0.5
    for decision in (source_decision, warning_decision):
        assert {record.rule for record in decision.quarantines} == {
            QuarantineRule.email,
            QuarantineRule.phone,
        }
        assert all(
            "content scan budget exhausted" in record.detail for record in decision.quarantines
        )
        serialized = decision.model_dump_json()
        assert url not in serialized
        assert "person@example.com" not in serialized


def test_over_cap_component_fails_closed_without_shared_scanning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def counted(_text: str):
        nonlocal calls
        calls += 1
        return []

    monkeypatch.setattr(admission_module, "find_contact_details", counted)
    result = admission_module._component_scan(
        "x" * (_MAX_SCAN_CHARS + 1), query_component=True, nesting=0
    )

    assert result.budget_exhausted is True
    assert result.details == ()
    assert calls == 0


def test_near_cap_url_has_bounded_runtime_and_detects_content() -> None:
    suffix = "&contact=person%40example.com"
    prefix = "https://near-cap.example.test/search?padding="
    padding = "x" * (_MAX_SCAN_CHARS - len(prefix) - len(suffix))
    url = prefix + padding + suffix
    assert len(url) == _MAX_SCAN_CHARS

    started = perf_counter()
    decision = _filter().admit(_result(sources=(_source(url=url),)))
    elapsed = perf_counter() - started

    assert elapsed < 1.0
    assert decision.outcome is AdmissionOutcome.rejected
    assert {record.rule for record in decision.quarantines} == {QuarantineRule.email}
    assert url not in decision.model_dump_json()


@pytest.mark.parametrize(
    "url",
    [
        "https://person%40example.com@arbitrary.example.net/profile",
        "https://person%2540example.com@arbitrary.example.net/profile",
    ],
    ids=["single-encoded", "double-encoded"],
)
def test_percent_encoded_userinfo_is_scanned_defensively(url: str) -> None:
    # RetrievedSource validation normally refuses all userinfo. model_construct
    # proves admission still fails closed if an upstream caller bypasses it.
    contaminated = RetrievedSource.model_construct(
        url=url,
        title="clean",
        excerpts=(),
        published_at=None,
        date_basis=DateBasis.undated,
    )
    decision = _filter().admit(_result(sources=(contaminated,)))

    assert decision.outcome is AdmissionOutcome.rejected
    assert decision.admitted is None
    assert [
        (record.location, record.rule, record.source_url) for record in decision.quarantines
    ] == [("sources[0].url", QuarantineRule.email, None)]


@pytest.mark.parametrize(
    ("location", "text"),
    [
        ("source.title", "https://www.linkedin.com/in/someone/"),
        ("source.excerpt", "https://broker.example-listings.com/property/12345"),
        ("finding.field_path", "www.people-search.example.net/name/jane-doe"),
        ("finding.reasoning", "HtTpS://social.example.org/@janedoe"),
        ("structured.key", "https://login-walled.example.com/paywall/article"),
        ("structured.value", "https://deep.sub.domain.example.io/path/42-Oak-St"),
        ("warning", "www.whitepages.com/name/Doe-Jane/Springfield-IL"),
    ],
)
def test_clean_arbitrary_url_strings_flow_at_every_non_url_location(
    location: str, text: str
) -> None:
    decision = _filter().admit(_result_with_text_at(location, text))

    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.quarantines == ()


@pytest.mark.parametrize(
    "url",
    [
        "https://arbitrary.example.com/path/profile",
        "https://deep.sub.domain.example.io/path/42-Oak-St?view=public#history",
        "https://login-walled.example.com/paywall/article?next=overview",
        "https://social.example.org/@janedoe",
        "https://broker.example-listings.com/property/12345",
        (
            "https://arbitrary.example.com/?next="
            "https%3A%2F%2Fdeep.sub.domain.example.io%2Fpublic%2Fprofile%3Fview%3Dsummary"
        ),
    ],
)
@pytest.mark.parametrize("placement", ["source", "citation"])
def test_clean_arbitrary_urls_flow_at_every_schema_url_location(placement: str, url: str) -> None:
    result = (
        _result(sources=(_source(url=url),))
        if placement == "source"
        else _result(findings=(_finding(citations=(_source(url=url),)),))
    )
    decision = _filter().admit(result)

    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.quarantines == ()


def test_bounded_normalizer_property_controls_are_domain_neutral_and_deterministic() -> None:
    for index in range(150):
        domain = f"node-{index}.deep.sub.arbitrary-{index % 11}.example.test"
        clean_url = (
            f"https://{domain}/public/profile/{index}?next="
            f"https%3A%2F%2Flogin-walled-{index % 7}.example.test%2Fsummary%2F{index}"
        )
        clean = _filter().admit(
            _result(
                sources=(_source(url=clean_url),),
                structured_output={"provider_url": clean_url},
            )
        )
        assert clean.outcome is AdmissionOutcome.admitted
        assert clean.quarantines == ()

        dirty_url = (
            f"https://{domain}/search?next="
            "https%253A%252F%252Fnested.example.test%252Fsearch%253F"
            "contact%253Dperson%252540example.com"
        )
        result = _result(
            structured_output={
                "safe": {"index": index},
                "unsafe": {"provider_url": dirty_url},
            }
        )
        first = _filter().admit(result)
        second = _filter().admit(result)
        assert first.model_dump_json() == second.model_dump_json()
        assert first.outcome is AdmissionOutcome.quarantined
        assert first.admitted is not None
        assert first.admitted.structured_output == {"safe": {"index": index}}
        serialized = first.model_dump_json()
        assert dirty_url not in serialized
        assert "person@example.com" not in serialized


@pytest.mark.parametrize(
    "url",
    [
        "https://www.linkedin.com/in/someone/",
        "https://www.zillow.com/homedetails/42-Oak-St-Springfield-IL/",
        "https://broker.example-listings.com/property/12345",
        "https://people-search.example.net/name/jane-doe",
        "https://social.example.org/@janedoe",
        "https://login-walled.example.com/paywall/article",
        "https://deep.sub.domain.example.io/path/42-Oak-St",
        "https://www.whitepages.com/name/Doe-Jane/Springfield-IL",
    ],
)
def test_every_arbitrary_domain_passes_when_content_is_clean(url: str) -> None:
    decision = _filter().admit(_result(sources=(_source(url=url),)))
    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.admitted is not None
    assert [s.url for s in decision.admitted.sources] == [url]


def test_url_digits_are_not_mistaken_for_a_phone_number() -> None:
    url = "https://directory.example.com/listings/5551234567"
    decision = _filter().admit(
        _result(sources=(_source(url=url, title=f"Listing 5551234567 at {url}", excerpts=()),))
    )
    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.admitted is not None
    assert decision.admitted.sources[0].url == url


def test_url_embedded_in_prose_does_not_shield_surrounding_prose() -> None:
    decision = _filter().admit(
        _result(
            sources=(
                _source(url="https://other.example.com/2"),
                _source(
                    url="https://clean.example.com/1",
                    title=f"See https://clean.example.com/x or call {_PHONE}",
                    excerpts=(),
                ),
            )
        )
    )
    assert decision.outcome is AdmissionOutcome.admitted
    assert [row.rule for row in decision.redactions] == [QuarantineRule.phone]


def test_safe_source_is_retained_with_structural_redaction_evidence() -> None:
    decision = _filter().admit(_result(sources=(_source(title=f"Call {_PHONE}"),)))
    assert decision.admitted is not None
    assert decision.admitted.sources[0].url == "https://example.com/profile"
    assert decision.redactions[0].location == "sources[0].title"


def test_unsafe_url_is_omitted_from_quarantine_evidence() -> None:
    # The path/query itself carries contact-like material: storing the URL would
    # store prohibited plaintext.
    decision = _filter().admit(
        _result(
            sources=(
                _source(url="https://other.example.com/2"),
                _source(
                    url="https://directory.example.com/?contact=person%40example.com",
                    title=f"Call {_PHONE}",
                    excerpts=(),
                ),
            )
        )
    )
    assert decision.outcome is AdmissionOutcome.quarantined
    assert decision.quarantines[0].source_url is None


def test_percent_encoded_phone_query_is_detected_as_unsafe() -> None:
    assert _safe_quarantine_url("https://directory.example.com/?q=%28202%29%20555-0100") is None


def test_user_info_and_non_http_urls_are_never_safe_evidence() -> None:
    assert _safe_quarantine_url("https://user:pass@example.com/x") is None
    assert _safe_quarantine_url("ftp://example.com/x") is None
    assert _safe_quarantine_url("example.com/path") is None


def test_hostname_is_never_prohibited_content() -> None:
    decision = _filter().admit(
        _result(
            sources=(
                _source(
                    url="https://phone-numbers.example.com/",
                    title="Directory of public records",
                    excerpts=(),
                ),
            )
        )
    )
    assert decision.outcome is AdmissionOutcome.admitted


# ---------------------------------------------------------------------------
# Multiple locations, determinism, and evidence quality
# ---------------------------------------------------------------------------


def test_contamination_in_multiple_locations_is_all_recorded() -> None:
    decision = _filter().admit(
        _result(
            sources=(_source(title=f"Call {_PHONE}"),),
            findings=(
                _finding(
                    field_path="a",
                    citations=(_source(title=f"email {_EMAIL}", excerpts=()),),
                    reasoning="clean",
                ),
            ),
            structured_output={"contact": {"line": _PHONE}},
            warnings=(f"see {_EMAIL}",),
            usage=RetrievalUsage(requests=4),
            duration_ms=99,
        )
    )
    assert decision.outcome is AdmissionOutcome.quarantined
    quarantine_locations = {q.location for q in decision.quarantines}
    assert quarantine_locations == {
        "findings[0].citations[0].title",
        "structured_output.contact.line",
    }
    redaction_locations = {row.location for row in decision.redactions}
    assert redaction_locations == {"sources[0].title", "warnings[0]"}
    rules = {q.rule for q in decision.quarantines + decision.redactions}
    assert rules == {QuarantineRule.phone, QuarantineRule.email}


def test_redaction_record_shape() -> None:
    decision = _filter().admit(_result(sources=(_source(title=f"Call {_PHONE}"),)))
    record = decision.redactions[0]
    assert record.rule is QuarantineRule.phone
    assert record.location == "sources[0].title"
    assert record.count == 1
    assert len(record.digest) == 16
    assert record.retained is True
    assert _PHONE not in repr(record)


def test_digest_identifies_repeated_material_without_storing_it() -> None:
    first = _filter().admit(_result(sources=(_source(title=f"Call {_PHONE}"),)))
    second = _filter().admit(_result(sources=(_source(title=f"Call {_PHONE}"),)))
    third = _filter().admit(_result(sources=(_source(title=f"email {_EMAIL}"),)))
    assert first.redactions[0].digest == second.redactions[0].digest
    assert first.redactions[0].digest != third.redactions[0].digest


def test_duplicate_identical_hits_dedupe_deterministically() -> None:
    # The same contamination twice in one run (two identical sources): the
    # evidence is identical per location, and across locations records stay
    # distinct — both are stable under repetition.
    decision_one = _filter().admit(
        _result(
            sources=(
                _source(url="https://a.example.com/1", title=f"Call {_PHONE}"),
                _source(url="https://a.example.com/1", title=f"Call {_PHONE}"),
            )
        )
    )
    decision_two = _filter().admit(
        _result(
            sources=(
                _source(url="https://a.example.com/1", title=f"Call {_PHONE}"),
                _source(url="https://a.example.com/1", title=f"Call {_PHONE}"),
            )
        )
    )
    assert [row.location for row in decision_one.redactions] == [
        "sources[0].title",
        "sources[1].title",
    ]
    assert json.dumps(decision_one.model_dump(mode="json")) == json.dumps(
        decision_two.model_dump(mode="json")
    )


def test_identical_hits_within_one_value_aggregate_to_one_record() -> None:
    # The same phone number twice inside one title: one record, hit count 2,
    # one digest.
    decision = _filter().admit(_result(sources=(_source(title=f"Call {_PHONE} or {_PHONE}"),)))
    assert len(decision.redactions) == 1
    assert decision.redactions[0].count == 2


def test_quarantines_are_sorted_by_structural_location() -> None:
    decision = _filter().admit(
        _result(
            warnings=(f"call {_PHONE}",),
            sources=(_source(title=f"call {_PHONE}"),),
        )
    )
    assert [row.location for row in decision.redactions] == ["sources[0].title"]
    assert [row.location for row in decision.quarantines] == ["warnings[0]"]


def test_detected_at_is_the_injected_timezone_aware_timestamp() -> None:
    later = datetime(2026, 8, 30, 18, 30, 0, tzinfo=UTC)
    decision = ContentAdmissionFilter(now=later).admit(
        _result(sources=(_source(title=f"Call {_PHONE}"),))
    )
    decision = ContentAdmissionFilter(now=later).admit(_result(warnings=(_PHONE,)))
    assert all(q.detected_at == later for q in decision.quarantines)
    assert all(q.detected_at.tzinfo is UTC for q in decision.quarantines)


def test_naive_detection_timestamp_is_refused() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        ContentAdmissionFilter(now=datetime(2026, 8, 30, 12, 0, 0))  # noqa: DTZ001 - naive, on purpose


# ---------------------------------------------------------------------------
# No-leak guarantees
# ---------------------------------------------------------------------------


def test_prohibited_plaintext_never_appears_in_decisions_or_repr() -> None:
    decision = _filter().admit(
        _result(
            sources=(_source(title=f"email {_EMAIL}", excerpts=(f"call {_PHONE}",)),),
            findings=(_finding(reasoning=f"call {_PHONE}"),),
            structured_output={_PHONE: "primary", "note": "fine"},
            warnings=(f"reach {_EMAIL}",),
        )
    )
    blob = "\n".join(
        [
            decision.model_dump_json(),
            json.dumps(decision.model_dump(mode="json")),
            repr(decision),
            repr(decision.quarantines),
            repr(decision.redactions),
            repr(decision.admitted),
            "\n".join(repr(q) for q in decision.quarantines),
            str(decision),
        ]
    )
    for needle in (_PHONE, _EMAIL, "555-123-4567", "jane.doe"):
        assert needle not in blob, f"leaked {needle!r} in serialized decision or repr"


def test_structured_key_plaintext_never_appears_in_evidence_paths() -> None:
    decision = _filter().admit(_result(structured_output={_PHONE: "primary", "ok": "v"}))
    location = decision.quarantines[0].location
    assert location.startswith("structured_output.key[sha256:")
    assert location.endswith("]")
    assert _PHONE not in location


def test_filter_repr_and_errors_carry_no_content() -> None:
    admission_filter = _filter()
    assert _PHONE not in repr(admission_filter)
    with pytest.raises(ValueError) as excinfo:
        ContentAdmissionFilter(now=datetime(2026, 8, 30, 12, 0, 0))  # noqa: DTZ001 - naive, on purpose
    assert _PHONE not in str(excinfo.value)


# ---------------------------------------------------------------------------
# Protocol, ordering, and I/O boundaries
# ---------------------------------------------------------------------------


def test_satisfies_the_final_content_admission_protocol() -> None:
    assert isinstance(_filter(), ContentAdmission)
    decision = _filter().admit(_result())
    assert isinstance(decision, AdmissionDecision)


def test_order_is_stable_across_sources_and_findings() -> None:
    urls = [f"https://clean-{i}.example.com/x" for i in range(5)]
    sources = tuple(_source(url=u) for u in urls)
    sources = (*sources[:2], _source(url="https://dirty.example.com/x", title=_PHONE), *sources[2:])
    findings = tuple(_finding(field_path=f"p{i}") for i in range(4))
    findings = (*findings[:1], _finding(field_path="dirty", reasoning=_PHONE), *findings[1:])

    decision = _filter().admit(_result(sources=sources, findings=findings))

    assert decision.admitted is not None
    assert [s.url for s in decision.admitted.sources] == [
        urls[0],
        urls[1],
        "https://dirty.example.com/x",
        *urls[2:],
    ]
    assert [f.field_path for f in decision.admitted.findings] == [
        "p0",
        "p1",
        "p2",
        "p3",
    ]


def test_admission_module_performs_no_io() -> None:
    # The module must not import anything capable of persistence or network
    # access: no sockets, requests, http clients, file writes, or subprocesses.
    tree = ast.parse((_SRC / "admission.py").read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imported.add(node.module.split(".")[0])
    assert imported <= {
        "__future__",
        "collections",
        "dataclasses",
        "datetime",
        "hashlib",
        "typing",
        "urllib",
        "mip_contracts",
    }
    forbidden_call_names = {"open", "socket", "getenv", "environ"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in forbidden_call_names, node.func.id


@pytest.mark.parametrize(
    "phone_action", [AdmissionDisposition.redact_token, AdmissionDisposition.drop_container]
)
def test_retained_email_url_does_not_bypass_other_rule_policy(phone_action) -> None:
    text = "See https://example.test/?email=a%40example.test and call 212-555-0199 about the fund."
    result = ContentAdmissionFilter(
        now=NOW, policy=AdmissionPolicy(email=AdmissionDisposition.retain, phone=phone_action)
    ).admit(_result(sources=(_source(excerpts=(text,)),)))
    assert result.admitted is not None
    assert "212-555-0199" not in repr(result)
    if phone_action is AdmissionDisposition.redact_token:
        assert result.admitted.sources[0].excerpts == (
            text.replace("212-555-0199", "[contact detail removed]"),
        )
        assert {(r.rule, r.disposition) for r in result.redactions} == {
            (QuarantineRule.email, AdmissionDisposition.retain),
            (QuarantineRule.phone, AdmissionDisposition.redact_token),
        }
    else:
        assert not result.admitted.sources[0].excerpts
        assert any(r.rule is QuarantineRule.phone for r in result.quarantines)
