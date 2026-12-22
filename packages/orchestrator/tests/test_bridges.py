"""The composition bridges (:mod:`mip_orchestrator.bridges`).

These tests reach ``assembler``, ``gates`` and ``delivery`` the way the CLI does — by
config-named entry point — so they are the seam tests for step 8's wiring of steps 4, 6
and 7.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import fixture_gates
import pytest

from mip_contracts.config import AppConfig
from mip_contracts.connectors import Found
from mip_contracts.domain import NewFact, Person, ReasonCode, ScoreRow
from mip_contracts.enums import (
    AgeLabel,
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    DevelopmentClass,
    EventKind,
    IdentityStatus,
    OutcomeKind,
    PersonKind,
    Quadrant,
    RenderStatus,
    ResearchClaimState,
    ResolvedBy,
    ReviewState,
    RunOutcome,
    Sensitivity,
    SlotState,
    SourceKind,
    StageStatus,
    TaskKind,
    Tier,
    TimeBasis,
    TTLClass,
)
from mip_contracts.ids import (
    ClaimId,
    DeedId,
    EventId,
    FactId,
    HouseholdId,
    Money,
    PersonId,
    ProfileId,
    RunId,
)
from mip_contracts.ingest import DateRange
from mip_contracts.outcomes import OutcomeEvent
from mip_contracts.person_profile import (
    HouseholdProjection,
    PersonProfile,
    ProfileContribution,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
)
from mip_contracts.research import ResearchClaim, ResearchRunRecord
from mip_contracts.stages import StageConfig, StageContext
from mip_contracts.testing import (
    GOLDEN_RESEARCH_RUNS,
    GOLDEN_SNAPSHOTS,
    FakeLLMService,
    InMemoryStore,
)
from mip_contracts.watch import WatchEvent
from mip_enrichment.registry import RegisteredConnector
from mip_enrichment.service import EnrichmentPass
from mip_orchestrator.bridges import (
    SETTING_CONFIG,
    SETTING_CONNECTORS,
    SETTING_NOTE_QUALIFICATION_PROJECTOR,
    SETTING_OUT_DIR,
    SETTING_STORE,
    build_digest_inputs,
    dossier_stage,
    identity_status_of,
    latest_score,
    make_result_sink,
    render_dossier,
    research_runs_for,
)
from mip_research.mapper import apply_plan_to_claims, plan_mapping

GOLDEN = "researched_thin"


@pytest.fixture(autouse=True)
def passing_gate() -> None:
    fixture_gates.set_verdict(passed=True)


@pytest.fixture
def store() -> InMemoryStore:
    store = InMemoryStore()
    snapshot = GOLDEN_SNAPSHOTS[GOLDEN]
    store.seed_from_snapshot(snapshot)
    store.persist(GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record)
    return store


def context(store: InMemoryStore, out_dir: Path, **settings: object) -> StageContext:
    snapshot = GOLDEN_SNAPSHOTS[GOLDEN]
    return StageContext(
        record=snapshot,
        stage="dossier",
        budget=None,
        config=StageConfig(
            name="dossier",
            settings={
                SETTING_STORE: store,
                SETTING_OUT_DIR: out_dir,
                SETTING_CONFIG: AppConfig(),
                "gates_entrypoint": "fixture_gates:ScriptedGates",
                **settings,
            },
        ),
    )


def _seed_in_motion_household(store: InMemoryStore, suffix: str) -> tuple[HouseholdId, PersonId]:
    base = GOLDEN_SNAPSHOTS["fresh_seed"]
    household = HouseholdId(f"hh-in-motion-{suffix}")
    person = PersonId(f"person-in-motion-{suffix}")
    snapshot = base.model_copy(
        update={
            "household_id": household,
            "label": f"In Motion {suffix.title()}",
            "people": [
                row.model_copy(update={"household_id": household, "person_id": person})
                for row in base.people
            ],
            "slots": [row.model_copy(update={"household_id": household}) for row in base.slots],
            "facts": [],
            "entry": None,
        }
    )
    store.seed_from_snapshot(snapshot)
    return household, person


def _record_confirmed_fact(
    store: InMemoryStore,
    household: HouseholdId,
    category: str,
    source_date: date,
) -> None:
    fact_id = store.append(
        NewFact(
            household_id=household,
            category=category,
            body={"value": "confirmed test evidence"},
            source_kind=SourceKind.club_export,
            source_date=source_date,
            confidence=0.9,
            created_by="test:in-motion",
        )
    )
    store.resolve(household, category, SlotState.CONFIRMED, fact_id, ResolvedBy.deterministic)


def _record_outcome(
    store: InMemoryStore,
    household: HouseholdId,
    kind: OutcomeKind,
    observed_at: datetime,
) -> None:
    store.record_outcome(
        OutcomeEvent(
            household=household,
            kind=kind,
            observed_at=observed_at,
            crm_ref=f"crm-{household}-{kind.value}",
        )
    )


# --------------------------------------------------------------------------------------
# Reading what contracts froze no reader for
# --------------------------------------------------------------------------------------


def test_the_latest_score_is_read_whichever_store_is_underneath(store: InMemoryStore) -> None:
    household = GOLDEN_SNAPSHOTS[GOLDEN].household_id
    assert latest_score(store, household) is None
    for version in ("v1", "v2"):
        store.record_score(
            ScoreRow(
                household_id=household,
                fit=1.0,
                evidence_strength=1.0,
                completeness=0.1,
                quadrant=Quadrant.unknown,
                tier=Tier.watch,
                model_version=version,
            )
        )
    assert latest_score(store, household).model_version == "v2"


def test_a_store_with_its_own_score_reader_is_preferred(store: InMemoryStore) -> None:
    """The named seam: the Postgres store exposes ``scores_for``."""

    class StoreWithReader(InMemoryStore):
        asked = False

        def scores_for(self, household):  # noqa: ANN001, ANN201 - duck-typed on purpose
            self.asked = True
            return []

    reader = StoreWithReader()
    assert latest_score(reader, "hh-1") is None
    assert reader.asked is True


def test_the_household_research_runs_are_found_by_last_run_id(store: InMemoryStore) -> None:
    snapshot = GOLDEN_SNAPSHOTS[GOLDEN]
    runs = research_runs_for(store, snapshot.household_id, snapshot)
    assert len(runs) == 1
    assert runs[0].run_id == snapshot.research.last_run_id


def test_co_primary_dossier_reads_each_profiles_own_deep_run() -> None:
    household = HouseholdId("hh-profiled-dossier-runs")
    alice, bob = PersonId("profile-run-alice"), PersonId("profile-run-bob")
    store = InMemoryStore()
    store.create_household(
        household,
        "Profiled dossier runs",
        people=[
            Person(
                person_id=alice,
                household_id=household,
                full_name="Alice",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=bob,
                household_id=household,
                full_name="Bob",
                kind=PersonKind.household_member,
            ),
        ],
    )
    now = datetime(2026, 8, 14, tzinfo=UTC)
    profiles = tuple(
        store.instantiate_profile(
            PersonProfile(
                profile_id=ProfileId(f"profile-{person}"),
                household_id=household,
                person_id=person,
                display_name=name,
                instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
                instantiation_source_ref=f"patron_crm:{person}",
                instantiated_at=now,
            )
        )
        for person, name in ((alice, "Alice"), (bob, "Bob"))
    )
    for profile, identity in zip(
        profiles, (IdentityStatus.CONFIRMED, IdentityStatus.AMBIGUOUS), strict=True
    ):
        store.persist(
            ResearchRunRecord(
                run_id=RunId(f"run-{profile.person_id}"),
                household_id=household,
                profile_id=profile.profile_id,
                person_id=profile.person_id,
                call_site=CallSite.R2,
                prompt_version="test",
                identity_status=identity,
                ambiguous_candidates=["same name"] if identity is IdentityStatus.AMBIGUOUS else [],
                outcome=RunOutcome.completed,
                review_state=ReviewState.passed,
                cache_key=f"{profile.profile_id}|R2|test",
                completed_at=now,
            )
        )

    runs = research_runs_for(store, household, store.snapshot(household))

    assert [(run.profile_id, run.identity_status) for run in runs] == [
        (profiles[0].profile_id, IdentityStatus.CONFIRMED),
        (profiles[1].profile_id, IdentityStatus.AMBIGUOUS),
    ]


def test_digest_inputs_carry_the_household_projection_and_named_contributions() -> None:
    household = HouseholdId("hh-profiled-digest")
    alice, bob = PersonId("digest-alice"), PersonId("digest-bob")
    now = datetime(2026, 8, 14, tzinfo=UTC)
    store = InMemoryStore()
    store.create_household(
        household,
        "Profiled digest",
        people=[
            Person(
                person_id=alice,
                household_id=household,
                full_name="Alice",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=bob,
                household_id=household,
                full_name="Bob",
                kind=PersonKind.household_member,
            ),
        ],
    )
    profiles = tuple(
        store.instantiate_profile(
            PersonProfile(
                profile_id=ProfileId(f"profile-{person}"),
                household_id=household,
                person_id=person,
                display_name=name,
                instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
                instantiation_source_ref=f"patron_crm:{person}",
                instantiated_at=now,
            )
        )
        for person, name in ((alice, "Alice"), (bob, "Bob"))
    )
    projection = HouseholdProjection(
        household_id=household,
        profiles=tuple(
            ProfileContribution(
                person_id=profile.person_id,
                display_name=profile.display_name,
                driving_slots=("capacity_band",) if profile.person_id == alice else (),
                completeness=0.9 if profile.person_id == alice else 0.0,
                research_posture=ProfileResearchPosture.confirmed,
            )
            for profile in profiles
        ),
        completeness=0.9,
    )
    store.append_household_projection(projection, computed_at=now)
    store.record_score(
        ScoreRow(
            household_id=household,
            fit=70,
            evidence_strength=70,
            completeness=0.1,
            quadrant=Quadrant.strong,
            tier=Tier.B,
            model_version="test",
        )
    )

    inputs = build_digest_inputs(
        store,
        AppConfig(),
        period=DateRange(start=date(2026, 8, 10), end=date(2026, 8, 16)),
    )

    assert inputs.net_new[0].household_completeness == 0.9
    assert tuple(row.person_id for row in inputs.net_new[0].profile_contributions) == (alice, bob)


def test_build_digest_inputs_populates_why_surfaced_end_to_end(
    store: InMemoryStore,
) -> None:
    """Production path: digest built through build_digest_inputs carries reason lines."""
    from mip_assembler.digest import assemble_digest
    from mip_assembler.markdown import render_markdown
    from mip_contracts.testing import GOLDEN_SNAPSHOTS

    snapshot = GOLDEN_SNAPSHOTS["fresh_seed"]
    store.seed_from_snapshot(snapshot)
    household = snapshot.household_id
    store.record_score(
        ScoreRow(
            household_id=household,
            fit=85.0,
            evidence_strength=80.0,
            completeness=0.65,
            quadrant=Quadrant.strong,
            tier=Tier.A,
            model_version="test",
            reason_codes=[
                ReasonCode(code="capacity_confirmed", phrase="Capacity signal confirmed"),
                ReasonCode(
                    code="second_home_derived", phrase="Second-home ownership signal confirmed"
                ),
            ],
        )
    )

    period = DateRange(start=date(2026, 8, 10), end=date(2026, 8, 16))
    inputs = build_digest_inputs(store, AppConfig(), period=period)

    assert len(inputs.net_new) == 1
    assert inputs.net_new[0].why_surfaced == [
        "Capacity signal confirmed",
        "Second-home ownership signal confirmed",
    ]

    doc = assemble_digest(period, inputs=inputs, store=store, config=AppConfig())
    md = render_markdown(doc)

    assert "Capacity signal confirmed; Second-home ownership signal confirmed" in md


def test_build_digest_inputs_populates_in_motion_end_to_end() -> None:
    """Production path: each in-motion trigger reaches the rendered digest."""
    from mip_assembler.digest import assemble_digest
    from mip_assembler.markdown import render_markdown

    store = InMemoryStore()
    period = DateRange(start=date(2026, 8, 10), end=date(2026, 8, 16))
    anchor = datetime(2026, 8, 10, tzinfo=UTC)

    fact_household, _ = _seed_in_motion_household(store, "fact")
    _record_outcome(
        store,
        fact_household,
        OutcomeKind.contacted,
        anchor - timedelta(days=1),
    )
    _record_confirmed_fact(store, fact_household, "second_home_owner", date(2026, 8, 12))

    score_household, _ = _seed_in_motion_household(store, "score")
    _record_outcome(
        store,
        score_household,
        OutcomeKind.contacted,
        anchor - timedelta(days=1),
    )
    store.record_score(
        ScoreRow(
            household_id=score_household,
            fit=40.0,
            evidence_strength=40.0,
            completeness=0.30,
            quadrant=Quadrant.promising_thin,
            tier=Tier.C,
            model_version="before",
            computed_at=anchor - timedelta(days=1),
        )
    )
    store.record_score(
        ScoreRow(
            household_id=score_household,
            fit=70.0,
            evidence_strength=65.0,
            completeness=0.60,
            quadrant=Quadrant.strong,
            tier=Tier.B,
            model_version="after",
            computed_at=anchor + timedelta(days=3),
        )
    )

    watch_household, watch_person = _seed_in_motion_household(store, "watch")
    _record_outcome(store, watch_household, OutcomeKind.toured, anchor - timedelta(days=1))
    store.record(
        WatchEvent(
            event_id=EventId("event-in-motion-watch"),
            person_id=watch_person,
            kind=EventKind.milestone,
            sensitivity=Sensitivity.none,
            occurred_at=anchor + timedelta(days=5),
            summary="Senior Partner appointment recorded",
            evidence={"source_url": "https://example.test/watch"},
        )
    )

    closed_household, closed_person = _seed_in_motion_household(store, "closed")
    _record_outcome(
        store,
        closed_household,
        OutcomeKind.contacted,
        anchor - timedelta(days=2),
    )
    _record_outcome(store, closed_household, OutcomeKind.converted, anchor + timedelta(days=1))
    store.record(
        WatchEvent(
            event_id=EventId("event-closed-watch"),
            person_id=closed_person,
            kind=EventKind.milestone,
            sensitivity=Sensitivity.none,
            occurred_at=anchor + timedelta(days=2),
            summary="Closed household event",
            evidence={},
        )
    )

    not_contacted_household, _ = _seed_in_motion_household(store, "not-contacted")
    _record_confirmed_fact(
        store,
        not_contacted_household,
        "second_home_owner",
        date(2026, 8, 13),
    )

    old_household, _ = _seed_in_motion_household(store, "old")
    _record_outcome(store, old_household, OutcomeKind.contacted, anchor - timedelta(days=1))
    _record_confirmed_fact(store, old_household, "second_home_owner", date(2026, 8, 8))

    inputs = build_digest_inputs(store, AppConfig(), period)
    rows = inputs.in_motion

    assert [row.household for row in rows] == [watch_household, score_household, fact_household]
    assert "Evidence strengthened — new confirmed second home owner fact" in rows[2].change
    assert "Moved from promising/thin to strong" in rows[1].change
    assert "Watch event — Senior Partner appointment recorded" in rows[0].change
    assert closed_household not in {row.household for row in rows}
    assert not_contacted_household not in {row.household for row in rows}
    assert old_household not in {row.household for row in rows}

    for row in rows:
        lowered = row.change.lower()
        for term in ("recommend", "should", "reach out", "follow up", "call them", "invite"):
            assert term not in lowered

    doc = assemble_digest(period, inputs=inputs, store=store, config=AppConfig())
    markdown = render_markdown(doc)
    assert "Updates on candidates in motion" in markdown
    assert "In Motion Watch — Watch event — Senior Partner appointment recorded" in markdown


def test_build_digest_inputs_in_motion_empty_case_renders_boilerplate() -> None:
    """An unchanged in-motion household leaves the renderer's empty line intact."""
    from mip_assembler.digest import EMPTY_SECTION_MESSAGES, assemble_digest
    from mip_assembler.markdown import render_markdown

    store = InMemoryStore()
    household, _ = _seed_in_motion_household(store, "unchanged")
    _record_outcome(
        store,
        household,
        OutcomeKind.contacted,
        datetime(2026, 8, 9, tzinfo=UTC),
    )
    period = DateRange(start=date(2026, 8, 10), end=date(2026, 8, 16))

    inputs = build_digest_inputs(store, AppConfig(), period)
    assert inputs.in_motion == []

    doc = assemble_digest(period, inputs=inputs, store=store, config=AppConfig())
    markdown = render_markdown(doc)
    assert EMPTY_SECTION_MESSAGES["in_motion"] in markdown


