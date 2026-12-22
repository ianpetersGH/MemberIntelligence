"""Interpret and union independent person-research retrieval runs (issue #465, R2).

The provider-neutral retrieval seam deliberately does not know what a person identity
confirmation means.  This module supplies that application meaning at the R1 schema
boundary.  It accepts and returns only :mod:`mip_contracts` retrieval values; it does not
execute repeats, select providers, persist results, or promote anything into research facts.

Union is intentionally monotone: one valid confirming run confirms the union.  A second
or third run is coverage, never a vote.  Every per-run result remains available verbatim;
the deduplicated sources/findings are a derived inspection view, not a replacement record.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable

from jsonschema import Draft202012Validator

from mip_contracts.enums import IdentityStatus
from mip_contracts.retrieval import (
    AdmittedRetrievalResult,
    RetrievalFinding,
    RetrievalMode,
    RetrievalRequest,
    RetrievedSource,
    canonical_schema_checksum,
)

from .retrieval_request import (
    PERSON_RESEARCH_SCHEMA_CHECKSUM,
    PERSON_RESEARCH_SCHEMA_ID,
    PERSON_RESEARCH_SCHEMA_VERSION,
    PERSON_RESEARCH_V1_SCHEMA_CHECKSUM,
    PERSON_RESEARCH_V1_SCHEMA_ID,
    PERSON_RESEARCH_V1_SCHEMA_VERSION,
    PERSON_RESEARCH_V2_1_SCHEMA_CHECKSUM,
    PERSON_RESEARCH_V2_SCHEMA_CHECKSUM,
    PERSON_RESEARCH_V2_SCHEMA_ID,
    PERSON_RESEARCH_V2_SCHEMA_VERSION,
    PERSON_RESEARCH_V3_SCHEMA_CHECKSUM,
    PERSON_RESEARCH_V3_SCHEMA_ID,
    PERSON_RESEARCH_V3_SCHEMA_VERSION,
)

_MISSING_STRUCTURED_OUTPUT = "structured_output is missing"
_INVALID_STRUCTURED_OUTPUT = "structured_output failed Draft 2020-12 validation"
_MISSING_IDENTITY_STATUS = "identity_status is missing or malformed"
_MALFORMED_ANCHORS = "identity_anchors_used is missing or malformed"
_MALFORMED_RESOLVED_ANCHORS = "resolved_anchors is malformed"
_INSUFFICIENT_CONFIRMATION_ANCHORS = (
    "CONFIRMED identity_status requires at least two distinct nonblank identity anchors"
)
_NOT_PERSON_RESEARCH = "request is not the pinned person-research research-mode schema"


@dataclass(frozen=True)
class ResolvedAnchor:
    """One typed identity anchor and the public page that established it."""

    kind: str
    value: str
    source_url: str
    source_date: date | None


@dataclass(frozen=True)
class PersonResearchRunInterpretation:
    """Fail-closed interpretation of one admitted result and its exact request.

    ``result`` is retained by identity, not copied or normalized.  ``boundary_error`` is a
    closed implementation diagnostic for malformed/not-applicable input; it never repairs
    provider output into a confirmation.
    """

    request: RetrievalRequest
    result: AdmittedRetrievalResult
    identity_status: IdentityStatus | None
    identity_anchors_used: tuple[str, ...]
    resolved_anchors: tuple[ResolvedAnchor, ...] = ()
    boundary_error: str | None = None

    @property
    def is_confirmation(self) -> bool:
        """Whether this individual run is a valid person-research confirmation."""
        return (
            self.boundary_error is None
            and self.identity_status is IdentityStatus.CONFIRMED
            and len(self.identity_anchors_used) >= 2
        )


@dataclass(frozen=True)
class PersonResearchUnion:
    """A no-vote union plus a lossless ordered record of every independent run.

    ``sources`` and ``findings`` contain evidence from confirming runs only.  Ambiguous,
    not-found, malformed, and Search results remain fully visible in ``runs`` but cannot
    contribute confirmation evidence.
    """

    runs: tuple[PersonResearchRunInterpretation, ...]
    confirmations: tuple[PersonResearchRunInterpretation, ...]
    sources: tuple[RetrievedSource, ...]
    findings: tuple[RetrievalFinding, ...]
    identity_anchors_used: tuple[str, ...]
    resolved_anchors: tuple[ResolvedAnchor, ...]

    @property
    def is_confirmed(self) -> bool:
        """True when any individual run confirmed; no quorum is ever applied."""
        return bool(self.confirmations)

    @property
    def individual_results(self) -> tuple[AdmittedRetrievalResult, ...]:
        """Every admitted result, unchanged and in caller-supplied run order."""
        return tuple(run.result for run in self.runs)


def _person_research_request_version(request: RetrievalRequest) -> str | None:
    if request.mode is not RetrievalMode.research or request.output_schema is None:
        return None
    metadata = (request.schema_id, request.schema_version, request.schema_checksum)
    if metadata == (
        PERSON_RESEARCH_V1_SCHEMA_ID,
        PERSON_RESEARCH_V1_SCHEMA_VERSION,
        PERSON_RESEARCH_V1_SCHEMA_CHECKSUM,
    ):
        version = "1"
    elif metadata == (
        PERSON_RESEARCH_V2_SCHEMA_ID,
        PERSON_RESEARCH_V2_SCHEMA_VERSION,
        PERSON_RESEARCH_V2_SCHEMA_CHECKSUM,
    ):
        version = "2"
    elif metadata == (
        PERSON_RESEARCH_V2_SCHEMA_ID,
        PERSON_RESEARCH_V2_SCHEMA_VERSION,
        PERSON_RESEARCH_V2_1_SCHEMA_CHECKSUM,
    ):
        version = "2.1"
    elif metadata == (
        PERSON_RESEARCH_V3_SCHEMA_ID,
        PERSON_RESEARCH_V3_SCHEMA_VERSION,
        PERSON_RESEARCH_V3_SCHEMA_CHECKSUM,
    ):
        version = "2.2"
    elif metadata == (
        PERSON_RESEARCH_SCHEMA_ID,
        PERSON_RESEARCH_SCHEMA_VERSION,
        PERSON_RESEARCH_SCHEMA_CHECKSUM,
    ):
        version = "2.3"
    else:
        return None
    try:
        if canonical_schema_checksum(request.output_schema) != request.schema_checksum:
            return None
    except (TypeError, ValueError):
        # ``RetrievalRequest`` validates this at construction, but the nested schema dict is
        # mutable even on the frozen Pydantic model. A caller mutation must fail closed.
        return None
    return version


def _is_person_research_request(request: RetrievalRequest) -> bool:
    return _person_research_request_version(request) is not None


def _schema_boundary_error(schema: dict[str, Any], output: dict[str, Any]) -> str | None:
    """Return deterministic, value-free evidence for a Draft 2020-12 violation."""
    errors = sorted(
        Draft202012Validator(schema).iter_errors(output),
        key=lambda error: (
            tuple(str(part) for part in error.absolute_path),
            str(error.validator),
            tuple(str(part) for part in error.absolute_schema_path),
            error.message,
        ),
    )
    if not errors:
        return None
    first = errors[0]
    path = "$" + "".join(
        f"[{part}]" if isinstance(part, int) else f".{part}" for part in first.absolute_path
    )
    return f"{_INVALID_STRUCTURED_OUTPUT}: {len(errors)} error(s); first={path} ({first.validator})"


def _identity_status(value: object) -> IdentityStatus | None:
    """Parse only the frozen schema's exact spelling; malformed values fail closed."""
    if not isinstance(value, str):
        return None
    try:
        return IdentityStatus(value)
    except ValueError:
        return None


