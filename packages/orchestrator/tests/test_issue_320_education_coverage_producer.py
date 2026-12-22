"""Issue #320 — the producer that assembles a coverage number from a finished cohort.

#256 shipped ``education_coverage()`` and ``coverage_report_markdown()`` as pure functions
over rows **nothing built**. The tests below are organised around the four fields the
producer has to assemble, because three of them have a wrong answer that is easy to reach
and impossible to see afterwards:

* ``records`` — a household's records handed over wholesale raise rather than miscount, so
  the filter is asserted rather than assumed;
* ``footprint`` — ``None`` means "no such run has been made", never "no footprint", and the
  missingness cross-tab is the one output that would absorb the conflation silently;
* ``identity_refusals`` — countable only because #321 gave the judgment a producer, and
  attributable per profile only through the run that made it;
* ``execution_route`` — carried from the frozen snapshot or the profile is left out, because
  a route guessed wrong outlives the guess.

Plus the property that makes the whole thing worth having: the report says what it does
**not** cover before it states any number.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from mip_contracts.domain import Person
from mip_contracts.education import (
    DegreeLevel,
    EducationAnchorKind,
    EducationIdentityAnchor,
    EducationRecordSubtype,
    EducationSourceKind,
)
from mip_contracts.education_projection import (
    PROVENANCE_LINE_PREFIX,
    UNKNOWN_SEARCH_BACKEND,
    EducationOutcome,
    ExecutionRoute,
)
from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    EvaluationRunMode,
    FootprintVerdict,
    IdentityStatus,
    PersonKind,
    ResearchClaimState,
    RunOutcome,
)
from mip_contracts.evaluation import (
    EvaluationExecutionSnapshot,
    EvaluationRun,
    EvaluationSubject,
    ResolvedRoute,
    SeedIdentity,
    SeedRevision,
    canonical_research_seed_json,
    seed_revision_content_hash,
)
from mip_contracts.ids import (
    ClaimId,
    EvaluationRunId,
    EvaluationSubjectId,
    EvidenceRecordId,
    HouseholdId,
    PersonId,
    ProfileId,
    RunId,
    SeedRevisionId,
)
from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis
from mip_contracts.research import (
    ResearchClaim,
    ResearchEducation,
    ResearchRunRecord,
    ResearchSeed,
)
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.education_coverage import (
    EXCLUSION_REASONS,
    IDENTITY_REFUSAL_REASON,
    EducationCoverageStore,
    build_education_coverage_report,
    cohort_report_markdown,
    coverage_report_with_stored_evidence,
    current_configuration_backend_label,
    measure_cohort,
)
from mip_research.mapper import apply_plan_to_claims, plan_profile_mapping
from mip_research.routing import mvp_research_config

HH = HouseholdId("hh-320")
NOW = datetime(2026, 8, 16, 12, tzinfo=UTC)
CONFIG = mvp_research_config()
REPO_ROOT = Path(__file__).resolve().parents[3]

DUNCAN_ANCHORS = ["name+employer (Duncan Rutledge / Halyard Robotics co-founder)"]
RENATA_ANCHORS = ["name+employer (Renata Rutledge / Tamarack Capital founding partner)"]


def _snapshot(
    execution: str,
    profile: str,
    *,
    search_backend: str | None = None,
    search_mode: str | None = None,
    panel_enabled: bool = False,
    routes_missing_r2: bool = False,
    route_backends: dict[str, str] | None = None,
) -> EvaluationExecutionSnapshot:
    if routes_missing_r2:
        routes = ()
    elif route_backends is None:
        routes = (
            ResolvedRoute(task="research_r2", chain=("model-a",), search_backend=search_backend),
        )
    else:
        routes = tuple(
            ResolvedRoute(task=task, chain=("model-a",), search_backend=backend)
            for task, backend in route_backends.items()
        )
    codex_cli = {} if search_mode is None else {"search_mode": search_mode}
    return EvaluationExecutionSnapshot(
        profile=profile,
        execution=execution,  # type: ignore[arg-type]
        routes=routes,
        config_json=json.dumps(
            {
                "app": {"research": {"panel_enabled": panel_enabled}},
                "components": {"llm": {"codex_cli": codex_cli}},
            }
        ),
        config_hash="0" * 64,
        score_version="v1",
        code_version="v1",
        schema_version="v1",
        cache_generation="gen-1",
    )


SEED_REVISION = SeedRevisionId("seed-rev-320")
SUBJECT = EvaluationSubjectId("subject-320")


def _seed_revision() -> SeedRevision:
    seed = ResearchSeed("Duncan Rutledge", None, "Brackett", "40s", None, ())
    identity = SeedIdentity(name="Duncan Rutledge", municipality="Brackett", age_band="40s")
    return SeedRevision(
        revision_id=SEED_REVISION,
        subject_id=SUBJECT,
        version=1,
        identity=identity,
        research_seed=seed,
        research_seed_json=canonical_research_seed_json(seed),
        content_hash=seed_revision_content_hash(
            identity=identity, assertions=(), research_seed=seed
        ),
    )


def _profile(person_id: str, display_name: str) -> PersonProfile:
    return PersonProfile(
        profile_id=ProfileId(f"profile-{person_id}"),
        household_id=HH,
        person_id=PersonId(person_id),
        display_name=display_name,
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref=f"patron_crm:{person_id}",
        instantiated_at=NOW,
    )


def _education(institution: str, anchor_value: str) -> ResearchEducation:
    return ResearchEducation(
        subtype=EducationRecordSubtype.undergraduate_study,
        institution_name=institution,
        identity_anchor=EducationIdentityAnchor(
            kind=EducationAnchorKind.employer, value=anchor_value
        ),
        degree_or_program="BA, Geology",
        degree_level=DegreeLevel.bachelor,
        graduation_year=1998,
        source_kind=EducationSourceKind.firm_or_company_bio,
    )


def _deep_run(
    profile: PersonProfile,
    *,
    education: ResearchEducation | None,
    anchors: list[str],
    evaluation_run_id: EvaluationRunId | None,
) -> ResearchRunRecord:
    run_id = RunId(f"run-r2-{profile.person_id}")
    claims = []
    if education is not None:
        claims.append(
            ResearchClaim(
                claim_id=ClaimId(f"claim-{profile.person_id}"),
                run_id=run_id,
                category=ClaimCategory.education,
                state=ResearchClaimState.CONFIRMED,
                claim=f"The leadership page names a degree from {education.institution_name}.",
                source_url="https://example.org/leadership",
                source_date=date(2026, 2, 1),
                date_status=DateStatus.dated,
                confidence=ClaimConfidence.high,
                education=education,
            )
        )
    return ResearchRunRecord(
        run_id=run_id,
        evaluation_run_id=evaluation_run_id,
        household_id=HH,
        profile_id=profile.profile_id,
        person_id=profile.person_id,
        call_site=CallSite.R2,
        prompt_version="12-v2.4",
        identity_status=IdentityStatus.CONFIRMED,
        identity_anchors_used=list(anchors),
        outcome=RunOutcome.completed,
        claims=claims,
        claims_returned=len(claims),
        cache_key=f"{profile.profile_id}|r2",
        completed_at=NOW,
    )


def _triage_run(profile: PersonProfile, verdict: FootprintVerdict) -> ResearchRunRecord:
    return ResearchRunRecord(
        run_id=RunId(f"run-r1-{profile.person_id}"),
        household_id=HH,
        profile_id=profile.profile_id,
        person_id=profile.person_id,
        call_site=CallSite.R1,
        prompt_version="12-v2.4",
        identity_status=IdentityStatus.CONFIRMED,
        footprint_verdict=verdict,
        outcome=RunOutcome.completed,
        claims=[],
        claims_returned=0,
        cache_key=f"{profile.profile_id}|r1",
        completed_at=NOW,
    )


def _evaluation(
    run_id: EvaluationRunId,
    execution: str,
    profile: str,
    *,
    search_backend: str | None = None,
    search_mode: str | None = None,
    panel_enabled: bool = False,
    routes_missing_r2: bool = False,
    route_backends: dict[str, str] | None = None,
) -> EvaluationRun:
    return EvaluationRun(
        run_id=run_id,
        seed_revision_id=SEED_REVISION,
        mode=EvaluationRunMode.full,
        snapshot=_snapshot(
            execution,
            profile,
            search_backend=search_backend,
            search_mode=search_mode,
            panel_enabled=panel_enabled,
            routes_missing_r2=routes_missing_r2,
            route_backends=route_backends,
        ),
        preflight_fingerprint="0" * 64,
    )


class _Cohort:
    """One household with two profiled adults, wired the way a real cohort arrives.

    ``store`` is a parameter so the CLI test can wire this fixture onto the *same* store the
    command will open through its config entry point: the command has to read what a real run
    left behind, not a store the test handed it directly.
    """

    def __init__(self, store: InMemoryStore | None = None) -> None:
        self.store = store if store is not None else InMemoryStore()
        self.store.create_household(
            HH,
            "Duncan / Renata household",
            people=[
                Person(
                    person_id=PersonId("duncan"),
                    household_id=HH,
                    full_name="Duncan Rutledge",
                    kind=PersonKind.candidate,
                ),
                Person(
                    person_id=PersonId("renata"),
                    household_id=HH,
                    full_name="Renata Rutledge",
                    kind=PersonKind.household_member,
                ),
            ],
        )
        self.store.create_subject(
            EvaluationSubject(subject_id=SUBJECT, display_name="Duncan Rutledge")
        )
        self.store.append_seed_revision(_seed_revision())
        self.duncan = self.store.instantiate_profile(_profile("duncan", "Duncan Rutledge"))
        self.renata = self.store.instantiate_profile(_profile("renata", "Renata Rutledge"))

    def evaluation(
        self,
        key: str,
        execution: str = "local",
        profile: str = "medium",
        **snapshot_kwargs: object,
    ) -> EvaluationRunId:
        run_id = EvaluationRunId(f"eval-{key}")
        self.store.create_evaluation_run(_evaluation(run_id, execution, profile, **snapshot_kwargs))
        return run_id

    def research(
        self,
        profile: PersonProfile,
        *,
        education: ResearchEducation | None = None,
        anchors: list[str],
        evaluation_run_id: EvaluationRunId | None,
        footprint: FootprintVerdict | None = FootprintVerdict.substantial,
    ) -> None:
        if footprint is not None:
            self.store.persist(_triage_run(profile, footprint))
        run = _deep_run(
            profile, education=education, anchors=anchors, evaluation_run_id=evaluation_run_id
        )
        plan = plan_profile_mapping(
            run,
            profile=profile,
            profile_slots=self.store.slots_for_profile(HH, profile.person_id),
            snapshot=self.store.snapshot(HH),
            facts=self.store.facts_for(HH),
            config=CONFIG,
        )
        plan.commit(self.store)
        self.store.persist(run.model_copy(update={"claims": apply_plan_to_claims(run, plan)}))


@pytest.fixture
def cohort() -> _Cohort:
    return _Cohort()


def test_the_producer_builds_a_measured_number_from_a_finished_cohort(cohort) -> None:
    """#320's whole point: the machinery had no producer and therefore no number."""
    evaluation = cohort.evaluation("local")
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=evaluation,
    )
    cohort.research(cohort.renata, anchors=RENATA_ANCHORS, evaluation_run_id=evaluation)

    measured = measure_cohort(cohort.store, [HH], cohort_label="two-adult fixture")

    assert measured.excluded == ()
    assert measured.profiles_considered == 2
    coverage = measured.coverage
    assert coverage.profiles == 2
    assert coverage.households == 1
    assert coverage.records == 1
    assert coverage.profiles_with_records == 1
    assert coverage.profiles_with_no_records == 1
    assert coverage.institutions_named == 1
    assert coverage.profiles_by_route == {ExecutionRoute.local: 2}