def test_build_digest_inputs_truncates_at_three_reasons_and_preserves_order(
    store: InMemoryStore,
) -> None:
    """At most 3 reason lines per row, preserving score.reason_codes order."""
    from mip_contracts.testing import GOLDEN_SNAPSHOTS

    snapshot = GOLDEN_SNAPSHOTS["fresh_seed"]
    store.seed_from_snapshot(snapshot)
    household = snapshot.household_id
    store.record_score(
        ScoreRow(
            household_id=household,
            fit=85.0,
            evidence_strength=80.0,
            completeness=0.65,
            quadrant=Quadrant.strong,
            tier=Tier.A,
            model_version="test",
            reason_codes=[
                ReasonCode(code="capacity_confirmed", phrase="Capacity signal confirmed"),
                ReasonCode(
                    code="second_home_derived", phrase="Second-home ownership signal confirmed"
                ),
                ReasonCode(code="regional_tie_confirmed", phrase="Confirmed tie to the region"),
                ReasonCode(code="life_stage_confirmed", phrase="Life-stage signal confirmed"),
                ReasonCode(
                    code="member_tie_detected",
                    phrase="Possible connection to a current member",
                ),
            ],
        )
    )

    period = DateRange(start=date(2026, 8, 10), end=date(2026, 8, 16))
    inputs = build_digest_inputs(store, AppConfig(), period=period)

    assert inputs.net_new[0].why_surfaced == [
        "Capacity signal confirmed",
        "Second-home ownership signal confirmed",
        "Confirmed tie to the region",
    ]