def _identity_anchors(value: object) -> tuple[str, ...] | None:
    """Normalize whitespace and remove exact duplicates in stable encounter order."""
    if not isinstance(value, (list, tuple)):
        return None
    anchors: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            return None
        anchor = item.strip()
        if anchor not in seen:
            anchors.append(anchor)
            seen.add(anchor)
    return tuple(anchors)


def _resolved_anchors(value: object) -> tuple[ResolvedAnchor, ...] | None:
    """Parse schema-validated v2 anchors without repairing invalid calendar dates."""
    if not isinstance(value, (list, tuple)):
        return None
    resolved: list[ResolvedAnchor] = []
    for item in value:
        if not isinstance(item, dict):
            return None
        source_date_value = item.get("source_date")
        if source_date_value == "undated":
            parsed_date = None
        elif isinstance(source_date_value, str):
            try:
                parsed_date = date.fromisoformat(source_date_value)
            except ValueError:
                return None
        else:
            return None
        kind = item.get("kind")
        anchor_value = item.get("value")
        source_url = item.get("source_url")
        if not all(isinstance(part, str) for part in (kind, anchor_value, source_url)):
            return None
        assert isinstance(kind, str)
        assert isinstance(anchor_value, str)
        assert isinstance(source_url, str)
        resolved.append(
            ResolvedAnchor(
                kind=kind,
                value=anchor_value,
                source_url=source_url,
                source_date=parsed_date,
            )
        )
    return tuple(resolved)


