"""Issue #465 slice R2: person-research interpretation and no-vote union."""

from __future__ import annotations

import ast
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from mip_contracts.enums import Disambiguator, IdentityStatus
from mip_contracts.research import ResearchSeed
from mip_contracts.retrieval import (
    AdmittedRetrievalResult,
    DateBasis,
    RetrievalConfidence,
    RetrievalFinding,
    RetrievalMode,
    RetrievalRequest,
    RetrievalTier,
    RetrievedSource,
    SourcePolicy,
)
from mip_research import (
    ResolvedAnchor,
    build_person_research_request,
    interpret_person_research_run,
    union_person_research_runs,
)

_SOURCE_ROOT = Path(__file__).parents[1] / "src" / "mip_research"


def _request(repeat_ordinal: int = 1, *, version: str = "2") -> RetrievalRequest:
    return build_person_research_request(
        ResearchSeed(
            name="Ada North",
            spouse_name="River North",
            municipality="Alderbrook, NY",
            age_band="40s",
            occupation_hint="Northstar Systems founder",
            disambiguators=(Disambiguator.employer_hint,),
        ),
        repeat_ordinal=repeat_ordinal,
        version=version,
    )


def _source(url: str, excerpt: str = "") -> RetrievedSource:
    return RetrievedSource(
        url=url,
        excerpts=(excerpt,) if excerpt else (),
        date_basis=DateBasis.undated,
    )


def _result(
    status: object = "CONFIRMED",
    *,
    anchors: object = ("name+employer", "name+municipality"),
    sources: tuple[RetrievedSource, ...] = (),
    findings: tuple[RetrievalFinding, ...] = (),
    resolved_anchors: object = (),
    version: str = "2",
) -> AdmittedRetrievalResult:
    json_anchors = list(anchors) if isinstance(anchors, (list, tuple)) else anchors
    output: dict[str, object] = {
        "identity_status": status,
        "identity_anchors_used": json_anchors,
        "claims": [],
        "unknowns": [],
        "contradictions": [],
        "sources_checked_but_empty": [],
        "narrative": "",
    }
    if version in {"2", "2.1", "2.2", "2.3"}:
        output["resolved_anchors"] = (
            list(resolved_anchors)
            if isinstance(resolved_anchors, (list, tuple))
            else resolved_anchors
        )
    return AdmittedRetrievalResult(
        structured_output=output,
        sources=sources,
        findings=findings,
    )


def _finding(
    field: str,
    reasoning: str,
    *citations: RetrievedSource,
    confidence: RetrievalConfidence = RetrievalConfidence.high,
) -> RetrievalFinding:
    return RetrievalFinding(
        field_path=field,
        reasoning=reasoning,
        confidence=confidence,
        citations=citations,
    )


def _valid_output() -> dict[str, Any]:
    output = _result().structured_output
    assert output is not None
    return dict(output)


def _valid_claim() -> dict[str, Any]:
    return {
        "category": "career",
        "state": "CONFIRMED",
        "claim": "Ada founded Northstar.",
        "source_url": "https://example.com/profile",
        "source_date": "undated",
        "confidence": "high",
    }


def _resolved(
    kind: str,
    value: str,
    source_url: str,
    source_date: str = "undated",
) -> dict[str, str]:
    return {
        "kind": kind,
        "value": value,
        "source_url": source_url,
        "source_date": source_date,
    }


def test_two_run_union_accepts_either_confirmation_and_keeps_both_results() -> None:
    request = _request()
    ambiguous_result = _result("AMBIGUOUS", anchors=("name",))
    confirmed_result = _result(
        sources=(_source("https://example.com/company"),),
        findings=(
            _finding(
                "claims[0]",
                "Company biography supplies the role.",
                _source("https://example.com/company"),
            ),
        ),
    )
    ambiguous = interpret_person_research_run(request, ambiguous_result)
    confirmed = interpret_person_research_run(request, confirmed_result)

    union = union_person_research_runs((ambiguous, confirmed))

    assert union.is_confirmed
    assert union.runs == (ambiguous, confirmed)
    assert union.confirmations == (confirmed,)
    assert union.individual_results == (ambiguous_result, confirmed_result)
    assert union.individual_results[0] is ambiguous_result
    assert union.individual_results[1] is confirmed_result
    assert [source.url for source in union.sources] == ["https://example.com/company"]