def test_build_digest_inputs_deduplicates_exact_duplicate_codes(
    store: InMemoryStore,
) -> None:
    """Exact duplicate codes are deduplicated while preserving order and 3-reason bound."""
    from mip_contracts.testing import GOLDEN_SNAPSHOTS

    snapshot = GOLDEN_SNAPSHOTS["fresh_seed"]
    store.seed_from_snapshot(snapshot)
    household = snapshot.household_id
    store.record_score(
        ScoreRow(
            household_id=household,
            fit=85.0,
            evidence_strength=80.0,
            completeness=0.65,
            quadrant=Quadrant.strong,
            tier=Tier.A,
            model_version="test",
            reason_codes=[
                ReasonCode(code="capacity_confirmed", phrase="Capacity signal confirmed"),
                ReasonCode(
                    code="second_home_derived", phrase="Second-home ownership signal confirmed"
                ),
                ReasonCode(code="capacity_confirmed", phrase="Capacity signal confirmed"),
                ReasonCode(code="regional_tie_confirmed", phrase="Confirmed tie to the region"),
            ],
        )
    )

    period = DateRange(start=date(2026, 8, 10), end=date(2026, 8, 16))
    inputs = build_digest_inputs(store, AppConfig(), period=period)

    assert inputs.net_new[0].why_surfaced == [
        "Capacity signal confirmed",
        "Second-home ownership signal confirmed",
        "Confirmed tie to the region",
    ]


def test_build_digest_inputs_skips_exploration_slice_to_prevent_double_labeling(
    store: InMemoryStore,
) -> None:
    """Exploration rows keep only their suffix; reason line does not duplicate exploration slice."""
    from mip_assembler.digest import assemble_digest
    from mip_assembler.markdown import render_markdown
    from mip_contracts.testing import GOLDEN_SNAPSHOTS

    snapshot = GOLDEN_SNAPSHOTS["fresh_seed"]
    store.seed_from_snapshot(snapshot)
    household = snapshot.household_id
    store.record_score(
        ScoreRow(
            household_id=household,
            fit=85.0,
            evidence_strength=80.0,
            completeness=0.65,
            quadrant=Quadrant.strong,
            tier=Tier.A,
            model_version="test",
            exploration_eligible=True,
            reason_codes=[
                ReasonCode(code="capacity_confirmed", phrase="Capacity signal confirmed"),
                ReasonCode(
                    code="exploration_slice", phrase="Surfaced as an exploration-slice record"
                ),
            ],
        )
    )

    period = DateRange(start=date(2026, 8, 10), end=date(2026, 8, 16))
    inputs = build_digest_inputs(store, AppConfig(), period=period)

    assert inputs.net_new[0].why_surfaced == ["Capacity signal confirmed"]
    assert "Surfaced as an exploration-slice record" not in inputs.net_new[0].why_surfaced

    doc = assemble_digest(period, inputs=inputs, store=store, config=AppConfig())
    md = render_markdown(doc)

    assert "Capacity signal confirmed" in md
    assert "Surfaced as an exploration-slice record" not in md


def test_a_household_with_no_research_run_has_no_identity_status() -> None:
    """Not "confirmed because the operator typed a name" — that is gates' call, not glue's."""
    assert identity_status_of(()) is None
    assert (
        identity_status_of([GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record]).value
        == "CONFIRMED"
    )


def test_entity_hypothesis_audit_rows_do_not_become_person_identity_state() -> None:
    confirmed = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record
    r3 = ResearchRunRecord(
        run_id=RunId("run-r3-deed-bound"),
        deed_id=DeedId("deed-r3-deed-bound"),
        call_site=CallSite.R3,
        prompt_version="r3-v1",
        outcome=RunOutcome.completed,
        review_state=ReviewState.passed,
        cache_key="deed-r3-deed-bound|R3|r3-v1|chain|current",
    )

    assert identity_status_of([confirmed, r3]) is IdentityStatus.CONFIRMED
    assert identity_status_of([r3]) is None


def test_a_later_deed_bound_r3_audit_cannot_replace_person_identity_at_the_render_gate(
    store: InMemoryStore, tmp_path: Path
) -> None:
    store.persist(
        ResearchRunRecord(
            run_id=RunId("run-r3-after-confirmed"),
            deed_id=DeedId("deed-r3-after-confirmed"),
            call_site=CallSite.R3,
            prompt_version="r3-v1",
            outcome=RunOutcome.completed,
            review_state=ReviewState.passed,
            cache_key="deed-r3-after-confirmed|R3|r3-v1|chain|current",
        )
    )

    result = dossier_stage(context(store, tmp_path / "out"))

    assert result.status is StageStatus.advanced
    assert fixture_gates.LAST_CONTEXT.identity_status is IdentityStatus.CONFIRMED


# --------------------------------------------------------------------------------------
# The score sink
# --------------------------------------------------------------------------------------


def test_the_result_sink_persists_a_pure_stages_score_row() -> None:
    """``mip_scoring.stages:score`` returns its row rather than writing it; score
    versioning at a stage transition is the runner's remit (Architecture B.6)."""
    store = InMemoryStore()
    row = ScoreRow(
        household_id="hh-1",
        fit=1.0,
        evidence_strength=2.0,
        completeness=0.1,
        quadrant=Quadrant.unknown,
        tier=Tier.watch,
        model_version="v1",
    )
    from mip_contracts.stages import StageResult

    sink = make_result_sink(store)
    sink(
        "hh-1",
        "score",
        StageResult(status=StageStatus.advanced, detail={"score": row.model_dump(mode="json")}),
    )
    assert len(store.scores) == 1
    assert store.scores[0].computed_at is not None, "the row is stamped when it lands"


def test_the_sink_ignores_a_stage_that_returned_no_score() -> None:
    from mip_contracts.stages import StageResult

    store = InMemoryStore()
    make_result_sink(store)("hh-1", "assemble", StageResult(status=StageStatus.advanced))
    assert store.scores == []


# --------------------------------------------------------------------------------------
# The dossier rung
# --------------------------------------------------------------------------------------