def test_a_profiles_records_are_its_own_and_never_the_households(cohort) -> None:
    """ADR-0023 §5. Both adults hold a degree; neither outcome carries the other's.

    ``ProfileEducationOutcome.__post_init__`` refuses a record attached to another person,
    so a producer that handed a household's records over wholesale would raise — the correct
    failure and still a failure. The filter is here, and this asserts it rather than the
    contract's refusal.
    """
    evaluation = cohort.evaluation("local")
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=evaluation,
    )
    cohort.research(
        cohort.renata,
        education=_education(
            "Bucknell University", "the Tamarack Capital page names Renata Rutledge"
        ),
        anchors=RENATA_ANCHORS,
        evaluation_run_id=evaluation,
    )

    measured = measure_cohort(cohort.store, [HH], cohort_label="two degrees")

    by_person = {outcome.person_id: outcome for outcome in measured.outcomes}
    assert len(by_person) == 2
    assert [detail.institution_key for detail in by_person[PersonId("duncan")].details] == [
        "harvard-college"
    ]
    assert [detail.institution_key for detail in by_person[PersonId("renata")].details] == [
        "bucknell-university"
    ]
    assert measured.coverage.institutions_named == 2


def test_an_identity_refusal_is_counted_against_the_profile_that_refused_it(cohort) -> None:
    """#320 called this "the hard one" — and it is answerable with no new column (#321).

    A refused record names **no** person, because giving it one would accept the schooling
    onto the profile the sources did not tie it to. The run is the link: a profile pass's run
    names its profile, so "how many did this adult's research refuse" is answerable from what
    the store already holds.
    """
    evaluation = cohort.evaluation("local")
    cohort.research(
        cohort.duncan,
        education=_education(
            "Bucknell University", "the Tamarack Capital page names Renata Rutledge"
        ),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=evaluation,
    )
    cohort.research(cohort.renata, anchors=RENATA_ANCHORS, evaluation_run_id=evaluation)

    measured = measure_cohort(cohort.store, [HH], cohort_label="one refusal")

    by_person = {outcome.person_id: outcome for outcome in measured.outcomes}
    duncan = by_person[PersonId("duncan")]
    renata = by_person[PersonId("renata")]
    assert duncan.identity_refusals == 1
    assert duncan.outcome is EducationOutcome.refused_identity_not_anchored
    # And it is not attributed to the other adult, whose own pass refused nothing.
    assert renata.identity_refusals == 0
    assert renata.outcome is EducationOutcome.not_found
    assert measured.coverage.identity_refusals == 1
    assert measured.coverage.profiles_refused_on_identity == 1
    # The refusal record really is the household-attached, payload-less one.
    (record,) = cohort.store.evidence_records_for(HH, category=ClaimCategory.education)
    assert record.attachment_reason == IDENTITY_REFUSAL_REASON
    assert record.person_id is None


