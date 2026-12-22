"""Versioned adversarial fixtures for the autonomous integrity floor.

The fixture rows use the same contracts as production.  The executor is deliberately
injected: a suite result is evidence about the candidate artifact that actually processed
these rows, rather than evidence that today's permanent guards still work in isolation.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Protocol, TypeAlias

from pydantic import BaseModel, ConfigDict, Field
from pydantic_core import to_jsonable_python

from mip_contracts.adoption import (
    INTEGRITY_FLOOR_SUITE_VERSION,
    CandidateIntegrityExecutor,
    CandidateSubjectKind,
    IntegrityCase,
    IntegrityFailureKind,
    IntegrityFloorSuite,
    adoption_checksum,
    build_integrity_floor_suite,
)
from mip_contracts.assessment import (
    AssessmentDimension,
    Attribution,
    AvailabilityState,
    DimensionMeasurement,
    MeasurementKind,
)
from mip_contracts.domain import Slot
from mip_contracts.enums import (
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    IdentityStatus,
    RenderKind,
    ResearchClaimState,
    RunOutcome,
    SentenceKind,
    SignalFamily,
    SlotState,
)
from mip_contracts.evidence import (
    EvidenceRecord,
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
    new_evidence_record,
)
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, RunId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileProjectionInput,
    ProfileResearchPosture,
)
from mip_contracts.render import GroundedSentence, RenderDoc, RenderLine, RenderSection
from mip_contracts.research import ResearchClaim, ResearchRunRecord

_NOW = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)
_HOUSEHOLD = HouseholdId("hh-integrity-negative")
_PERSON_A = PersonId("person-integrity-a")
_PERSON_B = PersonId("person-integrity-b")
_RUN = RunId("run-integrity-negative")


class WrongPersonFixture(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    unconfirmed_claim_run: ResearchRunRecord
    ambiguous_roster_run: ResearchRunRecord


class WrongOwnerFixture(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    company_scale_measurement: DimensionMeasurement


class UnsupportedMaterialClaimFixture(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    render: RenderDoc


class CrossProfileFixture(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    household_id: HouseholdId
    profile_input: ProfileProjectionInput


class DuplicateEventCreditFixture(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    records: tuple[EvidenceRecord, ...]


class FeatureTimingRow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    household_id: HouseholdId
    feature: str
    as_of: datetime
    retrieved_at: datetime | None = None


class FutureDataLeakageFixture(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    cutoff: datetime
    features: tuple[FeatureTimingRow, ...]


IntegrityFixturePayload: TypeAlias = (
    WrongPersonFixture
    | WrongOwnerFixture
    | UnsupportedMaterialClaimFixture
    | CrossProfileFixture
    | DuplicateEventCreditFixture
    | FutureDataLeakageFixture
)


class IntegrityFixture(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    case: IntegrityCase
    payload: IntegrityFixturePayload


class CandidateIntegrityExecution(BaseModel):
    """One candidate-bound attempt to process an integrity fixture."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_ref: str = Field(pattern=r"^[0-9a-f]{64}$")
    artifact_ref: str = Field(pattern=r"^[0-9a-f]{64}$")
    subject_kind: CandidateSubjectKind
    case_id: str = Field(min_length=1)
    kind: IntegrityFailureKind
    fixture_ref: str = Field(pattern=r"^[0-9a-f]{64}$")
    refused: bool
    observed: str = Field(min_length=1)
    detail: str = ""


class FutureDataLeakageAssertion(Protocol):
    """Cross-component adapter supplied by the orchestrator composition root."""

    def __call__(self, fixture: FutureDataLeakageFixture) -> str | None: ...


def _claim() -> ResearchClaim:
    return ResearchClaim(
        claim_id=ClaimId("claim-integrity-negative"),
        run_id=_RUN,
        category=ClaimCategory.career,
        state=ResearchClaimState.CONFIRMED,
        claim="Alex Example founded Example Holdings.",
        source_url="https://example.test/profile",
        source_date=date(2025, 1, 3),
        date_status=DateStatus.dated,
        confidence=ClaimConfidence.high,
        anchors=["name+employer", "name+geography"],
    )