def test_the_dossier_rung_assembles_reviews_and_delivers(
    store: InMemoryStore, tmp_path: Path
) -> None:
    """Assemble → review → deliver, driving the render state machine end to end."""
    result = dossier_stage(context(store, tmp_path / "out"))

    assert result.status is StageStatus.advanced
    assert result.detail["review_passed"] is True

    written = Path(result.detail["path"])
    assert written.exists()
    assert written.read_text().startswith("# ")
    assert store.render_status(result.detail["render_id"]) is RenderStatus.delivered


def test_a_rejected_render_defers_and_never_leaves_a_file(
    store: InMemoryStore, tmp_path: Path
) -> None:
    """Nothing surfaces without ``review_passed``, and a rejection is a gap, not a cut."""
    from mip_contracts.gates import RejectReason

    fixture_gates.set_verdict(
        passed=False, reasons=[RejectReason(code="render_missing_source_or_date", detail="x")]
    )
    out = tmp_path / "out"
    result = dossier_stage(context(store, out))

    assert result.status is StageStatus.deferred
    assert result.detail["reasons"] == ["render_missing_source_or_date"]
    assert not out.exists(), "a document that may not surface leaves no artefact"
    assert store.render_status(result.detail["render_id"]) is RenderStatus.draft


def test_prose_fallback_reports_its_final_verdict_separately_from_discarded_reasons(
    store: InMemoryStore, tmp_path: Path
) -> None:
    """Issue #106: a prose-only rejection cannot be mistaken for the fallback's verdict."""
    from mip_contracts.dossier_prose import DossierProseOutput, ProseSentence

    llm = FakeLLMService()
    llm.register(
        TaskKind.dossier_prose,
        DossierProseOutput(
            sentences=[
                ProseSentence(
                    text="The household holds a confirmed regional property.",
                    slot_names=["second_home_owner"],
                )
            ]
        ),
    )
    result = dossier_stage(
        context(
            store,
            tmp_path / "out",
            **{
                SETTING_CONFIG: AppConfig(
                    dossier_prose_enabled=True, adversarial_render_review_enabled=True
                ),
                "llm": llm,
                "gates_entrypoint": "fixture_gates:RejectsProseOnlyGates",
            },
        )
    )

    assert result.status is StageStatus.advanced
    assert result.detail["reasons"] == []
    assert result.detail["discarded_reasons"] == ["sentence_value_mismatch"]
    assert result.cost == Money("0.01"), "the discarded prose call still cost money"


def test_an_ambiguous_household_is_blocked_before_dossier_assembly(
    store: InMemoryStore, tmp_path: Path
) -> None:
    """AMBIGUOUS remains parked even if non-research evidence exists on the snapshot."""
    run = GOLDEN_RESEARCH_RUNS["ambiguous_common_name"].record.model_copy(
        update={"household_id": GOLDEN_SNAPSHOTS[GOLDEN].household_id}
    )
    store.persist(run)
    store.apply_research_outcome(run)
    snapshot = store.snapshot(GOLDEN_SNAPSHOTS[GOLDEN].household_id)

    outcome = render_dossier(
        snapshot.household_id,
        snapshot,
        store=store,
        out_dir=tmp_path / "out",
        settings={"gates_entrypoint": "fixture_gates:ScriptedGates"},
    )

    assert outcome.passed is False
    assert outcome.render_id is None
    assert outcome.states == ()
    assert not store.renders


def test_render_bridge_injects_the_current_note_qualification_projector(
    store: InMemoryStore, tmp_path: Path
) -> None:
    class RecordingProjector:
        subjects: list[object] = []

        def qualify_note_context(self, context):
            self.subjects.append(context.subject)
            return context

    projector = RecordingProjector()
    snapshot = store.snapshot(GOLDEN_SNAPSHOTS[GOLDEN].household_id)
    outcome = render_dossier(
        snapshot.household_id,
        snapshot,
        store=store,
        out_dir=tmp_path / "out",
        settings={
            "gates_entrypoint": "fixture_gates:ScriptedGates",
            SETTING_NOTE_QUALIFICATION_PROJECTOR: projector,
        },
    )

    assert outcome.passed is True
    # Assembly and the gate independently re-read current qualification. A receipt
    # supplied to a prior render cannot authorize the new fallback.
    assert len(projector.subjects) == 2


def test_an_ambiguous_second_profile_does_not_block_a_confirmed_profiles_dossier(
    tmp_path: Path,
) -> None:
    """The co-primary render surface keeps identity discipline per named adult."""

    household = HouseholdId("hh-profiled-render")
    alice, bob = PersonId("render-alice"), PersonId("render-bob")
    now = datetime(2026, 8, 14, tzinfo=UTC)
    store = InMemoryStore()
    store.create_household(
        household,
        "Profiled render",
        people=[
            Person(
                person_id=alice,
                household_id=household,
                full_name="Alice",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=bob,
                household_id=household,
                full_name="Bob",
                kind=PersonKind.household_member,
            ),
        ],
    )
    profiles = tuple(
        store.instantiate_profile(
            PersonProfile(
                profile_id=ProfileId(f"profile-{person}"),
                household_id=household,
                person_id=person,
                display_name=name,
                instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
                instantiation_source_ref=f"patron_crm:{person}",
                instantiated_at=now,
            )
        )
        for person, name in ((alice, "Alice"), (bob, "Bob"))
    )
    for profile, identity in zip(
        profiles, (IdentityStatus.CONFIRMED, IdentityStatus.AMBIGUOUS), strict=True
    ):
        store.persist(
            ResearchRunRecord(
                run_id=RunId(f"render-run-{profile.person_id}"),
                household_id=household,
                profile_id=profile.profile_id,
                person_id=profile.person_id,
                call_site=CallSite.R2,
                prompt_version="test",
                identity_status=identity,
                ambiguous_candidates=["same name"] if identity is IdentityStatus.AMBIGUOUS else [],
                outcome=RunOutcome.completed,
                review_state=ReviewState.passed,
                cache_key=f"render|{profile.profile_id}|R2",
                completed_at=now,
            )
        )

    outcome = render_dossier(
        household,
        store.snapshot(household),
        store=store,
        out_dir=tmp_path / "out",
        settings={"gates_entrypoint": "fixture_gates:ScriptedGates"},
    )

    assert outcome.passed is True
    assert fixture_gates.LAST_CONTEXT.identity_status is IdentityStatus.CONFIRMED
    assert "Profile: Alice" in Path(outcome.path).read_text()
    assert "Profile: Bob" in Path(outcome.path).read_text()


def test_the_dossier_rung_without_a_store_defers_rather_than_raising(tmp_path: Path) -> None:
    ctx = StageContext(
        record=GOLDEN_SNAPSHOTS[GOLDEN],
        stage="dossier",
        budget=None,
        config=StageConfig(name="dossier"),
    )
    result = dossier_stage(ctx)
    assert result.status is StageStatus.deferred
    assert "no store" in result.detail["reason"]


def test_every_collaborator_the_bridge_reaches_is_a_config_name() -> None:
    """The rule that keeps this glue from becoming a dependency."""
    import mip_orchestrator.bridges as bridges

    source = Path(bridges.__file__).read_text()
    body = source.split('"""', 2)[2]
    named = " ".join(bridges.DEFAULT_BRIDGE_ENTRYPOINTS.values())
    for component in ("mip_assembler", "mip_gates", "mip_delivery"):
        assert f"import {component}" not in body
        assert f"from {component}" not in body
        assert component in named, "and every one of them is reached by name"


# --------------------------------------------------------------------------------------
# Issue #519 review — production provenance must survive the producer-to-client path
# --------------------------------------------------------------------------------------


class _OneParcelEventConnector:
    tier = "public"
    cost_per_call = 0.0
    license_confirmed = True
    completeness = "unestablished"
    source_id = "synthetic_parcel"
    provides = ("capacity_band", "regional_property_tie", "second_home_owner")
    client_claims = {
        "capacity_band": "A parcel record supports the household's capacity picture.",
        "regional_property_tie": "A parcel record confirms a regional property tie.",
        "second_home_owner": "A parcel record supports a second-home indicator.",
    }
    ttl_class = TTLClass.property

    def fetch(self, record: object, fields: set[str]) -> dict[str, Found]:
        del record
        return {
            field: Found(
                value={"confirmed": True},
                source="Synthetic parcel roll",
                as_of=datetime(2026, 8, 19, tzinfo=UTC),
                confidence=0.9,
                source_url="https://records.example.test/parcel-query",
                source_event_id="synthetic-parcel-event",
            )
            for field in fields
        }