def test_a_profile_with_no_r1_run_is_excluded_and_never_read_as_none_found(cohort) -> None:
    """The store's own docstring made this the producer's sharpest trap.

    ``None`` means "no such run has been made", never "no footprint". Defaulting it to
    ``none_found`` would file an untriaged profile in the *unresearchable, no education* cell
    of the missingness cross-tab — the one output that absorbs the mistake silently, and the
    one #259 reads to decide whether coverage skews toward published bios.
    """
    evaluation = cohort.evaluation("local")
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=evaluation,
    )
    cohort.research(
        cohort.renata, anchors=RENATA_ANCHORS, evaluation_run_id=evaluation, footprint=None
    )

    measured = measure_cohort(cohort.store, [HH], cohort_label="one untriaged")

    assert [row.reason for row in measured.excluded] == ["no_footprint_verdict"]
    assert [row.display_name for row in measured.excluded] == ["Renata Rutledge"]
    # She is in no cell of any table, rather than in the wrong one.
    assert measured.coverage.profiles == 1
    assert sum(measured.coverage.missingness_by_researchability.values()) == 1
    assert measured.coverage.missingness_by_researchability[(False, False)] == 0


def test_a_profile_with_no_deep_pass_is_excluded_rather_than_counted_as_not_found(
    cohort,
) -> None:
    """The education target was never asked, so there is no answer to report as absent."""
    evaluation = cohort.evaluation("local")
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=evaluation,
    )
    cohort.store.persist(_triage_run(cohort.renata, FootprintVerdict.thin))

    measured = measure_cohort(cohort.store, [HH], cohort_label="one unresearched")

    assert [row.reason for row in measured.excluded] == ["no_deep_research_run"]
    assert measured.coverage.profiles == 1