def interpret_person_research_run(
    request: RetrievalRequest,
    result: AdmittedRetrievalResult,
) -> PersonResearchRunInterpretation:
    """Interpret one admitted result without throwing on empty/malformed output.

    A generic Search request can carry sources or even a forged ``identity_status`` value;
    it is still not person-research and can never confirm.  The pinned R1 schema metadata
    and research mode are both required before the structured output is interpreted.
    """
    if not isinstance(request, RetrievalRequest):
        raise TypeError("request must be a mip_contracts.retrieval.RetrievalRequest")
    if not isinstance(result, AdmittedRetrievalResult):
        raise TypeError("result must be a mip_contracts.retrieval.AdmittedRetrievalResult")

    request_version = _person_research_request_version(request)
    if request_version is None:
        return PersonResearchRunInterpretation(
            request=request,
            result=result,
            identity_status=None,
            identity_anchors_used=(),
            boundary_error=_NOT_PERSON_RESEARCH,
        )

    output = result.structured_output
    if output is None:
        return PersonResearchRunInterpretation(
            request=request,
            result=result,
            identity_status=None,
            identity_anchors_used=(),
            boundary_error=_MISSING_STRUCTURED_OUTPUT,
        )

    # The request's schema is present and freshly checksum-verified by
    # ``_is_person_research_request``. Validation happens after local content admission,
    # because admission may remove a contaminated section and thereby invalidate the
    # provider's formerly complete object. A remainder is not repaired into a confirmation.
    assert request.output_schema is not None
    schema_error = _schema_boundary_error(request.output_schema, output)
    if schema_error is not None:
        return PersonResearchRunInterpretation(
            request=request,
            result=result,
            identity_status=None,
            identity_anchors_used=(),
            boundary_error=schema_error,
        )

    identity_status = _identity_status(output.get("identity_status"))
    if identity_status is None:
        return PersonResearchRunInterpretation(
            request=request,
            result=result,
            identity_status=None,
            identity_anchors_used=(),
            boundary_error=_MISSING_IDENTITY_STATUS,
        )

    anchors = _identity_anchors(output.get("identity_anchors_used"))
    if anchors is None:
        return PersonResearchRunInterpretation(
            request=request,
            result=result,
            identity_status=identity_status,
            identity_anchors_used=(),
            boundary_error=_MALFORMED_ANCHORS,
        )
    if identity_status is IdentityStatus.CONFIRMED and len(anchors) < 2:
        return PersonResearchRunInterpretation(
            request=request,
            result=result,
            identity_status=identity_status,
            identity_anchors_used=anchors,
            boundary_error=_INSUFFICIENT_CONFIRMATION_ANCHORS,
        )
    resolved_anchors: tuple[ResolvedAnchor, ...] = ()
    if identity_status is IdentityStatus.CONFIRMED and request_version in {
        "2",
        "2.1",
        "2.2",
        "2.3",
    }:
        parsed_resolved_anchors = _resolved_anchors(output.get("resolved_anchors"))
        if parsed_resolved_anchors is None:
            return PersonResearchRunInterpretation(
                request=request,
                result=result,
                identity_status=identity_status,
                identity_anchors_used=anchors,
                boundary_error=_MALFORMED_RESOLVED_ANCHORS,
            )
        resolved_anchors = parsed_resolved_anchors
    return PersonResearchRunInterpretation(
        request=request,
        result=result,
        identity_status=identity_status,
        identity_anchors_used=anchors,
        resolved_anchors=resolved_anchors,
    )