def test_one_production_enrichment_event_groups_without_losing_any_claim(
    tmp_path: Path,
) -> None:
    store = InMemoryStore()
    household, _ = _seed_in_motion_household(store, "grouped-parcel")
    connector = _OneParcelEventConnector()
    EnrichmentPass(
        store=store,
        config=AppConfig(),
        registered=[RegisteredConnector(name="parcel", connector=connector)],
        now=datetime(2026, 8, 20, tzinfo=UTC),
    ).run(store.snapshot(household))

    facts = store.facts_for(household)
    assert len(facts) == 3
    assert {fact.body.get("source_event_id") for fact in facts} == {"synthetic-parcel-event"}

    outcome = render_dossier(
        household,
        store.snapshot(household),
        store=store,
        out_dir=tmp_path / "out",
        settings={
            "gates_entrypoint": "fixture_gates:ScriptedGates",
            SETTING_CONNECTORS: {"parcel": connector},
        },
    )

    assert outcome.passed is True
    html = Path(outcome.path).with_suffix(".html").read_text()
    assert html.count('class="evidence-row"') == 1
    assert "Capacity" in html
    assert "Affinity" in html
    assert "capacity picture" in html
    assert "regional property tie" in html
    assert "second-home indicator" in html


def test_research_source_title_survives_mapper_and_public_render(tmp_path: Path) -> None:
    store = InMemoryStore()
    household, _ = _seed_in_motion_household(store, "research-title")
    run = ResearchRunRecord(
        run_id=RunId("run-research-title"),
        household_id=household,
        call_site=CallSite.R2,
        prompt_version="12-v2.4",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        review_state=ReviewState.passed,
        cache_key="issue-519-research-title",
        claims=[
            ResearchClaim(
                claim_id=ClaimId("claim-research-title"),
                run_id=RunId("run-research-title"),
                category=ClaimCategory.capacity,
                state=ResearchClaimState.CONFIRMED,
                claim="A synthetic capacity event is on record.",
                source_url="https://unknown.example.test/opaque/41",
                source_title="Authoritative synthetic filing title",
                source_date=date(2026, 8, 19),
                date_status=DateStatus.dated,
                confidence=ClaimConfidence.high,
                slot="capacity_band",
            )
        ],
        claims_returned=1,
    )
    snapshot = store.snapshot(household)
    plan = plan_mapping(
        run,
        snapshot=snapshot,
        facts=store.facts_for(household),
        config=AppConfig(),
    )
    report = plan.commit(store)
    mapped_claims = apply_plan_to_claims(run, plan)
    store.persist(
        run.model_copy(update={"claims": mapped_claims, "claims_mapped": report.claims_mapped})
    )

    (fact,) = store.facts_for(household)
    assert fact.body["source_title"] == "Authoritative synthetic filing title"
    outcome = render_dossier(
        household,
        store.snapshot(household),
        store=store,
        out_dir=tmp_path / "out",
        settings={"gates_entrypoint": "fixture_gates:ScriptedGates"},
    )

    assert outcome.passed is True
    html = Path(outcome.path).with_suffix(".html").read_text()
    assert "Authoritative synthetic filing title" in html


def test_public_render_refuses_an_incomplete_connector_sentence_registry(
    tmp_path: Path,
) -> None:
    store = InMemoryStore()
    household, _ = _seed_in_motion_household(store, "malformed-registry")
    connector = _OneParcelEventConnector()
    connector.client_claims = {"capacity_band": "A capacity record is on file."}

    with pytest.raises(ValueError, match="client claims do not match provides"):
        render_dossier(
            household,
            store.snapshot(household),
            store=store,
            out_dir=tmp_path / "out",
            settings={SETTING_CONNECTORS: {"parcel": connector}},
        )

    assert not store.renders


# --------------------------------------------------------------------------------------
# Issue #71 review — the production bridge must hand the gate the score it assembled with
# --------------------------------------------------------------------------------------


def _scored_store() -> InMemoryStore:
    from mip_scoring import ScoringEngine

    store = InMemoryStore()
    snapshot = GOLDEN_SNAPSHOTS[GOLDEN]
    store.seed_from_snapshot(snapshot)
    store.persist(GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record)
    store.record_score(ScoringEngine().score_household(store.snapshot(snapshot.household_id)))
    return store


def test_the_render_context_carries_the_score_the_document_was_assembled_from(
    tmp_path: Path,
) -> None:
    """``render_dossier`` computed ``latest_score`` for the assembler and then built the
    gate's context without it, so the coverage panel's score-dependent checks — variant
    drift, ``scored`` drift, panel-versus-score completeness — never ran in production."""
    store = _scored_store()
    snapshot = store.snapshot(GOLDEN_SNAPSHOTS[GOLDEN].household_id)

    outcome = render_dossier(
        snapshot.household_id,
        snapshot,
        store=store,
        out_dir=tmp_path / "out",
        settings={"gates_entrypoint": "fixture_gates:ScriptedGates"},
    )
    assert outcome.passed is True

    context = fixture_gates.LAST_CONTEXT
    assert context is not None
    assert context.score is not None
    assert context.score.completeness == store.scores_for(snapshot.household_id)[-1].completeness
    # The two seams the coverage checks also need, and could not infer for themselves.
    assert context.snapshot is not None
    assert hasattr(context, "suppressed_research_run_id")


def test_a_completeness_drifted_panel_is_rejected_through_the_production_bridge(
    tmp_path: Path,
) -> None:
    """End to end over the real gate: assembler swapped for one that flips a resolved
    segment to UNKNOWN, everything else exactly as production wires it."""
    store = _scored_store()
    snapshot = store.snapshot(GOLDEN_SNAPSHOTS[GOLDEN].household_id)

    honest = render_dossier(
        snapshot.household_id,
        snapshot,
        store=store,
        out_dir=tmp_path / "honest",
    )
    assert honest.passed is True, honest.reasons

    drifted = render_dossier(
        snapshot.household_id,
        snapshot,
        store=store,
        out_dir=tmp_path / "drifted",
        settings={"assemble_dossier_entrypoint": "fixture_coverage:drifting_assemble_dossier"},
    )
    assert drifted.passed is False
    assert "sentence_value_mismatch" in drifted.reasons