def test_stored_evidence_stays_visible_when_route_metadata_is_missing(cohort) -> None:
    """#308 S2: imported/retained education is not erased by a missing R2 route."""
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=cohort.evaluation("local"),
    )
    # Simulate a retained import whose historical R2 receipt was unavailable: evidence stays
    # stored while the route view must refuse to invent a run for it.
    cohort.store.research_runs.pop(RunId("run-r2-duncan"))
    cohort.store.persist(_triage_run(cohort.renata, FootprintVerdict.substantial))
    report = build_education_coverage_report(cohort.store, [HH, HH], cohort_label="stored-first")

    assert report.manifest.effective_owner_count == 2
    assert len(report.stored_profiles) == 2
    assert report.stored_profiles_with_evidence == 1
    duncan = next(row for row in report.stored_profiles if row.person_id == PersonId("duncan"))
    assert duncan.has_usable_evidence is True
    assert duncan.missing_r2 is True
    assert {row.reason for row in report.route_coverage.excluded} == {"no_deep_research_run"}
    assert report.reconcile() == ()
    rendered = coverage_report_with_stored_evidence(report)
    assert "## Stored-evidence coverage" in rendered
    payload = json.loads(report.to_json_bytes())
    assert payload["stored_evidence"]["denominator"] == 2
    assert payload["route_comparable"]["excluded"] == 2
    assert "Duncan Rutledge" not in report.to_json_bytes().decode()