def test_single_run_disagreements_remain_inspectable_and_do_not_cancel() -> None:
    request = _request()
    confirmed = interpret_person_research_run(request, _result("CONFIRMED"))
    not_found = interpret_person_research_run(request, _result("NOT_FOUND", anchors=()))

    forward = union_person_research_runs((confirmed, not_found))
    reverse = union_person_research_runs((not_found, confirmed))

    assert forward.is_confirmed and reverse.is_confirmed
    assert forward.confirmations == (confirmed,)
    assert reverse.confirmations == (confirmed,)
    assert [run.identity_status for run in forward.runs] == [
        IdentityStatus.CONFIRMED,
        IdentityStatus.NOT_FOUND,
    ]
    assert [run.identity_status for run in reverse.runs] == [
        IdentityStatus.NOT_FOUND,
        IdentityStatus.CONFIRMED,
    ]


def test_three_run_union_proves_there_is_no_majority_vote() -> None:
    request = _request()
    only_confirmation = interpret_person_research_run(request, _result("CONFIRMED"))
    two_non_confirmations = (
        interpret_person_research_run(request, _result("AMBIGUOUS", anchors=("name",))),
        interpret_person_research_run(request, _result("NOT_FOUND", anchors=())),
    )

    union = union_person_research_runs((only_confirmation, *two_non_confirmations))

    assert union.is_confirmed
    assert union.confirmations == (only_confirmation,)
    assert len(union.runs) == 3


def test_v1_manifest_still_interprets_with_no_typed_anchors() -> None:
    request = _request(version="1")
    run = interpret_person_research_run(request, _result(version="1"))

    assert run.is_confirmation
    assert run.resolved_anchors == ()


@pytest.mark.parametrize("version", ["2", "2.1", "2.2", "2.3"])
def test_both_v2_schema_revisions_remain_interpretable(version: str) -> None:
    resolved = _resolved("employer", "Northstar", "https://example.com/northstar")
    request = _request(version=version)
    run = interpret_person_research_run(
        request,
        _result(version=version, resolved_anchors=(resolved,)),
    )

    assert run.is_confirmation
    assert len(run.resolved_anchors) == 1
    assert run.resolved_anchors[0].value == "Northstar"


def test_v2_3_interpretation_preserves_typed_contact_and_family_claims() -> None:
    output = _result(version="2.3").structured_output
    assert output is not None
    output["claims"] = [
        {
            "category": "contact",
            "state": "CONFIRMED",
            "claim": "Ada North's firm directory lists ada@example.org.",
            "source_url": "https://example.com/directory",
            "source_date": "2026-09-08",
            "confidence": "high",
            "contact": {"kind": "email", "value": "ada@example.org", "label": "firm"},
        },
        {
            "category": "family",
            "state": "CONFIRMED",
            "claim": "The source identifies River North as Ada North's spouse.",
            "source_url": "https://example.com/profile",
            "source_date": "undated",
            "confidence": "high",
            "family": {
                "related_person_name": "River North",
                "relationship_type": "SPOUSE",
                "direction": "related_is",
            },
        },
        {
            "category": "family",
            "state": "CONFIRMED",
            "claim": "Ada North attended the event with River North.",
            "source_url": "https://example.com/event",
            "source_date": "2026-09-08",
            "confidence": "medium",
        },
    ]

    run = interpret_person_research_run(
        _request(version="2.3"),
        AdmittedRetrievalResult(structured_output=output),
    )

    assert run.is_confirmation
    assert run.boundary_error is None
    assert run.result.structured_output == output
    assert run.result.structured_output["claims"][1]["family"]["direction"] == "related_is"


def test_v2_2_schema_v3_replay_remains_interpretable() -> None:
    request = _request(version="2.2")
    result = _result(
        version="2.2",
        resolved_anchors=(
            _resolved("street_address", "77 Sample Street", "https://example.com/deed"),
        ),
    )
    run = interpret_person_research_run(request, result)

    assert run.is_confirmation
    assert run.resolved_anchors[0].kind == "street_address"


@pytest.mark.parametrize("status", ["AMBIGUOUS", "NOT_FOUND"])
def test_nonconfirming_v2_runs_never_expose_typed_anchors(status: str) -> None:
    run = interpret_person_research_run(
        _request(),
        _result(
            status,
            anchors=("name",),
            resolved_anchors=(_resolved("employer", "Northstar", "https://example.com/northstar"),),
        ),
    )

    assert not run.is_confirmation
    assert run.resolved_anchors == ()