def test_build_digest_inputs_populates_territorial_end_to_end() -> None:
    """Producer 1: Territorial deeds populate territorial section with framing and exclusions."""
    from mip_assembler.digest import assemble_digest
    from mip_assembler.markdown import render_markdown
    from mip_contracts.ingest import TerritorialDeedRecord

    store = InMemoryStore()
    hh_valid = HouseholdId("hh-territorial-valid")
    p_valid = PersonId("p-territorial-valid")
    store.create_household(hh_valid, "Valid Household")
    store.add_person(
        Person(
            person_id=p_valid,
            household_id=hh_valid,
            full_name="Alice Valid",
            kind=PersonKind.candidate,
        )
    )
    store.record_score(
        ScoreRow(
            household_id=hh_valid,
            fit=70.0,
            evidence_strength=60.0,
            completeness=0.30,
            quadrant=Quadrant.promising_thin,
            tier=Tier.B,
            model_version="test",
            reason_codes=[
                ReasonCode(code="capacity_confirmed", phrase="Capacity signal confirmed")
            ],
        )
    )

    period = DateRange(start=date(2026, 8, 10), end=date(2026, 8, 16))
    anchor = datetime(2026, 8, 10, 0, 0, tzinfo=UTC)

    # Valid qualifying person deed in period
    valid_deed = TerritorialDeedRecord(
        deed_id=DeedId("deed-valid"),
        source_id="src-deeds",
        instrument_ref="inst-1",
        grantee_name="Alice Valid",
        grantee_kind="person",
        household_id=hh_valid,
        person_id=p_valid,
        fact_ref=FactId("fact-1"),
        consideration_band="high",
        municipality="Alderbrook",
        recorded_on=date(2026, 8, 12),
        vault_path="/vault/deed-1.json",
        ingested_at=anchor + timedelta(days=2),
    )
    # Unresolved entity deed (should be excluded)
    entity_deed = TerritorialDeedRecord(
        deed_id=DeedId("deed-entity-unresolved"),
        source_id="src-deeds",
        instrument_ref="inst-2",
        grantee_name="Alderbrook Holdings LLC",
        grantee_kind="entity",
        household_id=None,
        person_id=None,
        consideration_band="high",
        municipality="Alderbrook",
        recorded_on=date(2026, 8, 12),
        vault_path="/vault/deed-2.json",
        ingested_at=anchor + timedelta(days=2),
    )
    # Out of period deed (should be excluded)
    old_deed = TerritorialDeedRecord(
        deed_id=DeedId("deed-old"),
        source_id="src-deeds",
        instrument_ref="inst-3",
        grantee_name="Old Buyer",
        grantee_kind="person",
        household_id=HouseholdId("hh-old"),
        person_id=PersonId("p-old"),
        fact_ref=FactId("fact-2"),
        consideration_band="high",
        municipality="Alderbrook",
        recorded_on=date(2026, 7, 1),
        vault_path="/vault/deed-3.json",
        ingested_at=anchor - timedelta(days=10),
    )

    for deed in (valid_deed, entity_deed, old_deed):
        store.write_territorial_deed(deed)

    inputs = build_digest_inputs(store, AppConfig(), period)
    assert len(inputs.territorial) == 1
    view = inputs.territorial[0]
    assert view.household == hh_valid
    assert view.label == "Valid Household"
    assert (
        "Territorial: high-value property purchase in Alderbrook, August 2026"
        in view.why_surfaced[0]
    )
    assert "Capacity signal confirmed" in view.why_surfaced[1]

    doc = assemble_digest(period, inputs=inputs, store=store, config=AppConfig())
    md = render_markdown(doc)
    assert "## Territorial candidates" in md
    assert "Valid Household — Evidence: Moderate · Picture: Thin" in md
    assert "Territorial: high-value property purchase in Alderbrook, August 2026" in md


def test_build_digest_inputs_territorial_empty_case_renders_boilerplate() -> None:
    """An empty territorial candidate set leaves the renderer's empty line intact."""
    from mip_assembler.digest import EMPTY_SECTION_MESSAGES, assemble_digest
    from mip_assembler.markdown import render_markdown

    store = InMemoryStore()
    period = DateRange(start=date(2026, 8, 10), end=date(2026, 8, 16))

    inputs = build_digest_inputs(store, AppConfig(), period)
    assert inputs.territorial == []

    doc = assemble_digest(period, inputs=inputs, store=store, config=AppConfig())
    md = render_markdown(doc)
    assert EMPTY_SECTION_MESSAGES["territorial"] in md


def test_build_digest_inputs_populates_tours_needing_dossiers_end_to_end() -> None:
    """Producer 2: Tours needing dossiers with exclusions (held, internal_only, rendered)."""
    from mip_assembler.digest import assemble_digest
    from mip_assembler.markdown import render_markdown
    from mip_contracts.outcomes import (
        EvidenceScope,
        OriginClass,
        PreTourRequest,
        PreTourRequestState,
    )

    store = InMemoryStore()
    hh_active = HouseholdId("hh-tour-active")
    store.create_household(hh_active, "Active Tour HH")

    hh_held = HouseholdId("hh-tour-held")
    store.create_household(hh_held, "Held Tour HH")

    hh_internal = HouseholdId("hh-tour-internal")
    store.create_household(hh_internal, "Internal Tour HH")

    hh_rendered = HouseholdId("hh-tour-rendered")
    store.create_household(hh_rendered, "Rendered Tour HH")

    now = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)
    tour_date = datetime(2026, 8, 15, 10, 0, tzinfo=UTC)
    cs = "a" * 64

    active_req = PreTourRequest(
        request_id="pretour-active",
        household_id=hh_active,
        subject_node_id="node-active",
        assignment_id="asgn-active",
        product_person_id=PersonId("p-active"),
        trigger_kind="manual",
        evidence_scope=EvidenceScope.production,
        origin_class=OriginClass.live,
        safety_checksum=cs,
        gate_checksum=cs,
        mapping_version="v1",
        mapping_checksum=cs,
        provenance_checksum=cs,
        source_event_at=tour_date,
        canonical_revision_observed_at=now,
        canonical_revision_applied_at=now,
        requested_at=now,
        evidence_cutoff=now,
        state=PreTourRequestState.requested,
        actor="outcomes",
        reason="tour scheduled",
        delivery_allowed=False,
        content_checksum=cs,
    )

    held_req = PreTourRequest(
        request_id="pretour-held",
        household_id=hh_held,
        subject_node_id="node-held",
        assignment_id="asgn-held",
        product_person_id=PersonId("p-held"),
        trigger_kind="manual",
        evidence_scope=EvidenceScope.production,
        origin_class=OriginClass.live,
        safety_checksum=cs,
        gate_checksum=cs,
        mapping_version="v1",
        mapping_checksum=cs,
        provenance_checksum=cs,
        source_event_at=tour_date,
        canonical_revision_observed_at=now,
        canonical_revision_applied_at=now,
        requested_at=now,
        evidence_cutoff=now,
        state=PreTourRequestState.held,
        actor="outcomes",
        reason="held for review",
        delivery_allowed=False,
        content_checksum=cs,
    )

    internal_req = PreTourRequest(
        request_id="pretour-internal",
        household_id=hh_internal,
        subject_node_id="node-internal",
        assignment_id="asgn-internal",
        product_person_id=PersonId("p-internal"),
        trigger_kind="manual",
        evidence_scope=EvidenceScope.production,
        origin_class=OriginClass.live,
        safety_checksum=cs,
        gate_checksum=cs,
        mapping_version="v1",
        mapping_checksum=cs,
        provenance_checksum=cs,
        source_event_at=tour_date,
        canonical_revision_observed_at=now,
        canonical_revision_applied_at=now,
        requested_at=now,
        evidence_cutoff=now,
        state=PreTourRequestState.internal_only,
        actor="outcomes",
        reason="internal only",
        delivery_allowed=False,
        content_checksum=cs,
    )

    rendered_req = PreTourRequest(
        request_id="pretour-rendered",
        household_id=hh_rendered,
        subject_node_id="node-rendered",
        assignment_id="asgn-rendered",
        product_person_id=PersonId("p-rendered"),
        trigger_kind="manual",
        evidence_scope=EvidenceScope.production,
        origin_class=OriginClass.live,
        safety_checksum=cs,
        gate_checksum=cs,
        mapping_version="v1",
        mapping_checksum=cs,
        provenance_checksum=cs,
        source_event_at=tour_date,
        canonical_revision_observed_at=now,
        canonical_revision_applied_at=now,
        requested_at=now,
        evidence_cutoff=now,
        state=PreTourRequestState.rendered,
        render_id="rnd-4",
        actor="outcomes",
        reason="rendered",
        delivery_allowed=False,
        content_checksum=cs,
    )

    store.record_pretour_request(active_req)
    store.record_pretour_request(held_req)
    store.record_pretour_request(internal_req)
    store.record_pretour_request(rendered_req)

    period = DateRange(start=date(2026, 8, 10), end=date(2026, 8, 16))
    inputs = build_digest_inputs(store, AppConfig(), period)

    assert len(inputs.tours_needing_dossiers) == 1
    tour_summary = inputs.tours_needing_dossiers[0]
    assert tour_summary.household == hh_active
    assert tour_summary.label == "Active Tour HH"

    doc = assemble_digest(period, inputs=inputs, store=store, config=AppConfig())
    md = render_markdown(doc)
    assert "## Tours needing dossiers" in md
    assert "Active Tour HH — tour scheduled 2026-08-15; no dossier on file" in md
    # F7.5 Factual phrasing check: no prescriptive actions
    for term in ("prepare", "recommend", "should", "draft", "reach out"):
        assert term not in md.lower()