def test_stored_coverage_uses_the_effective_education_record(cohort) -> None:
    """A correction replaces its predecessor; it must not double-count stored coverage."""
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=cohort.evaluation("local"),
    )
    [predecessor] = cohort.store.evidence_records_for(HH, category=ClaimCategory.education)
    cohort.store.append_evidence_record(
        predecessor.model_copy(
            update={
                "record_id": EvidenceRecordId("evidence-" + "f" * 64),
                "claim_id": ClaimId("claim-duncan-correction"),
                "supersedes_record_id": predecessor.record_id,
            }
        )
    )

    report = build_education_coverage_report(cohort.store, [HH], cohort_label="effective")

    duncan = next(row for row in report.stored_profiles if row.person_id == PersonId("duncan"))
    assert len(cohort.store.evidence_records_for(HH, category=ClaimCategory.education)) == 2
    assert duncan.record_count == 1
    assert report.route_coverage.outcomes[0].records == (
        cohort.store.evidence_records_for(HH, category=ClaimCategory.education)[1],
    )


def test_a_run_with_no_frozen_snapshot_is_excluded_rather_than_route_labelled(cohort) -> None:
    """#304's rule as a producer behaviour: the route is carried or the profile is left out.

    Defaulting to remote mislabels a $0 local run and defaulting to local mislabels a paid
    production one, so there is no safe direction to guess in — and the number outlives the
    guess.
    """
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=None,
    )
    cohort.research(
        cohort.renata, anchors=RENATA_ANCHORS, evaluation_run_id=cohort.evaluation("local")
    )

    measured = measure_cohort(cohort.store, [HH], cohort_label="one unrouted")

    assert [row.reason for row in measured.excluded] == ["no_execution_snapshot"]
    assert measured.coverage.profiles_by_route == {ExecutionRoute.local: 1}


def test_an_all_excluded_route_subset_does_not_claim_the_roster_is_empty(cohort) -> None:
    """A real roster with no frozen snapshots has unavailable route coverage, not no adults."""
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=None,
    )
    cohort.research(cohort.renata, anchors=RENATA_ANCHORS, evaluation_run_id=None)

    measured = measure_cohort(cohort.store, [HH], cohort_label="unavailable route subset")
    report = cohort_report_markdown(measured)

    assert len(measured.outcomes) == 0
    assert len(measured.excluded) == 2
    assert "**Execution route:** unavailable — 0 of 2 live profiled adults" in report
    assert "this cohort contains no profiled adults" not in report


def test_a_snapshot_without_backend_is_measured_as_unknown_not_excluded(cohort) -> None:
    """Historic snapshots without backend metadata remain in the denominator."""
    evaluation = cohort.evaluation("unknown", execution="local")
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=evaluation,
    )
    cohort.research(
        cohort.renata,
        anchors=RENATA_ANCHORS,
        evaluation_run_id=evaluation,
    )

    measured = measure_cohort(cohort.store, [HH], cohort_label="historic backend metadata")

    assert len(measured.outcomes) == 2
    assert measured.coverage.profiles_by_backend == {UNKNOWN_SEARCH_BACKEND: 2}
    assert all(outcome.search_backend == UNKNOWN_SEARCH_BACKEND for outcome in measured.outcomes)