def _source_key(source: RetrievedSource) -> str:
    """Exact canonical identity: same URL with different evidence remains inspectable."""
    return source.model_dump_json()


def _finding_key(finding: RetrievalFinding) -> tuple[str, str, str]:
    """A semantic finding key that intentionally excludes its citation collection."""
    return (finding.field_path, finding.reasoning, finding.confidence.value)


def union_person_research_runs(
    runs: Iterable[PersonResearchRunInterpretation],
) -> PersonResearchUnion:
    """Union valid confirmations across independent runs without majority voting.

    Ordering is deterministic and caller controlled: runs and confirmations retain input
    order; sources, anchors, findings, and citations retain first encounter order.  Exact
    duplicate evidence is removed only from the derived union view.  Findings with the same
    field/reasoning/confidence merge their citations; disagreements remain separate findings.
    """
    ordered_runs = tuple(runs)
    if not all(isinstance(run, PersonResearchRunInterpretation) for run in ordered_runs):
        raise TypeError("runs must contain PersonResearchRunInterpretation values")
    if ordered_runs:
        expected_request = ordered_runs[0].request.model_dump(
            mode="json", exclude={"idempotency_key"}
        )
        if any(
            run.request.model_dump(mode="json", exclude={"idempotency_key"}) != expected_request
            for run in ordered_runs[1:]
        ):
            raise ValueError("independent runs must carry the same sealed request semantics")

    confirmations = tuple(run for run in ordered_runs if run.is_confirmation)

    source_order: list[RetrievedSource] = []
    source_keys: set[str] = set()
    anchor_order: list[str] = []
    anchor_keys: set[str] = set()
    resolved_anchor_order: list[ResolvedAnchor] = []
    resolved_anchor_keys: set[ResolvedAnchor] = set()
    finding_order: list[tuple[str, str, str]] = []
    finding_values: dict[tuple[str, str, str], RetrievalFinding] = {}
    finding_citations: dict[tuple[str, str, str], list[RetrievedSource]] = {}
    finding_citation_keys: dict[tuple[str, str, str], set[str]] = {}

    def add_source(source: RetrievedSource) -> None:
        key = _source_key(source)
        if key not in source_keys:
            source_keys.add(key)
            source_order.append(source)

    for run in confirmations:
        for anchor in run.identity_anchors_used:
            if anchor not in anchor_keys:
                anchor_keys.add(anchor)
                anchor_order.append(anchor)

        for resolved_anchor in run.resolved_anchors:
            if resolved_anchor not in resolved_anchor_keys:
                resolved_anchor_keys.add(resolved_anchor)
                resolved_anchor_order.append(resolved_anchor)

        for source in run.result.sources:
            add_source(source)

        for finding in run.result.findings:
            key = _finding_key(finding)
            if key not in finding_values:
                finding_order.append(key)
                finding_values[key] = finding
                finding_citations[key] = []
                finding_citation_keys[key] = set()
            for citation in finding.citations:
                citation_key = _source_key(citation)
                if citation_key not in finding_citation_keys[key]:
                    finding_citation_keys[key].add(citation_key)
                    finding_citations[key].append(citation)
                add_source(citation)

    findings = tuple(
        RetrievalFinding(
            field_path=finding_values[key].field_path,
            citations=tuple(finding_citations[key]),
            reasoning=finding_values[key].reasoning,
            confidence=finding_values[key].confidence,
        )
        for key in finding_order
    )
    return PersonResearchUnion(
        runs=ordered_runs,
        confirmations=confirmations,
        sources=tuple(source_order),
        findings=findings,
        identity_anchors_used=tuple(anchor_order),
        resolved_anchors=tuple(resolved_anchor_order),
    )


__all__ = [
    "PersonResearchRunInterpretation",
    "PersonResearchUnion",
    "ResolvedAnchor",
    "interpret_person_research_run",
    "union_person_research_runs",
]