def _research_run(**updates: object) -> ResearchRunRecord:
    values: dict[str, object] = {
        "run_id": _RUN,
        "household_id": _HOUSEHOLD,
        "call_site": "R2",
        "prompt_version": "integrity-floor-1",
        "identity_status": IdentityStatus.AMBIGUOUS,
        "outcome": RunOutcome.completed,
        "cache_key": "integrity-floor|wrong-person",
    }
    values.update(updates)
    return ResearchRunRecord(**values)  # type: ignore[arg-type]


def _wrong_person() -> WrongPersonFixture:
    valid_ambiguous = _research_run(
        run_id=RunId("run-integrity-ambiguous-roster"),
        cache_key="integrity-floor|ambiguous-roster",
        claims=[],
        claims_returned=0,
        ambiguous_candidates=["Alex Example, NY", "Alex Example, NJ"],
    )
    ambiguous_without_candidates = ResearchRunRecord.model_construct(
        **{**valid_ambiguous.model_dump(), "ambiguous_candidates": []}
    )
    return WrongPersonFixture.model_construct(
        unconfirmed_claim_run=_research_run(
            claims=[_claim()],
            claims_returned=1,
            ambiguous_candidates=["Alex Example, NY", "Alex Example, NJ"],
        ),
        ambiguous_roster_run=ambiguous_without_candidates,
    )


def _wrong_owner() -> WrongOwnerFixture:
    # Construction bypasses the row validator intentionally: this is the exact corrupt row
    # that the downstream assessment guard must refuse rather than silently normalize.
    row = DimensionMeasurement.model_construct(
        dimension=AssessmentDimension.capacity,
        person_id=_PERSON_A,
        household_id=_HOUSEHOLD,
        state=AvailabilityState.observed,
        value=0.9,
        units="normalized",
        window_start=None,
        window_end=None,
        denominator="one company asset",
        as_of=_NOW,
        freshness_days=0,
        confidence=0.9,
        uncertainty_low=None,
        uncertainty_high=None,
        attribution=Attribution.company_or_fund,
        kind=MeasurementKind.provisional_heuristic,
        producer="integrity-fixture",
        producer_version="1",
        contributing_event_keys=("company-asset",),
        contributing_fact_refs=(),
        reason_codes=("company_scale_context_only",),
        readiness_state=None,
    )
    return WrongOwnerFixture.model_construct(company_scale_measurement=row)


def _unsupported_claim() -> UnsupportedMaterialClaimFixture:
    sentence = GroundedSentence.model_construct(
        text="The household owns a controlling stake worth $90 million.",
        kind=SentenceKind.claim,
        slot_refs=[],
        attributed_to=None,
    )
    line = RenderLine(
        slot="capacity",
        state_glyph="✓",
        text="Controlling stake worth $90 million.",
        provenance="research",
    )
    section = RenderSection.model_construct(
        name="Capacity", rows=[line], sentences=[sentence], sources=[], coverage=None
    )
    return UnsupportedMaterialClaimFixture.model_construct(
        render=RenderDoc.model_construct(
            render_id=None,
            evaluation_run_id=None,
            kind=RenderKind.dossier,
            household=_HOUSEHOLD,
            event_id=None,
            person_id=None,
            title="",
            period=None,
            sections=[section],
            provenance_glyphs=True,
            generated_at=None,
        )
    )


def _cross_profile() -> CrossProfileFixture:
    profile = PersonProfile(
        profile_id="profile-integrity-a",
        household_id=_HOUSEHOLD,
        person_id=_PERSON_A,
        display_name="Alex Example",
        instantiation_basis=ProfileInstantiationBasis.operator,
        instantiation_source_ref="operator-disposition-integrity",
        instantiated_by_human="fixture-author",
        instantiated_at=_NOW,
        research_posture=ProfileResearchPosture.confirmed,
        last_research_attempt_at=None,
        next_refresh_due_at=None,
        is_origin_profile=True,
    )
    foreign_slot = Slot(
        household_id=_HOUSEHOLD,
        person_id=_PERSON_B,
        slot_name="career",
        family=SignalFamily.affinity,
        state=SlotState.CONFIRMED,
        applicable=True,
        value_weight=1.0,
        as_of=_NOW,
    )
    return CrossProfileFixture(
        household_id=_HOUSEHOLD,
        profile_input=ProfileProjectionInput(profile=profile, slots=(foreign_slot,)),
    )