def test_producer_carries_r1_r2_r4_and_panel_provenance_from_one_snapshot(cohort) -> None:
    evaluation = cohort.evaluation(
        "all-provenance",
        execution="remote",
        profile="low",
        panel_enabled=True,
        route_backends={
            "research_r1": "gateway_web_plugin",
            "research_r2": "provider_native",
            "research_r2_panel": "anthropic_web_search",
            "research_r4": "brave",
        },
    )
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=evaluation,
    )

    measured = measure_cohort(cohort.store, [HH], cohort_label="all provenance")

    outcome = measured.outcomes[0]
    assert outcome.search_backend == "provider_native"
    assert outcome.search_backend_recognised is True
    assert outcome.panel_search_backend == "anthropic_web_search"
    assert outcome.route_backends == {
        "research_r1": "gateway_web_plugin",
        "research_r2": "provider_native",
        "research_r4": "brave",
    }


def test_a_cohort_split_across_routes_arrives_already_split(cohort) -> None:
    """#308 authorizes the remote fallback mid-run, so one cohort can span two routes.

    The route is carried per profile for exactly this case. A scalar would have silently
    mislabelled half the cohort as whichever route it started on.
    """
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=cohort.evaluation("local"),
    )
    cohort.research(
        cohort.renata,
        anchors=RENATA_ANCHORS,
        evaluation_run_id=cohort.evaluation("fallback", execution="remote", profile="medium"),
    )

    measured = measure_cohort(cohort.store, [HH], cohort_label="mixed route")

    assert measured.coverage.profiles_by_route == {
        ExecutionRoute.local: 1,
        ExecutionRoute.remote_medium: 1,
    }
    assert measured.coverage.is_mixed_route is True
    assert set(measured.coverage.search_backends) == {
        UNKNOWN_SEARCH_BACKEND,
    }
    report = cohort_report_markdown(measured)
    assert f"{PROVENANCE_LINE_PREFIX} mixed" in report


def test_a_retired_profile_is_not_measured_twice_as_itself_and_its_successor(cohort) -> None:
    """``person_profile`` is append-only, so a repair retires a profile without removing it.

    Measuring the tombstoned row would count one person twice and inflate the "no education"
    denominator with somebody who is not a research subject at all (ADR-0024 §1/§2).
    """
    evaluation = cohort.evaluation("local")
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=evaluation,
    )
    cohort.research(cohort.renata, anchors=RENATA_ANCHORS, evaluation_run_id=evaluation)
    before = measure_cohort(cohort.store, [HH], cohort_label="before repair")

    cohort.store.supersede_profile(
        _supersession(cohort.renata.profile_id, cohort.duncan.profile_id)
    )
    after = measure_cohort(cohort.store, [HH], cohort_label="after repair")

    assert before.profiles_considered == 2
    assert after.profiles_considered == 1
    assert [outcome.person_id for outcome in after.outcomes] == [PersonId("duncan")]


def _supersession(superseded: ProfileId, successor: ProfileId):
    from mip_contracts.person_profile import ProfileSupersession

    return ProfileSupersession(
        superseded_profile_id=superseded,
        successor_profile_id=successor,
        repair_kind="merge",
        operator="Test Operator",
        reason="issue #320 fixture: the duplicate record is the same member",
        disposition_ref="operator:issue-320-fixture",
        repaired_at=NOW,
    )


# --- the report -------------------------------------------------------------------------