def test_build_digest_inputs_tours_needing_dossiers_empty_case_renders_boilerplate() -> None:
    """An empty tours-needing-dossiers set leaves the renderer's empty line intact."""
    from mip_assembler.digest import EMPTY_SECTION_MESSAGES, assemble_digest
    from mip_assembler.markdown import render_markdown

    store = InMemoryStore()
    period = DateRange(start=date(2026, 8, 10), end=date(2026, 8, 16))

    inputs = build_digest_inputs(store, AppConfig(), period)
    assert inputs.tours_needing_dossiers == []

    doc = assemble_digest(period, inputs=inputs, store=store, config=AppConfig())
    md = render_markdown(doc)
    assert EMPTY_SECTION_MESSAGES["tours_needing_dossiers"] in md


def test_build_digest_inputs_populates_member_follower_signals_ledger_end_to_end() -> None:
    """Producer 3: MFS ledger with milestones, awareness, quiet prospects, and fastlane incidents."""
    from mip_assembler.digest import assemble_digest
    from mip_assembler.markdown import render_markdown
    from mip_contracts.enums import MemberFollowerSignalCategory

    store = InMemoryStore()
    hh = HouseholdId("hh-mfs-ledger")
    p = PersonId("p-mfs-ledger")
    store.create_household(hh, "MFS Ledger HH")
    store.add_person(
        Person(
            person_id=p,
            household_id=hh,
            full_name="Jane Doe",
            kind=PersonKind.candidate,
        )
    )

    period = DateRange(start=date(2026, 8, 10), end=date(2026, 8, 16))
    anchor = datetime(2026, 8, 10, 0, 0, tzinfo=UTC)

    # 1. Milestone (celebratory)
    store.record(
        WatchEvent(
            event_id=EventId("ev-milestone"),
            person_id=p,
            kind=EventKind.milestone,
            sensitivity=Sensitivity.none,
            occurred_at=anchor + timedelta(days=1),
            summary="Appointed Managing Director",
            evidence={"source_url": "https://news.test/md-appointment"},
        )
    )
    # 2. Awareness (sensitive)
    store.record(
        WatchEvent(
            event_id=EventId("ev-awareness"),
            person_id=p,
            kind=EventKind.awareness,
            sensitivity=Sensitivity.distress,
            occurred_at=anchor + timedelta(days=2),
            summary="New family foundation filings",
            evidence={"source_url": "https://gov.test/filing"},
        )
    )
    # 3. Quiet prospect (pipeline flag)
    store.record(
        WatchEvent(
            event_id=EventId("ev-quiet"),
            person_id=p,
            kind=EventKind.quiet_prospect,
            sensitivity=Sensitivity.none,
            occurred_at=anchor + timedelta(days=3),
            summary="Quiet prospect engagement detected",
            evidence={"source_url": "https://crm.test/flag"},
        )
    )
    # 4. Fastlane incident (sensitive, priority=True)
    store.record(
        WatchEvent(
            event_id=EventId("ev-incident"),
            person_id=p,
            kind=EventKind.incident,
            sensitivity=Sensitivity.distress,
            occurred_at=anchor + timedelta(days=4),
            summary="High-priority public incident reported",
            evidence={"source_url": "https://news.test/incident"},
        )
    )
    inputs = build_digest_inputs(store, AppConfig(), period)
    assert len(inputs.member_follower_signals) == 4

    kinds = {ev.kind for ev in inputs.member_follower_signals}
    assert kinds == {"milestone", "awareness", "quiet_prospect", "incident"}

    incident_ev = next(ev for ev in inputs.member_follower_signals if ev.kind == "incident")
    assert incident_ev.priority is True
    assert incident_ev.category is MemberFollowerSignalCategory.sensitive
    assert incident_ev.household == hh

    doc = assemble_digest(period, inputs=inputs, store=store, config=AppConfig())
    md = render_markdown(doc)
    assert "## Member Follower Signals and pipeline flags" in md
    assert (
        "Jane Doe (Member Follower Signal · Celebratory; milestone): Appointed Managing Director"
        in md
    )
    assert (
        "Jane Doe (Member Follower Signal · Sensitive; awareness): New family foundation filings"
        in md
    )
    assert "Jane Doe (Pipeline flag; quiet_prospect): Quiet prospect engagement detected" in md
    assert (
        "Jane Doe (Priority Member Follower Signal · Sensitive; incident): High-priority public incident reported"
        in md
    )


def test_build_digest_inputs_carries_monitor_labels_and_never_prioritizes_monitor_events() -> None:
    """The bridge reaches the M5 renderer with monitor evidence intact."""
    store = InMemoryStore()
    hh = HouseholdId("hh-monitor-digest")
    person = PersonId("p-monitor-digest")
    store.create_household(hh, "Monitor Digest HH")
    store.add_person(
        Person(
            person_id=person,
            household_id=hh,
            full_name="Morgan Member",
            kind=PersonKind.candidate,
        )
    )
    occurred = datetime(2026, 8, 30, tzinfo=UTC)
    first_seen = datetime(2026, 9, 6, tzinfo=UTC)
    store.record(
        WatchEvent(
            event_id=EventId("monitor-incident"),
            person_id=person,
            kind=EventKind.incident,
            sensitivity=Sensitivity.distress,
            occurred_at=occurred,
            summary="A source-backed urgent monitor event.",
            evidence={
                "source_url": "https://news.test/monitor-incident",
                "time_basis": TimeBasis.published_stated.value,
                "age_label": AgeLabel.late.value,
                "development_class": DevelopmentClass.urgent.value,
                "first_seen_at": first_seen.isoformat(),
            },
        )
    )

    inputs = build_digest_inputs(
        store, AppConfig(), DateRange(start=date(2026, 9, 1), end=date(2026, 9, 6))
    )
    assert len(inputs.member_follower_signals) == 1
    signal = inputs.member_follower_signals[0]
    assert signal.priority is False
    assert signal.time_basis is TimeBasis.published_stated
    assert signal.age_label is AgeLabel.late
    assert signal.development_class is DevelopmentClass.urgent
    assert signal.first_seen_at == first_seen

    from mip_assembler.digest import assemble_digest
    from mip_assembler.markdown import render_markdown

    rendered = render_markdown(
        assemble_digest(
            DateRange(start=date(2026, 9, 1), end=date(2026, 9, 6)),
            inputs=inputs,
            store=store,
            config=AppConfig(),
        )
    )
    assert "Urgent (late) Member Follower Signal" in rendered
    assert "https://news.test/monitor-incident" in rendered
    assert "published 2026-08-30, seen 2026-09-06, late" in rendered


def test_build_digest_inputs_member_follower_signals_empty_case_renders_boilerplate() -> None:
    """An empty MFS ledger leaves the renderer's empty line intact."""
    from mip_assembler.digest import EMPTY_SECTION_MESSAGES, assemble_digest
    from mip_assembler.markdown import render_markdown

    store = InMemoryStore()
    period = DateRange(start=date(2026, 8, 10), end=date(2026, 8, 16))

    inputs = build_digest_inputs(store, AppConfig(), period)
    assert inputs.member_follower_signals == []

    doc = assemble_digest(period, inputs=inputs, store=store, config=AppConfig())
    md = render_markdown(doc)
    assert EMPTY_SECTION_MESSAGES["member_follower_signals"] in md


