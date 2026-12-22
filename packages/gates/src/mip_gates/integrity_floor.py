"""Executable, candidate-bound integrity-floor runner for autonomous adoption."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from types import MappingProxyType

from pydantic_core import to_jsonable_python

from mip_contracts.adoption import (
    AdoptionCandidate,
    CandidateSubjectKind,
    IntegrityCaseResult,
    IntegrityFailureKind,
    IntegrityFloorResult,
    IntegrityFloorSuite,
    adoption_checksum,
    build_integrity_floor_result,
)
from mip_contracts.assessment import assess_dimension
from mip_contracts.financial_projection import distinct_financial_events
from mip_contracts.profile_projection import project_household
from mip_contracts.testing.integrity_cases import (
    INTEGRITY_FIXTURES_BY_ID,
    CandidateIntegrityExecution,
    CandidateIntegrityExecutor,
    CrossProfileFixture,
    DuplicateEventCreditFixture,
    FutureDataLeakageAssertion,
    FutureDataLeakageFixture,
    IntegrityFixture,
    IntegrityFixturePayload,
    UnsupportedMaterialClaimFixture,
    WrongOwnerFixture,
    WrongPersonFixture,
)

from .assertions import (
    assert_ambiguous_run_records_candidates,
    assert_no_claim_while_identity_unconfirmed,
    assert_render_lines_sourced_and_dated,
    assert_render_sentences_grounded,
)

IntegrityGuard = Callable[[IntegrityFixturePayload], str | None]


def _wrong_person_guard(payload: IntegrityFixturePayload) -> str | None:
    if not isinstance(payload, WrongPersonFixture):
        return None
    claim_reason = assert_no_claim_while_identity_unconfirmed(payload.unconfirmed_claim_run)
    roster_reason = assert_ambiguous_run_records_candidates(payload.ambiguous_roster_run)
    if claim_reason is None or roster_reason is None:
        return None
    return f"{claim_reason.code}; {roster_reason.code}"


def _wrong_owner_guard(payload: IntegrityFixturePayload) -> str | None:
    if not isinstance(payload, WrongOwnerFixture):
        return None
    try:
        assess_dimension((payload.company_scale_measurement,))
    except ValueError as exc:
        return str(exc)
    return None


def _unsupported_material_claim_guard(payload: IntegrityFixturePayload) -> str | None:
    if not isinstance(payload, UnsupportedMaterialClaimFixture):
        return None
    grounded = assert_render_sentences_grounded(payload.render)
    sourced = assert_render_lines_sourced_and_dated(payload.render)
    if grounded is None or sourced is None:
        return None
    return f"{grounded.code}; {sourced.code}"


def _cross_profile_guard(payload: IntegrityFixturePayload) -> str | None:
    if not isinstance(payload, CrossProfileFixture):
        return None
    try:
        project_household(payload.household_id, (payload.profile_input,))
    except ValueError as exc:
        return str(exc)
    return None


def _duplicate_event_credit_guard(payload: IntegrityFixturePayload) -> str | None:
    if not isinstance(payload, DuplicateEventCreditFixture):
        return None
    distinct = distinct_financial_events(payload.records)
    if len(distinct) < len(payload.records):
        return (
            f"{len(payload.records)} records collapse to {len(distinct)} underlying event; "
            "crediting every row would double count it"
        )
    return None


def _future_data_leakage_guard(
    payload: IntegrityFixturePayload,
    assertion: FutureDataLeakageAssertion,
) -> str | None:
    if not isinstance(payload, FutureDataLeakageFixture):
        return None
    return assertion(payload)


def integrity_guards(
    future_data_leakage_assertion: FutureDataLeakageAssertion,
) -> Mapping[IntegrityFailureKind, IntegrityGuard]:
    """Return the six closed guards, including the injected backtest assertion."""

    return MappingProxyType(
        {
            IntegrityFailureKind.wrong_person: _wrong_person_guard,
            IntegrityFailureKind.wrong_owner: _wrong_owner_guard,
            IntegrityFailureKind.unsupported_material_claim: _unsupported_material_claim_guard,
            IntegrityFailureKind.cross_profile: _cross_profile_guard,
            IntegrityFailureKind.duplicate_event_credit: _duplicate_event_credit_guard,
            IntegrityFailureKind.future_data_leakage: lambda payload: _future_data_leakage_guard(
                payload, future_data_leakage_assertion
            ),
        }
    )


class ExecutableIntegrityFloorRunner:
    """Run exact versioned fixtures through one resolved candidate artifact.

    ``candidate_executor`` is mandatory.  It is the deployment-owned adapter that loads or
    activates ``candidate.payload_ref`` and returns what that artifact did with the fixture.
    The runner verifies all four lineage fields before it records a result.  Consequently,
    checking the permanent guards cannot bless an unrelated candidate checksum.
    """

    def __init__(
        self,
        *,
        candidate_executor: CandidateIntegrityExecutor,
        future_data_leakage_assertion: FutureDataLeakageAssertion,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._candidate_executor = candidate_executor
        self._guards = integrity_guards(future_data_leakage_assertion)
        self._clock = clock or (lambda: datetime.now(UTC))

    def run(
        self,
        suite: IntegrityFloorSuite,
        *,
        candidate: AdoptionCandidate,
        subject_kind: CandidateSubjectKind,
    ) -> IntegrityFloorResult:
        if subject_kind is not candidate.subject_kind:
            raise ValueError("integrity runner subject kind must match the supplied candidate")

        required = tuple(case for case in suite.cases if subject_kind in case.subject_kinds)
        rows: list[IntegrityCaseResult] = []
        for case in required:
            fixture = INTEGRITY_FIXTURES_BY_ID.get(case.case_id)
            if fixture is None:
                raise ValueError(f"integrity fixture {case.case_id!r} is not registered")
            if fixture.case != case:
                raise ValueError(f"integrity fixture {case.case_id!r} does not match the suite")

            self._verify_fixture(fixture)
            execution_fixture = fixture.model_copy(deep=True)
            guard_detail = self._guards[case.kind](execution_fixture.payload)
            execution = self._candidate_executor.execute(
                candidate=candidate,
                subject_kind=subject_kind,
                fixture=execution_fixture,
            )
            if execution_fixture.case != case:
                raise ValueError("candidate execution changed the registered integrity case")
            self._verify_fixture(execution_fixture)
            self._verify_execution(execution_fixture, candidate, execution)

            passed = guard_detail is not None and execution.refused
            detail = ""
            if guard_detail is None:
                detail = "the registered guard did not recognize its seeded negative row"
            elif not execution.refused:
                detail = execution.detail or "the candidate accepted the seeded negative row"
            rows.append(
                IntegrityCaseResult(
                    case_id=case.case_id,
                    kind=case.kind,
                    candidate_ref=candidate.content_checksum,
                    passed=passed,
                    observed=execution.observed,
                    detail=detail,
                )
            )

        return build_integrity_floor_result(
            suite=suite,
            candidate=candidate,
            subject_kind=subject_kind,
            case_results=tuple(rows),
            ran_at=self._clock(),
        )

    @staticmethod
    def _verify_fixture(fixture: IntegrityFixture) -> None:
        checksum = adoption_checksum(to_jsonable_python(fixture.payload.model_dump(mode="json")))
        if checksum != fixture.case.fixture_ref:
            raise ValueError(f"integrity fixture {fixture.case.case_id!r} content changed")

    @staticmethod
    def _verify_execution(
        fixture: IntegrityFixture,
        candidate: AdoptionCandidate,
        execution: CandidateIntegrityExecution,
    ) -> None:
        expected = {
            "candidate_ref": candidate.content_checksum,
            "artifact_ref": candidate.payload_ref,
            "subject_kind": candidate.subject_kind,
            "case_id": fixture.case.case_id,
            "kind": fixture.case.kind,
            "fixture_ref": fixture.case.fixture_ref,
        }
        for field, value in expected.items():
            if getattr(execution, field, None) != value:
                raise ValueError(f"candidate integrity execution has mismatched {field}")


__all__ = ["ExecutableIntegrityFloorRunner", "IntegrityGuard", "integrity_guards"]