def test_typed_anchor_union_is_first_seen_exact_deduplicated_and_never_votes() -> None:
    employer = _resolved("employer", "Northstar", "https://example.com/a", "2026-08-31")
    spouse = _resolved("spouse", "River North", "https://example.com/b")
    same_value_different_page = _resolved(
        "employer", "Northstar", "https://example.com/c", "2026-08-31"
    )
    request = _request()
    first = interpret_person_research_run(
        request,
        _result(resolved_anchors=(employer, spouse)),
    )
    non_confirmation = interpret_person_research_run(
        request,
        _result(
            "AMBIGUOUS",
            anchors=("name",),
            resolved_anchors=(_resolved("municipality", "Brackett", "https://example.com/d"),),
        ),
    )
    second = interpret_person_research_run(
        request,
        _result(resolved_anchors=(spouse, same_value_different_page)),
    )

    union = union_person_research_runs((first, non_confirmation, second))

    assert union.is_confirmed
    assert union.resolved_anchors == (
        ResolvedAnchor("employer", "Northstar", "https://example.com/a", date(2026, 8, 31)),
        ResolvedAnchor("spouse", "River North", "https://example.com/b", None),
        ResolvedAnchor("employer", "Northstar", "https://example.com/c", date(2026, 8, 31)),
    )


def test_invalid_typed_anchor_calendar_date_fails_closed() -> None:
    run = interpret_person_research_run(
        _request(),
        _result(
            resolved_anchors=(
                _resolved("employer", "Northstar", "https://example.com/a", "2026-99-99"),
            )
        ),
    )

    assert not run.is_confirmation
    assert run.resolved_anchors == ()
    assert run.boundary_error == "resolved_anchors is malformed"


def test_all_individual_duplicate_results_are_retained_but_union_evidence_is_deduplicated() -> None:
    request = _request()
    citation = _source("https://example.com/profile", "Ada founded Northstar.")
    result = _result(
        sources=(citation, citation),
        findings=(_finding("claims[0]", "The biography states the role.", citation, citation),),
    )
    first = interpret_person_research_run(request, result)
    second = interpret_person_research_run(request, result)

    union = union_person_research_runs((first, second))

    assert union.runs == (first, second)
    assert union.individual_results == (result, result)
    assert union.individual_results[0] is result
    assert union.individual_results[1] is result
    assert union.sources == (citation,)
    assert len(union.findings) == 1
    assert union.findings[0].citations == (citation,)


def test_duplicate_findings_merge_citations_while_disagreements_remain_separate() -> None:
    request = _request()
    first_source = _source("https://example.com/a")
    second_source = _source("https://example.com/b")
    one = interpret_person_research_run(
        request,
        _result(
            findings=(
                _finding("claims[0]", "same reasoning", first_source),
                _finding("claims[0]", "run-one disagreement", first_source),
            )
        ),
    )
    two = interpret_person_research_run(
        request,
        _result(
            findings=(
                _finding("claims[0]", "same reasoning", second_source),
                _finding(
                    "claims[0]",
                    "run-two disagreement",
                    second_source,
                    confidence=RetrievalConfidence.low,
                ),
            )
        ),
    )

    union = union_person_research_runs((one, two))

    assert [finding.reasoning for finding in union.findings] == [
        "same reasoning",
        "run-one disagreement",
        "run-two disagreement",
    ]
    assert union.findings[0].citations == (first_source, second_source)
    assert [source.url for source in union.sources] == [
        "https://example.com/a",
        "https://example.com/b",
    ]


def test_search_sources_and_forged_search_confirmation_never_confirm() -> None:
    request = _request()
    search_request = type(request).model_validate(
        {**request.model_dump(), "mode": RetrievalMode.search}
    )
    result = _result(
        "CONFIRMED",
        sources=(_source("https://search.example/result"),),
    )

    interpreted = interpret_person_research_run(search_request, result)
    union = union_person_research_runs((interpreted,))

    assert not interpreted.is_confirmation
    assert interpreted.identity_status is None
    assert interpreted.boundary_error is not None
    assert not union.is_confirmed
    assert union.sources == ()
    assert union.individual_results == (result,)