def test_the_report_states_what_it_does_not_cover_before_it_states_any_number(cohort) -> None:
    """The denominator has to be honest, and the caveat has to arrive before the tables.

    A coverage table read after the numbers is read after the reader has formed a view of
    them. This is the same argument the §5.2 lede already makes for itself, applied to the
    exclusions #320 introduces.
    """
    evaluation = cohort.evaluation("local")
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=evaluation,
    )
    cohort.research(
        cohort.renata, anchors=RENATA_ANCHORS, evaluation_run_id=evaluation, footprint=None
    )

    report = cohort_report_markdown(
        measure_cohort(cohort.store, [HH], cohort_label="one untriaged")
    )

    note = "**This number covers 1 of 2 live profiled adults in the cohort.**"
    assert note in report
    assert report.index(note) < report.index("## Coverage")
    # And the exclusion is named rather than only counted, so it can be acted on.
    assert "## Profiles this measurement does not cover" in report
    assert "Renata Rutledge" in report
    assert EXCLUSION_REASONS["no_footprint_verdict"] in report


def test_a_fully_measured_cohort_renders_the_pre_320_document_unchanged(cohort) -> None:
    """No exclusions means no note and no section: what #256 froze stays what #256 froze."""
    from mip_contracts.education_projection import coverage_report_markdown

    evaluation = cohort.evaluation("local")
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=evaluation,
    )
    cohort.research(cohort.renata, anchors=RENATA_ANCHORS, evaluation_run_id=evaluation)
    measured = measure_cohort(cohort.store, [HH], cohort_label="complete")

    assert cohort_report_markdown(measured) == coverage_report_markdown(
        measured.coverage, cohort_label="complete"
    )


def test_the_producer_writes_nothing(cohort) -> None:
    """Read-only against the store, asserted rather than declared (#320's first rail).

    ``mypy`` already rejects a writer here — the module is typed against a protocol with six
    reads and no writer — and this is the runtime half: the store's whole readable surface is
    identical before and after.
    """
    evaluation = cohort.evaluation("local")
    cohort.research(
        cohort.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=evaluation,
    )
    cohort.research(cohort.renata, anchors=RENATA_ANCHORS, evaluation_run_id=evaluation)

    def _readable_state() -> tuple[object, ...]:
        return (
            cohort.store.evidence_records_for(HH),
            cohort.store.profiles_for_household(HH),
            cohort.store.facts_for(HH),
            cohort.store.slots_for_profile(HH, PersonId("duncan")),
            cohort.store.slots_for_profile(HH, PersonId("renata")),
        )

    before = _readable_state()
    cohort_report_markdown(measure_cohort(cohort.store, [HH], cohort_label="read only"))

    assert _readable_state() == before


def test_the_in_memory_store_satisfies_the_producers_read_protocol(cohort) -> None:
    """The protocol is the contract, so a store that cannot answer it fails here.

    Typed rather than probed for with ``getattr`` in the module itself; this is the runtime
    confirmation that the store the CLI actually hands it does implement the six reads.
    """
    assert isinstance(cohort.store, EducationCoverageStore)


def test_an_unlabelled_cohort_is_refused(cohort) -> None:
    """A number with no cohort cannot be told apart from any other (#256 §5.2)."""
    with pytest.raises(ValueError, match="reported against the cohort it measured"):
        measure_cohort(cohort.store, [HH], cohort_label="   ")


# --- the command ------------------------------------------------------------------------


def test_the_cli_renders_the_report_and_reports_what_it_could_not_measure(
    tmp_path, monkeypatch
) -> None:
    """``mip education-coverage`` end to end, through the real composition root.

    The exit code is part of the answer: ``0`` measured everybody, ``3`` measured some and
    named the rest, ``2`` measured nobody. An operator scripting the #308 run needs to be
    able to tell "the cohort is complete" from "the cohort has holes" without parsing prose.
    """
    import io

    import fixture_store

    from mip_orchestrator.cli import main

    store = fixture_store.reset()
    built = _Cohort(store)
    evaluation = built.evaluation("local")
    built.research(
        built.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=evaluation,
    )
    built.research(
        built.renata, anchors=RENATA_ANCHORS, evaluation_run_id=evaluation, footprint=None
    )

    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text('runtime:\n  store: "fixture_store:shared_store"\n')
    out = io.StringIO()
    code = main(
        [
            "--config",
            "config.yaml",
            "education-coverage",
            str(HH),
            "--cohort-label",
            "issue-320 fixture cohort",
            "--output",
            "report.md",
        ],
        out=out,
    )

    # 3, not 0: the cohort has a hole and the exit code says so.
    assert code == 3
    printed = out.getvalue()
    assert "measured     1 of 2 live profiled adults" in printed
    assert "not measured Renata Rutledge" in printed
    document = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert document.startswith("# Issue #256 education coverage — issue-320 fixture cohort")
    assert "**This number covers 1 of 2 live profiled adults in the cohort.**" in document
    assert f"{PROVENANCE_LINE_PREFIX} `local`" in document
    assert document.count("NOT measured coverage") == 1
    assert "current configuration would label new runs: `unknown`" in document
    assert "`unknown` · 1 profile (backend metadata missing)" in document
    assert document.index("Current configuration preview") > document.index(
        "**This number covers 1 of 2 live profiled adults in the cohort.**"
    )
    assert document.index("Current configuration preview") < document.index("## Coverage")
    assert "backend unknown       1 profile (snapshot metadata missing)" in printed
    artifact = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert artifact["report_version"] == "308-s2-v1"
    assert artifact["stored_evidence"]["denominator"] == 2


