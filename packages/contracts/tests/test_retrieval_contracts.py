"""Unit and adversarial tests for core retrieval contract models (Issue #465, Slice C1)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from mip_contracts.ids import Money
from mip_contracts.retrieval import (
    AdmissionDecision,
    AdmissionDisposition,
    AdmissionPolicy,
    AdmittedRetrievalResult,
    DateBasis,
    ProviderRetrievalResult,
    RetrievalAdmissionAudit,
    RetrievalConfidence,
    RetrievalFinding,
    RetrievalMode,
    RetrievalQuarantineRecord,
    RetrievalRedactionRecord,
    RetrievalRequest,
    RetrievalTier,
    RetrievalUsage,
    RetrievedSource,
    SourcePolicy,
    canonical_schema_checksum,
    canonical_schema_json,
    effective_deadline,
    normalize_http_url,
)

# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


def test_retrieval_enums_values() -> None:
    assert RetrievalMode.search == "search"
    assert RetrievalMode.research == "research"
    assert set(RetrievalMode) == {RetrievalMode.search, RetrievalMode.research}

    assert RetrievalTier.cheap == "cheap"
    assert RetrievalTier.standard == "standard"
    assert RetrievalTier.deep == "deep"
    assert set(RetrievalTier) == {RetrievalTier.cheap, RetrievalTier.standard, RetrievalTier.deep}

    assert DateBasis.stated == "stated"
    assert DateBasis.undated == "undated"
    assert set(DateBasis) == {DateBasis.stated, DateBasis.undated}

    assert RetrievalConfidence.high == "high"
    assert RetrievalConfidence.medium == "medium"
    assert RetrievalConfidence.low == "low"
    assert RetrievalConfidence.unknown == "unknown"
    assert set(RetrievalConfidence) == {
        RetrievalConfidence.high,
        RetrievalConfidence.medium,
        RetrievalConfidence.low,
        RetrievalConfidence.unknown,
    }


def test_admission_policy_defaults_retain_contacts_and_legacy_wire_stays_readable() -> None:
    policy = AdmissionPolicy()
    assert policy.email is AdmissionDisposition.retain
    assert policy.phone is AdmissionDisposition.retain
    assert policy.scan_incomplete is AdmissionDisposition.drop_container
    with pytest.raises(ValidationError, match="scan_incomplete"):
        AdmissionPolicy(scan_incomplete=AdmissionDisposition.retain)

    legacy = AdmissionDecision.model_validate(
        {
            "outcome": "quarantined",
            "quarantines": [
                {
                    "rule": "phone",
                    "location": "sources[0].title",
                    "detail": "digest sha256:0123456789abcdef",
                    "detected_at": "2026-09-01T12:00:00Z",
                }
            ],
        }
    )
    assert legacy.redactions == ()
    assert legacy.quarantines[0].retained is False


def test_redaction_audit_distinguishes_retain_from_token_rewrite() -> None:
    retained = RetrievalRedactionRecord(
        rule="email",
        location="sources[0].url",
        count=1,
        digest="a" * 16,
        disposition="retain",
    )
    rewritten = RetrievalRedactionRecord(
        rule="phone",
        location="sources[0].title",
        count=1,
        digest="b" * 16,
    )
    assert retained.disposition is AdmissionDisposition.retain
    assert rewritten.disposition is AdmissionDisposition.redact_token
    with pytest.raises(ValidationError, match="dropped containers"):
        RetrievalRedactionRecord(
            rule="phone",
            location="warnings[0]",
            count=1,
            digest="c" * 16,
            disposition="drop_container",
        )

    quarantine = RetrievalQuarantineRecord(
        rule="phone",
        location="warnings[0]",
        retained=False,
        detected_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
    )
    assert quarantine.retained is False


def test_metadata_only_admitted_audit_requires_redactions_without_content_or_drops() -> None:
    record = RetrievalRedactionRecord(
        rule="email",
        location="sources[0].excerpts[0]",
        count=1,
        digest="a" * 16,
    )
    audit = RetrievalAdmissionAudit(outcome="admitted", redactions=(record,))
    assert audit.outcome == "admitted"
    assert not hasattr(audit, "admitted")

    with pytest.raises(ValidationError, match="requires redactions"):
        RetrievalAdmissionAudit(outcome="admitted")
    with pytest.raises(ValidationError, match="cannot claim quarantine drops"):
        RetrievalAdmissionAudit(
            outcome="admitted",
            redactions=(record,),
            quarantines=(
                RetrievalQuarantineRecord(
                    rule="phone",
                    location="sources[0]",
                    detected_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
                ),
            ),
        )


# ---------------------------------------------------------------------------
# URL normalization and validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("input_url", "expected"),
    [
        ("https://example.com", "https://example.com"),
        ("HTTPS://EXAMPLE.COM/path", "https://example.com/path"),
        ("http://example.com:80/foo", "http://example.com/foo"),
        ("https://example.com:443/bar", "https://example.com/bar"),
        ("https://example.com:8443/bar", "https://example.com:8443/bar"),
        ("http://example.com:8080/bar", "http://example.com:8080/bar"),
        ("https://Example.Com/foo?b=2&a=1#frag", "https://example.com/foo?b=2&a=1#frag"),
        ("http://[::1]:8080/test", "http://[::1]:8080/test"),
        ("https://[2001:db8::1]:443/foo", "https://[2001:db8::1]/foo"),
        ("  https://example.com/trimmed  ", "https://example.com/trimmed"),
    ],
)
def test_normalize_http_url_valid(input_url: str, expected: str) -> None:
    assert normalize_http_url(input_url) == expected


@pytest.mark.parametrize(
    "invalid_url",
    [
        "",
        "   ",
        "ftp://example.com/file",
        "file:///etc/passwd",
        "mailto:user@example.com",
        "javascript:alert(1)",
        "data:text/plain;base64,SGVsbG8=",
        "http://",
        "https://",
        "http:///no-host",
        "http://user:pass@example.com",
        "https://user@example.com/path",
        "https://example.com/path with spaces",
        "not-a-url",
        "//relative/protocol",
    ],
)
def test_normalize_http_url_invalid(invalid_url: str) -> None:
    with pytest.raises(ValueError):
        normalize_http_url(invalid_url)


def test_normalize_http_url_non_string() -> None:
    with pytest.raises(ValueError):
        normalize_http_url(123)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Canonical Schema Checksum
# ---------------------------------------------------------------------------


def test_canonical_schema_determinism() -> None:
    schema1 = {"type": "object", "properties": {"b": {"type": "string"}, "a": {"type": "number"}}}
    schema2 = {"properties": {"a": {"type": "number"}, "b": {"type": "string"}}, "type": "object"}

    assert canonical_schema_json(schema1) == canonical_schema_json(schema2)
    assert (
        canonical_schema_json(schema1)
        == '{"properties":{"a":{"type":"number"},"b":{"type":"string"}},"type":"object"}'
    )
    assert canonical_schema_checksum(schema1) == canonical_schema_checksum(schema2)
    assert (
        canonical_schema_checksum(schema1)
        == "551ecf9cb60254e004091bef85b18e929ed4abb6adee39e5b8425d678eaef893"
    )


# ---------------------------------------------------------------------------
# SourcePolicy
# ---------------------------------------------------------------------------


def test_source_policy_defaults_and_immutability() -> None:
    policy = SourcePolicy()
    assert policy.after_date is None

    dated_policy = SourcePolicy(after_date=date(2025, 1, 1))
    assert dated_policy.after_date == date(2025, 1, 1)

    with pytest.raises(ValidationError):
        policy.after_date = date(2025, 1, 1)  # type: ignore[misc]


def test_source_policy_extra_fields_forbidden() -> None:
    with pytest.raises(ValidationError) as exc:
        SourcePolicy.model_validate({"include_domains": ["example.com"]})
    assert "extra_forbidden" in str(exc.value)

    with pytest.raises(ValidationError) as exc:
        SourcePolicy.model_validate({"exclude_domains": ["blocked.com"]})
    assert "extra_forbidden" in str(exc.value)

    with pytest.raises(ValidationError) as exc:
        SourcePolicy.model_validate({"blocked_domains": ["spam.com"]})
    assert "extra_forbidden" in str(exc.value)


# ---------------------------------------------------------------------------
# RetrievedSource
# ---------------------------------------------------------------------------


def test_retrieved_source_date_basis_invariants() -> None:
    # Stated requires published_at
    src_stated = RetrievedSource(
        url="https://example.com/article",
        title="Article Title",
        excerpts=("Key excerpt 1", "Key excerpt 2"),
        published_at=date(2026, 3, 15),
        date_basis=DateBasis.stated,
    )
    assert src_stated.date_basis == DateBasis.stated
    assert src_stated.published_at == date(2026, 3, 15)
    assert src_stated.url == "https://example.com/article"

    # Undated requires published_at to be None
    src_undated = RetrievedSource(
        url="https://example.com/undated-page",
        title="Undated Title",
        excerpts=("Undated excerpt",),
        published_at=None,
        date_basis=DateBasis.undated,
    )
    assert src_undated.date_basis == DateBasis.undated
    assert src_undated.published_at is None

    # Adversarial 1: stated date_basis without published_at
    with pytest.raises(
        ValidationError, match="published_at is required when date_basis is 'stated'"
    ):
        RetrievedSource(
            url="https://example.com/fail",
            date_basis=DateBasis.stated,
            published_at=None,
        )

    # Adversarial 2: undated date_basis with published_at
    with pytest.raises(
        ValidationError, match="published_at must be None when date_basis is 'undated'"
    ):
        RetrievedSource(
            url="https://example.com/fail",
            date_basis=DateBasis.undated,
            published_at=date(2026, 1, 1),
        )


def test_retrieved_source_url_normalization() -> None:
    src = RetrievedSource(
        url="HTTP://EXAMPLE.COM:80/path",
        date_basis=DateBasis.undated,
    )
    assert src.url == "http://example.com/path"

    with pytest.raises(ValidationError):
        RetrievedSource(
            url="ftp://invalid.com",
            date_basis=DateBasis.undated,
        )


def test_retrieved_source_excerpts_coercion() -> None:
    src_single = RetrievedSource(
        url="https://example.com",
        excerpts="Single excerpt string",  # type: ignore[arg-type]
        date_basis=DateBasis.undated,
    )
    assert src_single.excerpts == ("Single excerpt string",)

    src_empty_filtered = RetrievedSource(
        url="https://example.com",
        excerpts=["", "   ", "Valid excerpt"],  # type: ignore[arg-type]
        date_basis=DateBasis.undated,
    )
    assert src_empty_filtered.excerpts == ("Valid excerpt",)


# ---------------------------------------------------------------------------
# RetrievalFinding
# ---------------------------------------------------------------------------


def test_retrieval_finding_valid_and_normalized() -> None:
    finding = RetrievalFinding(
        field_path=" person.role.title ",
        citations=("HTTPS://EXAMPLE.COM/page1", "http://example.com:80/page2"),
        reasoning="Found in executive team listing.",
        confidence=RetrievalConfidence.high,
    )
    assert finding.field_path == "person.role.title"
    assert finding.citations == (
        RetrievedSource(url="https://example.com/page1", date_basis=DateBasis.undated),
        RetrievedSource(url="http://example.com/page2", date_basis=DateBasis.undated),
    )
    assert finding.reasoning == "Found in executive team listing."
    assert finding.confidence == RetrievalConfidence.high


def test_retrieval_finding_adversarial() -> None:
    with pytest.raises(ValidationError, match="field_path must be a non-empty string"):
        RetrievalFinding(
            field_path="   ",
            citations=(),
            confidence=RetrievalConfidence.medium,
        )

    with pytest.raises(ValidationError):
        RetrievalFinding(
            field_path="valid.field",
            citations=("ftp://invalid-citation.com",),
            confidence=RetrievalConfidence.low,
        )


# ---------------------------------------------------------------------------
# RetrievalUsage
# ---------------------------------------------------------------------------


def test_retrieval_usage_defaults_and_valid_costs() -> None:
    usage = RetrievalUsage()
    assert usage.requests == 1
    assert usage.billable_units == 0
    assert usage.configured_price is None
    assert usage.computed_cost == Money(0)
    assert usage.provider_reported_cost is None

    custom_usage = RetrievalUsage(
        requests=3,
        billable_units=300,
        configured_price=Money("0.005"),
        computed_cost=Money("1.50"),
        provider_reported_cost=Money("1.48"),
    )
    assert custom_usage.requests == 3
    assert custom_usage.billable_units == 300
    assert custom_usage.configured_price == Decimal("0.005")
    assert custom_usage.computed_cost == Decimal("1.50")
    assert custom_usage.provider_reported_cost == Decimal("1.48")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"requests": -1},
        {"billable_units": -5},
        {"computed_cost": Money("-0.01")},
        {"provider_reported_cost": Money("-0.50")},
        {"configured_price": Money("-0.001")},
    ],
)
def test_retrieval_usage_negative_metrics_rejected(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RetrievalUsage(**kwargs)


# ---------------------------------------------------------------------------
# RetrievalRequest
# ---------------------------------------------------------------------------


def test_retrieval_request_valid_minimal() -> None:
    req = RetrievalRequest(
        objective="Find executive team for Acme Corp",
        queries=("Acme Corp executive team", " Acme Corp leadership "),
        mode=RetrievalMode.search,
        idempotency_key="idemp-12345",
    )
    assert req.objective == "Find executive team for Acme Corp"
    assert req.queries == ("Acme Corp executive team", "Acme Corp leadership")
    assert req.mode == RetrievalMode.search
    assert req.tier == RetrievalTier.standard
    assert req.output_schema is None
    assert req.schema_id is None
    assert req.schema_version is None
    assert req.schema_checksum is None
    assert req.source_policy == SourcePolicy()
    assert req.max_results is None
    assert req.timeout_seconds is None
    assert req.deadline is None
    assert req.idempotency_key == "idemp-12345"


def test_retrieval_request_queries_deduplication_and_trimming() -> None:
    req = RetrievalRequest(
        objective="Verify research target",
        queries=("  query 1  ", "query 2", "query 1", "  query 2  ", "query 3"),
        mode=RetrievalMode.research,
        idempotency_key="key-abc",
    )
    assert req.queries == ("query 1", "query 2", "query 3")


def test_retrieval_request_queries_empty_rejected() -> None:
    with pytest.raises(ValidationError, match="queries must contain at least one non-empty query"):
        RetrievalRequest(
            objective="Target",
            queries=(),
            mode=RetrievalMode.search,
            idempotency_key="key",
        )

    with pytest.raises(ValidationError, match="query cannot be empty or whitespace-only"):
        RetrievalRequest(
            objective="Target",
            queries=("   ",),
            mode=RetrievalMode.search,
            idempotency_key="key",
        )


def test_retrieval_request_empty_objective_and_idempotency_key() -> None:
    with pytest.raises(ValidationError, match="objective must be a non-empty string"):
        RetrievalRequest(
            objective="   ",
            queries=("query",),
            mode=RetrievalMode.search,
            idempotency_key="key",
        )

    with pytest.raises(ValidationError, match="idempotency_key must be a non-empty string"):
        RetrievalRequest(
            objective="objective",
            queries=("query",),
            mode=RetrievalMode.search,
            idempotency_key="   ",
        )


def test_retrieval_request_schema_validation_success() -> None:
    schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    checksum = canonical_schema_checksum(schema)

    req = RetrievalRequest(
        objective="Extract structured leadership info",
        queries=("Acme leadership schema",),
        mode=RetrievalMode.research,
        tier=RetrievalTier.deep,
        output_schema=schema,
        schema_id="acme.leadership",
        schema_version="1.0.0",
        schema_checksum=checksum,
        max_results=10,
        timeout_seconds=30.0,
        idempotency_key="idemp-schema-1",
    )
    assert req.output_schema == schema
    assert req.schema_id == "acme.leadership"
    assert req.schema_version == "1.0.0"
    assert req.schema_checksum == checksum
    assert req.max_results == 10
    assert req.timeout_seconds == 30.0


def test_retrieval_request_schema_adversarial() -> None:
    schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    checksum = canonical_schema_checksum(schema)

    # Checksum mismatch
    with pytest.raises(ValidationError, match="schema_checksum mismatch"):
        RetrievalRequest(
            objective="Target",
            queries=("query",),
            mode=RetrievalMode.research,
            output_schema=schema,
            schema_id="schema.id",
            schema_version="1.0",
            schema_checksum="wrong_checksum_value",
            idempotency_key="key",
        )

    # Missing schema_id when output_schema provided
    with pytest.raises(ValidationError, match="schema_id is required"):
        RetrievalRequest(
            objective="Target",
            queries=("query",),
            mode=RetrievalMode.research,
            output_schema=schema,
            schema_id="",
            schema_version="1.0",
            schema_checksum=checksum,
            idempotency_key="key",
        )

    # Missing schema_version when output_schema provided
    with pytest.raises(ValidationError, match="schema_version is required"):
        RetrievalRequest(
            objective="Target",
            queries=("query",),
            mode=RetrievalMode.research,
            output_schema=schema,
            schema_id="id",
            schema_version="",
            schema_checksum=checksum,
            idempotency_key="key",
        )

    # Missing schema_checksum when output_schema provided
    with pytest.raises(ValidationError, match="schema_checksum is required"):
        RetrievalRequest(
            objective="Target",
            queries=("query",),
            mode=RetrievalMode.research,
            output_schema=schema,
            schema_id="id",
            schema_version="1.0",
            schema_checksum=None,
            idempotency_key="key",
        )

    # Schema metadata provided without output_schema
    with pytest.raises(
        ValidationError, match="schema_id, schema_version, and schema_checksum must be None"
    ):
        RetrievalRequest(
            objective="Target",
            queries=("query",),
            mode=RetrievalMode.search,
            output_schema=None,
            schema_id="unexpected.id",
            idempotency_key="key",
        )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_results": 0},
        {"max_results": -1},
        {"timeout_seconds": 0.0},
        {"timeout_seconds": -5.0},
    ],
)
def test_retrieval_request_invalid_limits(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RetrievalRequest(
            objective="Target",
            queries=("query",),
            mode=RetrievalMode.search,
            idempotency_key="key",
            **kwargs,
        )


# ---------------------------------------------------------------------------
# ProviderRetrievalResult & AdmittedRetrievalResult
# ---------------------------------------------------------------------------


def test_provider_retrieval_result_valid() -> None:
    source = RetrievedSource(
        url="https://example.com/source",
        title="Title",
        excerpts=("Excerpt",),
        published_at=date(2026, 1, 10),
        date_basis=DateBasis.stated,
    )
    finding = RetrievalFinding(
        field_path="executive.name",
        citations=(
            RetrievedSource(
                url="https://example.com/source",
                title="Title",
                excerpts=("Excerpt",),
                published_at=date(2026, 1, 10),
                date_basis=DateBasis.stated,
            ),
        ),
        reasoning="Identified on page",
        confidence=RetrievalConfidence.high,
    )
    usage = RetrievalUsage(requests=1, computed_cost=Money("0.05"))

    res = ProviderRetrievalResult(
        provider_name="parallel",
        status="completed",
        mode=RetrievalMode.search,
        tier=RetrievalTier.standard,
        provider_request_id="req-999",
        provider_run_id="run-888",
        sources=(source,),
        findings=(finding,),
        structured_output={"name": "Alice Smith"},
        usage=usage,
        duration_ms=450,
        warnings=("Truncated excerpts",),
    )
    assert res.provider_name == "parallel"
    assert res.status == "completed"
    assert res.provider_request_id == "req-999"
    assert res.provider_run_id == "run-888"
    assert len(res.sources) == 1
    assert len(res.findings) == 1
    assert res.structured_output == {"name": "Alice Smith"}
    assert res.duration_ms == 450
    assert res.warnings == ("Truncated excerpts",)


def test_provider_retrieval_result_adversarial() -> None:
    with pytest.raises(ValidationError, match="provider_name must be a non-empty string"):
        ProviderRetrievalResult(provider_name="  ", status="completed")

    with pytest.raises(ValidationError, match="status must be a non-empty string"):
        ProviderRetrievalResult(provider_name="parallel", status="  ")

    with pytest.raises(ValidationError):
        ProviderRetrievalResult(provider_name="parallel", status="completed", duration_ms=-1)


def test_admitted_retrieval_result_valid() -> None:
    source = RetrievedSource(
        url="https://example.com/admitted",
        title="Admitted Source",
        excerpts=("Clean content",),
        published_at=None,
        date_basis=DateBasis.undated,
    )
    res = AdmittedRetrievalResult(
        sources=(source,),
        findings=(),
        structured_output={"result": 42},
        usage=RetrievalUsage(computed_cost=Money("0.02")),
        duration_ms=120,
    )
    assert len(res.sources) == 1
    assert res.sources[0].url == "https://example.com/admitted"
    assert res.duration_ms == 120
    assert res.usage.computed_cost == Decimal("0.02")


# ---------------------------------------------------------------------------
# JSON Round-trip tests
# ---------------------------------------------------------------------------


def test_json_roundtrip_core_models() -> None:
    # 1. SourcePolicy
    policy = SourcePolicy(after_date=date(2026, 4, 1))
    policy_json = policy.model_dump_json()
    assert SourcePolicy.model_validate_json(policy_json) == policy

    # 2. RetrievedSource
    source = RetrievedSource(
        url="https://example.com/roundtrip",
        title="Roundtrip Title",
        excerpts=("Excerpt A", "Excerpt B"),
        published_at=date(2026, 2, 20),
        date_basis=DateBasis.stated,
    )
    source_json = source.model_dump_json()
    assert RetrievedSource.model_validate_json(source_json) == source

    # 3. RetrievalFinding
    finding = RetrievalFinding(
        field_path="company.founding_year",
        citations=(
            RetrievedSource(url="https://example.com/page-1", date_basis=DateBasis.undated),
            RetrievedSource(url="https://example.com/page-2", date_basis=DateBasis.undated),
        ),
        reasoning="Confirmed across articles",
        confidence=RetrievalConfidence.medium,
    )
    finding_json = finding.model_dump_json()
    assert RetrievalFinding.model_validate_json(finding_json) == finding

    # 4. RetrievalUsage
    usage = RetrievalUsage(
        requests=2,
        billable_units=50,
        configured_price=Money("0.010"),
        computed_cost=Money("0.50"),
        provider_reported_cost=Money("0.48"),
    )
    usage_json = usage.model_dump_json()
    assert RetrievalUsage.model_validate_json(usage_json) == usage

    # 5. RetrievalRequest
    schema = {"type": "object", "properties": {"title": {"type": "string"}}}
    checksum = canonical_schema_checksum(schema)
    req = RetrievalRequest(
        objective="Deep company research",
        queries=("Acme Corp profile", "Acme Corp background"),
        mode=RetrievalMode.research,
        tier=RetrievalTier.deep,
        output_schema=schema,
        schema_id="acme.schema",
        schema_version="2.0.0",
        schema_checksum=checksum,
        source_policy=policy,
        max_results=25,
        timeout_seconds=45.0,
        deadline=datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc),
        idempotency_key="idemp-roundtrip-test",
    )
    req_json = req.model_dump_json()
    req_restored = RetrievalRequest.model_validate_json(req_json)
    assert req_restored == req

    # 5b. Deadline rules: naive datetimes are rejected; timeout+deadline coexist
    # with a defined precedence (earliest of the two bounds wins).
    from datetime import UTC as _UTC

    with pytest.raises(ValidationError, match="timezone-aware"):
        RetrievalRequest(
            objective="Naive deadline",
            queries=("q",),
            mode=RetrievalMode.search,
            idempotency_key="naive-deadline",
            deadline=datetime(2026, 9, 1, 12, 0, 0),  # noqa: DTZ001 - naive, on purpose
        )

    both = RetrievalRequest(
        objective="Both bounds",
        queries=("q",),
        mode=RetrievalMode.search,
        idempotency_key="both-bounds",
        timeout_seconds=30.0,
        deadline=datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc),
    )
    moment = datetime(2026, 12, 31, 23, 59, 50, tzinfo=_UTC)
    assert effective_deadline(both, now=moment) == both.deadline  # deadline binds first
    later = datetime(2026, 12, 31, 23, 0, 0, tzinfo=_UTC)
    assert effective_deadline(both, now=later) == later + timedelta(seconds=30)  # timeout binds
    neither = RetrievalRequest(
        objective="No bounds", queries=("q",), mode=RetrievalMode.search, idempotency_key="none"
    )
    assert effective_deadline(neither, now=moment) is None

    # 6. ProviderRetrievalResult
    prov_res = ProviderRetrievalResult(
        provider_name="parallel",
        status="completed",
        mode=RetrievalMode.research,
        tier=RetrievalTier.deep,
        provider_request_id="prov-req-1",
        provider_run_id="prov-run-1",
        sources=(source,),
        findings=(finding,),
        structured_output={"title": "Roundtrip"},
        usage=usage,
        duration_ms=620,
        warnings=("Test warning",),
    )
    prov_res_json = prov_res.model_dump_json()
    assert ProviderRetrievalResult.model_validate_json(prov_res_json) == prov_res

    # 7. AdmittedRetrievalResult
    admitted_res = AdmittedRetrievalResult(
        sources=(source,),
        findings=(finding,),
        structured_output={"title": "Roundtrip"},
        usage=usage,
        duration_ms=620,
        warnings=(),
    )
    admitted_res_json = admitted_res.model_dump_json()
    assert AdmittedRetrievalResult.model_validate_json(admitted_res_json) == admitted_res


# ---------------------------------------------------------------------------
# Package export check
# ---------------------------------------------------------------------------


def test_contracts_package_exports() -> None:
    import mip_contracts

    assert hasattr(mip_contracts, "RetrievalMode")
    assert hasattr(mip_contracts, "AdmissionDisposition")
    assert hasattr(mip_contracts, "AdmissionPolicy")
    assert hasattr(mip_contracts, "RetrievalRedactionRecord")
    assert hasattr(mip_contracts, "RetrievalTier")
    assert hasattr(mip_contracts, "DateBasis")
    assert hasattr(mip_contracts, "RetrievalConfidence")
    assert hasattr(mip_contracts, "SourcePolicy")
    assert hasattr(mip_contracts, "RetrievalRequest")
    assert hasattr(mip_contracts, "RetrievedSource")
    assert hasattr(mip_contracts, "RetrievalFinding")
    assert hasattr(mip_contracts, "RetrievalUsage")
    assert hasattr(mip_contracts, "ProviderRetrievalResult")
    assert hasattr(mip_contracts, "AdmittedRetrievalResult")
    assert hasattr(mip_contracts, "canonical_schema_checksum")
    assert hasattr(mip_contracts, "canonical_schema_json")
    assert hasattr(mip_contracts, "normalize_http_url")
    assert hasattr(mip_contracts, "retrieval")