@pytest.mark.parametrize(
    ("structured_output", "error_path", "validator", "error_count"),
    [
        (
            {
                "identity_status": "CONFIRMED",
                "identity_anchors_used": ["name+employer", "name+municipality"],
            },
            "$",
            "required",
            6,
        ),
        (
            {
                **_valid_output(),
                "claims": "not-an-array",
            },
            "$.claims",
            "type",
            1,
        ),
        (
            {
                **_valid_output(),
                "forbidden_extra": "must not pass",
            },
            "$",
            "additionalProperties",
            1,
        ),
        (
            {
                **_valid_output(),
                "claims": [
                    {
                        **_valid_claim(),
                        "claim": 7,
                    }
                ],
            },
            "$.claims[0].claim",
            "type",
            1,
        ),
        (
            {
                **_valid_output(),
                "claims": [
                    {
                        **_valid_claim(),
                        "forbidden_nested": "must not pass",
                    }
                ],
            },
            "$.claims[0]",
            "additionalProperties",
            1,
        ),
        (
            {
                **_valid_output(),
                "unknowns": "not-an-array",
            },
            "$.unknowns",
            "type",
            1,
        ),
    ],
)
def test_schema_invalid_admitted_outputs_never_confirm(
    structured_output: dict[str, Any],
    error_path: str,
    validator: str,
    error_count: int,
) -> None:
    result = AdmittedRetrievalResult(structured_output=structured_output)

    interpreted = interpret_person_research_run(_request(), result)

    assert not interpreted.is_confirmation
    assert interpreted.identity_status is None
    assert interpreted.identity_anchors_used == ()
    assert interpreted.boundary_error == (
        "structured_output failed Draft 2020-12 validation: "
        f"{error_count} error(s); first={error_path} ({validator})"
    )
    union = union_person_research_runs((interpreted,))
    assert not union.is_confirmed
    assert union.individual_results == (result,)


def test_post_admission_missing_section_fails_closed() -> None:
    complete = _valid_output()
    admitted_remainder = {key: value for key, value in complete.items() if key != "claims"}
    result = AdmittedRetrievalResult(structured_output=admitted_remainder)

    interpreted = interpret_person_research_run(_request(), result)

    assert not interpreted.is_confirmation
    assert interpreted.boundary_error == (
        "structured_output failed Draft 2020-12 validation: 1 error(s); first=$ (required)"
    )


def test_post_admission_missing_nested_claim_field_fails_closed() -> None:
    admitted_claim = _valid_claim()
    del admitted_claim["source_date"]
    output = {
        **_valid_output(),
        "claims": [admitted_claim],
    }
    result = AdmittedRetrievalResult(structured_output=output)

    interpreted = interpret_person_research_run(_request(), result)

    assert not interpreted.is_confirmation
    assert interpreted.boundary_error == (
        "structured_output failed Draft 2020-12 validation: "
        "1 error(s); first=$.claims[0] (required)"
    )


def test_mutated_request_schema_fails_the_fresh_checksum_boundary() -> None:
    request = _request()
    assert request.output_schema is not None
    request.output_schema["additionalProperties"] = True

    interpreted = interpret_person_research_run(request, _result())

    assert not interpreted.is_confirmation
    assert interpreted.boundary_error is not None
    assert "not the pinned person-research" in interpreted.boundary_error


def test_nonserializable_mutated_request_schema_fails_closed_without_raising() -> None:
    request = _request()
    assert request.output_schema is not None
    request.output_schema["cycle"] = request.output_schema

    interpreted = interpret_person_research_run(request, _result())

    assert not interpreted.is_confirmation
    assert interpreted.boundary_error is not None
    assert "not the pinned person-research" in interpreted.boundary_error


@pytest.mark.parametrize(
    ("result", "expected_status", "error_fragment"),
    [
        (AdmittedRetrievalResult(), None, "structured_output"),
        (
            AdmittedRetrievalResult(structured_output={"identity_anchors_used": []}),
            None,
            "Draft 2020-12",
        ),
        (_result("confirmed"), None, "Draft 2020-12"),
        (_result(" CONFIRMED "), None, "Draft 2020-12"),
        (_result("CONFIRMED", anchors="name+employer"), None, "Draft 2020-12"),
        (
            _result("CONFIRMED", anchors=("name+employer",)),
            IdentityStatus.CONFIRMED,
            "at least two",
        ),
        (
            _result("CONFIRMED", anchors=("name+employer", " name+employer ")),
            IdentityStatus.CONFIRMED,
            "at least two",
        ),
    ],
)
def test_empty_and_malformed_boundaries_fail_closed_without_raising(
    result: AdmittedRetrievalResult,
    expected_status: IdentityStatus | None,
    error_fragment: str,
) -> None:
    interpreted = interpret_person_research_run(_request(), result)

    assert not interpreted.is_confirmation
    assert interpreted.identity_status is expected_status
    assert interpreted.boundary_error is not None
    assert error_fragment in interpreted.boundary_error
    assert union_person_research_runs((interpreted,)).individual_results == (result,)