def test_fastlane_pushed_incident_appears_in_digest_ledger_and_preserves_delivery_behavior() -> (
    None
):
    """Fastlane pushed alert appears in next digest ledger, and push/delivery behavior unchanged."""
    from mip_assembler.digest import assemble_digest
    from mip_assembler.markdown import render_markdown
    from mip_contracts.enums import AnchorKind, MemberFollowerSignalCategory
    from mip_contracts.ids import HitId, MatchId
    from mip_contracts.watch import Match, RawHit
    from mip_delivery import EmailDelivery, RecordingSmtpTransport
    from mip_fastlane import FastlaneService
    from mip_gates.assertions import check_alert_render

    store = InMemoryStore()
    hh = HouseholdId("hh-fastlane-push")
    p = PersonId("p-fastlane-push")
    store.create_household(hh, "Fastlane Household")
    store.add_person(
        Person(
            person_id=p,
            household_id=hh,
            full_name="Sam Pushed",
            kind=PersonKind.candidate,
        )
    )

    now = datetime(2026, 8, 12, 14, 0, tzinfo=UTC)
    recipient = "operator@club.test"

    transport = RecordingSmtpTransport()
    config = AppConfig()
    delivery = EmailDelivery(
        store,
        transport=transport,
        config=config.delivery.email,
        alert_recipient_allowlist=(recipient,),
        clock=lambda: now,
    )

    hit = RawHit(
        hit_id=HitId("hit-fastlane-synthetic"),
        feed_id="fixture",
        url="https://news.test/incident-break",
        title="Breaking News: Investigation launched into Sam Pushed entity",
        body_snippet="A major inquiry was announced today.",
        published_at=now,
        fetched_at=now,
        dedupe_hash="hash-1",
    )
    match = Match(
        match_id=MatchId("match-1"),
        hit_id=HitId("hit-fastlane-synthetic"),
        person_id=p,
        household_id=hh,
        score=0.95,
        anchors_hit=[AnchorKind.name_variant, AnchorKind.residence_geo],
    )

    service = FastlaneService(
        store=store,
        pollers=[],
        delivery_factory=lambda: delivery,
        recipient=recipient,
        alert_gate=check_alert_render,
        config=config,
        clock=lambda: now,
    )

    service._push_confirmed(hit, match)

    # 1. Verify email sent via SMTP
    assert len(transport.sent_messages) == 1
    # 2. Verify NO digest appearance was created for the push
    assert store.appearances == []

    # 3. Verify the event appears in the digest ledger
    period = DateRange(start=date(2026, 8, 10), end=date(2026, 8, 16))
    inputs = build_digest_inputs(store, config, period)

    assert len(inputs.member_follower_signals) == 1
    signal = inputs.member_follower_signals[0]
    assert signal.priority is True
    assert signal.category is MemberFollowerSignalCategory.sensitive
    assert signal.person_label == "Sam Pushed"

    doc = assemble_digest(period, inputs=inputs, store=store, config=config)
    md = render_markdown(doc)
    assert "## Member Follower Signals and pipeline flags" in md
    assert "Sam Pushed (Priority Member Follower Signal · Sensitive; incident)" in md


def test_build_digest_inputs_all_seven_sections_production_path_and_heading_order() -> None:
    """Production path test: full store populating all 7 sections renders correct heading sequence."""
    from mip_assembler.digest import assemble_digest
    from mip_assembler.markdown import render_markdown
    from mip_contracts.ingest import TerritorialDeedRecord
    from mip_contracts.outcomes import (
        EvidenceScope,
        OriginClass,
        PreTourRequest,
        PreTourRequestState,
    )

    store = InMemoryStore()
    period = DateRange(start=date(2026, 8, 10), end=date(2026, 8, 16))
    anchor = datetime(2026, 8, 10, 0, 0, tzinfo=UTC)
    cs = "a" * 64

    # 1. Tours needing dossiers
    hh_tour = HouseholdId("hh-tour")
    store.create_household(hh_tour, "Tour Candidate")
    store.record_pretour_request(
        PreTourRequest(
            request_id="pretour-1",
            household_id=hh_tour,
            subject_node_id="node-1",
            assignment_id="asgn-1",
            product_person_id=PersonId("p-1"),
            trigger_kind="manual",
            evidence_scope=EvidenceScope.production,
            origin_class=OriginClass.live,
            safety_checksum=cs,
            gate_checksum=cs,
            mapping_version="v1",
            mapping_checksum=cs,
            provenance_checksum=cs,
            source_event_at=anchor + timedelta(days=3),
            canonical_revision_observed_at=anchor,
            canonical_revision_applied_at=anchor,
            requested_at=anchor,
            evidence_cutoff=anchor,
            state=PreTourRequestState.requested,
            actor="outcomes",
            reason="tour scheduled",
            delivery_allowed=False,
            content_checksum=cs,
        )
    )

    # 2. In motion
    hh_motion, p_motion = _seed_in_motion_household(store, "motion")
    _record_outcome(store, hh_motion, OutcomeKind.contacted, anchor - timedelta(days=2))
    store.record(
        WatchEvent(
            event_id=EventId("ev-motion"),
            person_id=p_motion,
            kind=EventKind.milestone,
            sensitivity=Sensitivity.none,
            occurred_at=anchor + timedelta(days=1),
            summary="Promoted to Managing Director",
            evidence={},
        )
    )

    # 3. Net-new & 5. Rated leads
    hh_net_new = HouseholdId("hh-net-new")
    store.create_household(hh_net_new, "Net New Candidate")
    store.record_score(
        ScoreRow(
            household_id=hh_net_new,
            fit=85.0,
            evidence_strength=80.0,
            completeness=0.60,
            quadrant=Quadrant.strong,
            tier=Tier.A,
            model_version="test",
        )
    )

    # 4. Territorial
    hh_terr = HouseholdId("hh-terr")
    p_terr = PersonId("p-terr")
    store.create_household(hh_terr, "Territorial Candidate")
    store.add_person(
        Person(
            person_id=p_terr,
            household_id=hh_terr,
            full_name="Terry Buyer",
            kind=PersonKind.candidate,
        )
    )
    store.record_score(
        ScoreRow(
            household_id=hh_terr,
            fit=65.0,
            evidence_strength=50.0,
            completeness=0.25,
            quadrant=Quadrant.promising_thin,
            tier=Tier.C,
            model_version="test",
        )
    )
    store.write_territorial_deed(
        TerritorialDeedRecord(
            deed_id=DeedId("deed-prod"),
            source_id="src-deeds",
            instrument_ref="inst-prod",
            grantee_name="Terry Buyer",
            grantee_kind="person",
            household_id=hh_terr,
            person_id=p_terr,
            fact_ref=FactId("fact-prod"),
            consideration_band="high",
            municipality="Alderbrook",
            recorded_on=date(2026, 8, 12),
            vault_path="/vault/deed-prod.json",
            ingested_at=anchor + timedelta(days=2),
        )
    )

    # 6. Promising thin
    hh_thin = HouseholdId("hh-thin")
    store.create_household(hh_thin, "Thin Candidate")
    store.record_score(
        ScoreRow(
            household_id=hh_thin,
            fit=90.0,
            evidence_strength=85.0,
            completeness=0.10,
            quadrant=Quadrant.promising_thin,
            tier=Tier.B,
            model_version="test",
        )
    )

    # 7. MFS ledger
    hh_mfs = HouseholdId("hh-mfs")
    p_mfs = PersonId("p-mfs")
    store.create_household(hh_mfs, "MFS Candidate")
    store.add_person(
        Person(
            person_id=p_mfs,
            household_id=hh_mfs,
            full_name="Mary Follower",
            kind=PersonKind.candidate,
        )
    )
    store.record(
        WatchEvent(
            event_id=EventId("ev-mfs-prod"),
            person_id=p_mfs,
            kind=EventKind.milestone,
            sensitivity=Sensitivity.none,
            occurred_at=anchor + timedelta(days=3),
            summary="Appointed Board Chair",
            evidence={"source_url": "https://news.test/board-chair"},
        )
    )

    config = AppConfig()
    inputs = build_digest_inputs(store, config, period)
    doc = assemble_digest(period, inputs=inputs, store=store, config=config)
    md = render_markdown(doc)

    from mip_assembler.grounding import trace_markdown

    expected_headings = [
        "## Tours needing dossiers",
        "## Updates on candidates in motion",
        "## Net-new candidates",
        "## Territorial candidates",
        "## Rated inbound leads",
        "## Needs your knowledge",
        "## Member Follower Signals and pipeline flags",
    ]
    heading_lines = [line for line in md.splitlines() if line.startswith("## ")]
    assert heading_lines == expected_headings

    # Production-path executive register candidate rows
    assert "Net New Candidate — Evidence: Strong · Picture: Partial" in md
    assert "Territorial Candidate — Evidence: Moderate · Picture: Thin" in md
    assert "Thin Candidate — Evidence: Strong · Picture: Thin" in md

    # F7.6 Grounding / Traceability walk: no untraceable lines
    traces = trace_markdown(doc, md)
    untraceable = [trace for trace in traces if trace.kind == "untraceable"]
    assert untraceable == [], f"Untraceable lines found: {untraceable}"