def test_the_cli_reports_unrecognised_backend_profiles_in_summary(tmp_path, monkeypatch) -> None:
    """Raw historic backend labels remain visible in the operator summary."""
    import io

    import fixture_store

    from mip_orchestrator.cli import main

    store = fixture_store.reset()
    built = _Cohort(store)
    evaluation = built.evaluation(
        "unrecognised", execution="remote", profile="low", search_backend="brave"
    )
    built.research(
        built.duncan,
        education=_education("Harvard College", "the Halyard Robotics bio names Duncan Rutledge"),
        anchors=DUNCAN_ANCHORS,
        evaluation_run_id=evaluation,
    )
    built.research(built.renata, anchors=RENATA_ANCHORS, evaluation_run_id=evaluation)

    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text('runtime:\n  store: "fixture_store:shared_store"\n')
    out = io.StringIO()
    code = main(
        [
            "--config",
            "config.yaml",
            "education-coverage",
            str(HH),
            "--cohort-label",
            "issue-318 unrecognised fixture",
        ],
        out=out,
    )

    assert code == 0
    assert "backend unrecognised  2 profiles (raw labels retained)" in out.getvalue()


def test_current_configuration_preview_uses_the_loaded_profile_config() -> None:
    """The preview follows the selected loaded profile, independently of measured rows."""
    from mip_orchestrator.config_io import load_config

    config, _runtime, components = load_config(REPO_ROOT / "config.yaml", llm_cost_profile="low")

    assert current_configuration_backend_label(config, components["llm"]) == (
        "gateway_web_plugin",
        True,
    )


def test_the_cli_refuses_a_cohort_that_names_a_household_twice(tmp_path, monkeypatch) -> None:
    """A repeat would double every count that household contributes.

    Refused rather than folded: silently collapsing it would hide an operator's slip in the
    one place — the cohort list — where a slip changes the number.
    """
    import io

    import fixture_store

    from mip_orchestrator.cli import main

    fixture_store.reset()
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text('runtime:\n  store: "fixture_store:shared_store"\n')
    out = io.StringIO()
    code = main(
        [
            "--config",
            "config.yaml",
            "education-coverage",
            str(HH),
            str(HH),
            "--cohort-label",
            "doubled",
        ],
        out=out,
    )

    assert code == 1
    assert "named twice in this cohort" in out.getvalue()


def test_coverage_cli_reaches_the_live_dsn_refusal_before_opening_a_store(
    monkeypatch, tmp_path
) -> None:
    """The S3 live read accepts only an inline DSN in a clean process."""
    import io

    from mip_orchestrator.cli.education import cmd_education_coverage
    from mip_orchestrator.education_inventory import LiveDsnInEnvironment

    monkeypatch.setenv("MIP_PG_DSN", "postgresql://example.invalid/live")
    args = type(
        "CoverageArgs",
        (),
        {
            "dsn": "postgresql://example.invalid/inline",
            "config": "config.yaml",
            "household": [str(HH)],
            "cohort_label": "test",
            "output": str(tmp_path / "coverage.md"),
        },
    )()
    with pytest.raises(LiveDsnInEnvironment):
        cmd_education_coverage(args, io.StringIO())