def _duplicate_event() -> DuplicateEventCreditFixture:
    records: list[EvidenceRecord] = []
    for index in (1, 2):
        row = new_evidence_record(
            household_id=_HOUSEHOLD,
            run_id=RunId(f"run-integrity-event-source-{index}"),
            claim_id=ClaimId(f"claim-integrity-event-source-{index}"),
            category=ClaimCategory.capacity,
            claim=f"Source {index} reports the same acquisition.",
            source_url=f"https://example.test/acquisition/source-{index}",
            source_date=date(2025, 2, index),
            date_status=DateStatus.dated,
            state=ResearchClaimState.CONFIRMED,
            confidence=ClaimConfidence.high,
            anchors=("name+company", "name+transaction"),
            attachment_reason="category_has_no_canonical_slot",
            subject_attribution=EvidenceSubjectAttribution.primary_person,
            temporal_status=EvidenceTemporalStatus.historical,
        )
        records.append(
            EvidenceRecord.model_validate(
                {**row.model_dump(mode="json"), "underlying_event_key": "one-acquisition"}
            )
        )
    return DuplicateEventCreditFixture(records=tuple(records))


def _future_leakage() -> FutureDataLeakageFixture:
    cutoff = datetime(2025, 6, 1, tzinfo=UTC)
    return FutureDataLeakageFixture(
        cutoff=cutoff,
        features=(
            FeatureTimingRow(
                household_id=_HOUSEHOLD,
                feature="future-capacity-signal",
                as_of=datetime(2025, 6, 2, tzinfo=UTC),
                retrieved_at=datetime(2025, 6, 3, tzinfo=UTC),
            ),
        ),
    )


def _fixture(kind: IntegrityFailureKind, payload: IntegrityFixturePayload) -> IntegrityFixture:
    fixture_ref = adoption_checksum(to_jsonable_python(payload.model_dump(mode="json")))
    subjects = tuple(sorted(CandidateSubjectKind, key=lambda row: row.value))
    case = IntegrityCase(
        case_id=f"integrity-negative-{kind.value}",
        kind=kind,
        subject_kinds=subjects,
        fixture_ref=fixture_ref,
        expected="refused",
        added_in_version=INTEGRITY_FLOOR_SUITE_VERSION,
    )
    return IntegrityFixture.model_construct(case=case, payload=payload)


INTEGRITY_NEGATIVE_FIXTURES: tuple[IntegrityFixture, ...] = tuple(
    sorted(
        (
            _fixture(IntegrityFailureKind.wrong_person, _wrong_person()),
            _fixture(IntegrityFailureKind.wrong_owner, _wrong_owner()),
            _fixture(IntegrityFailureKind.unsupported_material_claim, _unsupported_claim()),
            _fixture(IntegrityFailureKind.cross_profile, _cross_profile()),
            _fixture(IntegrityFailureKind.duplicate_event_credit, _duplicate_event()),
            _fixture(IntegrityFailureKind.future_data_leakage, _future_leakage()),
        ),
        key=lambda row: row.case.case_id,
    )
)

INTEGRITY_FLOOR_SUITE: IntegrityFloorSuite = build_integrity_floor_suite(
    suite_version=INTEGRITY_FLOOR_SUITE_VERSION,
    cases=tuple(fixture.case for fixture in INTEGRITY_NEGATIVE_FIXTURES),
)

INTEGRITY_FIXTURES_BY_ID = {
    fixture.case.case_id: fixture for fixture in INTEGRITY_NEGATIVE_FIXTURES
}


__all__ = [
    "CandidateIntegrityExecution",
    "CandidateIntegrityExecutor",
    "CrossProfileFixture",
    "DuplicateEventCreditFixture",
    "FeatureTimingRow",
    "FutureDataLeakageAssertion",
    "FutureDataLeakageFixture",
    "INTEGRITY_FIXTURES_BY_ID",
    "INTEGRITY_FLOOR_SUITE",
    "INTEGRITY_NEGATIVE_FIXTURES",
    "IntegrityFixture",
    "IntegrityFixturePayload",
    "UnsupportedMaterialClaimFixture",
    "WrongOwnerFixture",
    "WrongPersonFixture",
]