def test_empty_union_is_stable_and_unconfirmed() -> None:
    first = union_person_research_runs(())
    second = union_person_research_runs(iter(()))

    assert first == second
    assert not first.is_confirmed
    assert first.runs == first.confirmations == ()
    assert first.individual_results == first.sources == first.findings == ()
    assert first.identity_anchors_used == ()


def test_union_accepts_independent_repeat_keys_and_preserves_exact_requests() -> None:
    first_request = _request(1)
    second_request = _request(2)
    first = interpret_person_research_run(first_request, _result())
    second = interpret_person_research_run(second_request, _result())

    union = union_person_research_runs((first, second))

    assert union.is_confirmed
    assert union.runs[0].request is first_request
    assert union.runs[1].request is second_request
    assert first_request.idempotency_key != second_request.idempotency_key


@pytest.mark.parametrize(
    ("field", "changed"),
    [
        ("objective", "research a different person"),
        ("queries", ("different subject background",)),
        ("output_schema", {"type": "object"}),
        ("source_policy", SourcePolicy(after_date=date(2026, 1, 1))),
        ("tier", RetrievalTier.deep),
        ("deadline", datetime(2026, 9, 2, tzinfo=UTC)),
    ],
)
def test_union_rejects_changed_sealed_request_semantics(field: str, changed: object) -> None:
    first_request = _request(1)
    second_request = _request(2).model_copy(update={field: changed}, deep=True)
    first = interpret_person_research_run(first_request, _result())
    second = interpret_person_research_run(second_request, _result())

    with pytest.raises(ValueError, match="same sealed request semantics"):
        union_person_research_runs((first, second))


def test_union_refuses_cross_subject_requests_even_with_the_same_operation_key() -> None:
    first_request = _request(1)
    other_subject = build_person_research_request(
        ResearchSeed(
            name="Grace South",
            spouse_name=None,
            municipality="Brackett, NY",
            age_band="50s",
            occupation_hint="Southstar Systems founder",
            disambiguators=(Disambiguator.employer_hint,),
        ),
        repeat_ordinal=2,
    ).model_copy(update={"idempotency_key": first_request.idempotency_key})
    first = interpret_person_research_run(first_request, _result())
    second = interpret_person_research_run(other_subject, _result())

    with pytest.raises(ValueError, match="same sealed request semantics"):
        union_person_research_runs((first, second))


def test_identity_anchor_and_evidence_order_are_first_seen_and_repeatable() -> None:
    request = _request()
    source_b = _source("https://example.com/b")
    source_a = _source("https://example.com/a")
    first = interpret_person_research_run(
        request,
        _result(
            anchors=("second", "first"),
            sources=(source_b,),
            findings=(_finding("claims[1]", "B", source_a),),
        ),
    )
    second = interpret_person_research_run(
        request,
        _result(
            anchors=("first", "third"),
            sources=(source_a,),
            findings=(_finding("claims[0]", "A", source_b),),
        ),
    )

    one = union_person_research_runs((first, second))
    two = union_person_research_runs((first, second))

    assert one == two
    assert one.identity_anchors_used == ("second", "first", "third")
    assert [source.url for source in one.sources] == [
        "https://example.com/b",
        "https://example.com/a",
    ]
    assert [finding.field_path for finding in one.findings] == ["claims[1]", "claims[0]"]


def test_r2_static_dependency_boundary_excludes_retrieval_implementation() -> None:
    for path in _SOURCE_ROOT.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        imports: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module)
        assert not any(
            name == "mip_retrieval" or name.startswith("mip_retrieval.") for name in imports
        )


def test_programmer_type_errors_are_not_silently_treated_as_provider_boundaries() -> None:
    request = _request()
    result = _result()
    with pytest.raises(TypeError, match="RetrievalRequest"):
        interpret_person_research_run(object(), result)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="AdmittedRetrievalResult"):
        interpret_person_research_run(request, object())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="PersonResearchRunInterpretation"):
        union_person_research_runs((object(),))  # type: ignore[arg-type]
