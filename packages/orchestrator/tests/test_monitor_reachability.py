from __future__ import annotations

import inspect
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mip_contracts.adoption import CandidateSubjectKind
from mip_contracts.config import AppConfig
from mip_contracts.domain import Person
from mip_contracts.enums import (
    AnchorKind,
    CallSite,
    IdentityStatus,
    MonitorRoute,
    PersonKind,
    RunOutcome,
    TimeBasis,
)
from mip_contracts.ids import HouseholdId, Money, PersonId, ProfileId, RunId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
)
from mip_contracts.research import ResearchRunRecord, ResearchSeed
from mip_contracts.retrieval import AdmittedRetrievalResult, DateBasis, RetrievedSource
from mip_contracts.route_comparison import RouteArm, RoutePolicyPayload
from mip_contracts.testing import InMemoryStore
from mip_contracts.watch import AnchorIndexRow, MonitorRoutePolicy, MonitorSubject
from mip_orchestrator import cadence
from mip_orchestrator import monitor as monitor_module
from mip_orchestrator.budget import BudgetBook
from mip_orchestrator.composition import Composition
from mip_orchestrator.monitor import (
    R4MonitorProbe,
    RetrievalMonitorProbe,
    eligible_subjects,
    resolve_monitor_route_policy,
)

NOW = datetime(2026, 9, 10, 3, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[3]


def test_cadence_dispatches_monitor_scheme_before_rss_transport_construction() -> None:
    source = inspect.getsource(cadence._poll_feeds)
    monitor_branch = source.index('scheme.casefold() == "monitor"')
    monitor_dispatch = source.index("mip_orchestrator.monitor:run_monitor_cycle")
    rss_transport = source.index("composition.runtime.feed_transport")
    assert monitor_branch < monitor_dispatch < rss_transport


def test_composition_monitor_probe_resolves_only_the_recorded_route_factory(monkeypatch) -> None:
    calls: list[str] = []

    class Factory:
        def __init__(self, *, composition):
            calls.append("constructed")
            self.composition = composition

    monkeypatch.setattr(
        "mip_orchestrator.composition.load_entrypoint",
        lambda reference: calls.append(reference) or Factory,
    )
    composition = SimpleNamespace(
        runtime=SimpleNamespace(
            monitor_r4_probe="fixture:R4",
            monitor_retrieval_probe="fixture:Retrieval",
        )
    )

    probe = Composition.monitor_probe(composition, MonitorRoute.R4)

    assert probe.composition is composition
    assert calls == ["fixture:R4", "constructed"]


def test_r4_budget_guard_precedes_sweep_resolution(monkeypatch) -> None:
    config = AppConfig.model_validate({"budgets": {"monitor": "0.75"}})
    subject = SimpleNamespace(household_id=HouseholdId("hh-budget"))
    composition = SimpleNamespace(
        config=config,
        budgets=BudgetBook(per_record_ceiling=Money("0.10")),
        runtime=SimpleNamespace(watch_sweep="fixture:sweep"),
        store=object(),
        llm=object(),
        gates=object(),
    )
    resolved: list[str] = []
    monkeypatch.setattr(
        "mip_orchestrator.monitor.load_entrypoint",
        lambda reference: resolved.append(reference),
    )

    with pytest.raises(Exception, match="per-record ceiling"):
        R4MonitorProbe(composition=composition).probe(subject, now=NOW)
    assert resolved == []


def test_r4_probe_reaches_configured_sweep_and_monitor_normalizer(monkeypatch) -> None:
    subject = MonitorSubject(
        household_id=HouseholdId("hh-r4"),
        person_id=PersonId("person-r4"),
        profile_id=ProfileId("profile-r4"),
        seed=ResearchSeed("Casey R4", None, "Alderbrook", "adult", "R4 Capital"),
        anchor_kinds=(AnchorKind.name_variant, AnchorKind.employer),
    )
    run = ResearchRunRecord(
        run_id=RunId("run-r4-monitor"),
        household_id=subject.household_id,
        profile_id=subject.profile_id,
        person_id=subject.person_id,
        call_site=CallSite.R4,
        prompt_version="12-v2.8",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        cache_key="monitor-r4",
        cost=Decimal("0.12"),
    )
    calls: list[object] = []

    def sweep(rotation, **kwargs):
        calls.append((rotation, kwargs["clock"]()))
        return [run]

    from mip_watch.monitor import normalise_research_run

    monkeypatch.setattr(
        "mip_orchestrator.monitor.load_entrypoint",
        lambda reference: sweep if reference == "fixture:sweep" else normalise_research_run,
    )
    composition = SimpleNamespace(
        config=AppConfig.model_validate({"budgets": {"monitor": "0.75"}}),
        budgets=BudgetBook(per_record_ceiling=Money("5.00")),
        runtime=SimpleNamespace(watch_sweep="fixture:sweep"),
        store=object(),
        llm=object(),
        gates=object(),
    )

    result = R4MonitorProbe(composition=composition).probe(subject, now=NOW)

    assert calls == [([subject.household_id], NOW)]
    assert result.receipt_refs == ("run-r4-monitor",)
    assert result.cost == Decimal("0.12")


def test_retrieval_probe_preserves_admitted_source_time_truth() -> None:
    subject = MonitorSubject(
        household_id=HouseholdId("hh-retrieval"),
        person_id=PersonId("person-retrieval"),
        profile_id=ProfileId("profile-retrieval"),
        seed=ResearchSeed("Casey Retrieval", None, "Alderbrook", "adult", "Retrieval Capital"),
        anchor_kinds=(AnchorKind.name_variant, AnchorKind.employer),
    )
    admitted = AdmittedRetrievalResult(
        sources=(
            RetrievedSource(
                url="https://example.test/retrieval",
                title="Casey Retrieval appointed",
                published_at=date(2026, 9, 8),
                date_basis=DateBasis.stated,
            ),
        )
    )
    composition = SimpleNamespace(
        config=AppConfig.model_validate({"budgets": {"monitor": "0.75"}}),
        budgets=BudgetBook(per_record_ceiling=Money("5.00")),
    )
    probe = RetrievalMonitorProbe(
        composition=composition,
        executor=lambda _subject, _now: ((admitted,), ("batch-monitor",), Money("0.10")),
    )

    result = probe.probe(subject, now=NOW)

    assert result.observations[0].route is MonitorRoute.RETRIEVAL
    assert result.observations[0].published_at == datetime(2026, 9, 8, tzinfo=UTC)
    assert result.observations[0].time_basis is TimeBasis.published_stated


def test_retrieval_probe_builds_every_checked_in_repeat_for_an_adopted_route(
    monkeypatch,
) -> None:
    """The #430 retrieval/cascade route consumes the repository's repeats=2 contract."""

    subject = MonitorSubject(
        household_id=HouseholdId("hh-retrieval-repeats"),
        person_id=PersonId("person-retrieval-repeats"),
        profile_id=ProfileId("profile-retrieval-repeats"),
        seed=ResearchSeed("Casey Repeat", None, "Alderbrook", "adult", "Repeat Capital"),
        anchor_kinds=(AnchorKind.name_variant, AnchorKind.employer),
    )
    captured: dict[str, Any] = {}
    real_load_entrypoint = monitor_module.load_entrypoint

    def execute_manifest(**kwargs):
        captured.update(kwargs)
        return (), ("batch-monitor-repeats",), Money("0.02")

    def load(reference: str):
        if reference == "mip_orchestrator.monitor:_execute_monitor_manifest":
            return execute_manifest
        return real_load_entrypoint(reference)

    monkeypatch.setattr(monitor_module, "load_entrypoint", load)
    composition = SimpleNamespace(config_path=ROOT / "config.yaml")

    result = RetrievalMonitorProbe(composition=composition)._execute_subject(subject, NOW)

    manifest = captured["manifest"]
    retrieval_config = captured["retrieval_config"]
    assert retrieval_config.limits.repeats == 2
    assert manifest.repeat_count == 2
    assert [row.repeat_ordinal for row in manifest.requests] == [1, 2]
    assert result == ((), ("batch-monitor-repeats",), Money("0.02"))


def test_retrieval_manifest_looks_up_x20_policy_by_its_id_not_route_version(
    monkeypatch,
) -> None:
    looked_up: list[str] = []
    subject = MonitorSubject(
        household_id=HouseholdId("hh-retrieval-policy"),
        person_id=PersonId("person-retrieval-policy"),
        profile_id=ProfileId("profile-retrieval-policy"),
        seed=ResearchSeed("Casey Policy", None, "Alderbrook", "adult", "Policy Capital"),
        anchor_kinds=(AnchorKind.name_variant, AnchorKind.employer),
    )

    class RetrievalStore:
        def active_policy(self, policy_id: str):
            looked_up.append(policy_id)
            return None

        def close(self) -> None:
            return

    retrieval_store = RetrievalStore()

    class StoreType:
        @staticmethod
        def connect():
            return retrieval_store

    def load(reference: str):
        assert reference == "mip_store.retrieval_postgres:PostgresRetrievalStore"
        return StoreType

    monkeypatch.setattr(monitor_module, "load_entrypoint", load)
    composition = SimpleNamespace(
        config=AppConfig.model_validate(
            {"watch": {"monitor": {"retrieval_execution_policy_id": "monitor-x20-policy-7"}}}
        ),
        monitor_route_policy=lambda: MonitorRoutePolicy(
            route=MonitorRoute.R4_THEN_RETRIEVAL,
            policy_version="research-route-policy-1.0.0",
            recorded_by="#430 adoption",
            evidence_ref="adoption:fixture",
        ),
    )

    with pytest.raises(ValueError, match="execution policy is unavailable"):
        monitor_module._execute_monitor_manifest(
            composition=composition,
            subject=subject,
            manifest=object(),
            retrieval_config=object(),
            execute=lambda *_args, **_kwargs: {},
            now=NOW,
        )

    assert looked_up == ["monitor-x20-policy-7"]
    assert looked_up != ["research-route-policy-1.0.0"]


def test_eligible_subjects_reads_latest_confirmed_run_effective_owner_and_fresh_anchors() -> None:
    store = InMemoryStore()
    household = HouseholdId("hh-eligible")
    person = PersonId("person-eligible")
    profile = ProfileId("profile-eligible")
    store.create_household(
        household,
        "Eligible Household",
        people=[
            Person(
                person_id=person,
                household_id=household,
                full_name="Casey Eligible",
                kind=PersonKind.member,
            )
        ],
    )
    store.instantiate_profile(
        PersonProfile(
            profile_id=profile,
            household_id=household,
            person_id=person,
            display_name="Casey Eligible",
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref="fixture:eligible",
            instantiated_at=NOW,
        )
    )
    store.record_profile_research_posture(
        str(profile), ProfileResearchPosture.confirmed, attempted_at=NOW
    )
    store.persist(
        ResearchRunRecord(
            run_id=RunId("run-eligible-latest"),
            household_id=household,
            profile_id=profile,
            person_id=person,
            call_site=CallSite.R2,
            prompt_version="12-v2.8",
            identity_status=IdentityStatus.CONFIRMED,
            outcome=RunOutcome.completed,
            cache_key="eligible-latest",
            started_at=NOW,
            completed_at=NOW,
        )
    )
    store.replace_anchor_index(
        [
            AnchorIndexRow(
                person_id=person,
                household_id=household,
                anchor_kind=AnchorKind.name_variant,
                value_normalized="casey eligible",
                confirmed_at=NOW.date(),
            ),
            AnchorIndexRow(
                person_id=person,
                household_id=household,
                anchor_kind=AnchorKind.employer,
                value_normalized="eligible capital",
                confirmed_at=NOW.date(),
            ),
        ]
    )

    subjects = eligible_subjects(store, AppConfig(), NOW)

    assert len(subjects) == 1
    assert subjects[0].profile_id == profile
    assert set(subjects[0].anchor_kinds) == {AnchorKind.name_variant, AnchorKind.employer}

    store.persist(
        ResearchRunRecord(
            run_id=RunId("run-eligible-newer-ambiguous"),
            household_id=household,
            profile_id=profile,
            person_id=person,
            call_site=CallSite.R1,
            prompt_version="retrieval-v1",
            identity_status=IdentityStatus.AMBIGUOUS,
            outcome=RunOutcome.completed,
            cache_key="eligible-newer-ambiguous",
            started_at=NOW.replace(hour=4),
            completed_at=NOW.replace(hour=4),
            ambiguous_candidates=["namesake"],
        )
    )
    assert eligible_subjects(store, AppConfig(), NOW.replace(hour=5)) == ()

    store.persist(
        ResearchRunRecord(
            run_id=RunId("run-eligible-newest-confirmed"),
            household_id=household,
            profile_id=profile,
            person_id=person,
            call_site=CallSite.R1,
            prompt_version="12-v2.8",
            identity_status=IdentityStatus.CONFIRMED,
            outcome=RunOutcome.completed,
            cache_key="eligible-newest-confirmed",
            started_at=NOW.replace(hour=6),
            completed_at=NOW.replace(hour=6),
        )
    )
    replacement_household = HouseholdId("hh-effective-owner")
    replacement_person = PersonId("person-effective-owner")
    store.create_household(
        replacement_household,
        "Effective Owner Household",
        people=[
            Person(
                person_id=replacement_person,
                household_id=replacement_household,
                full_name="Casey Eligible",
                kind=PersonKind.member,
            )
        ],
    )
    store.identity_tombstones[person] = replacement_person
    assert eligible_subjects(store, AppConfig(), NOW.replace(hour=7)) == ()


def test_eligible_subjects_selects_one_household_primary_for_household_scoped_cadence() -> None:
    store = InMemoryStore()
    household = HouseholdId("hh-two-confirmed-profiles")
    people = (
        Person(
            person_id=PersonId("person-primary"),
            household_id=household,
            full_name="Casey Primary",
            kind=PersonKind.member,
        ),
        Person(
            person_id=PersonId("person-household-member"),
            household_id=household,
            full_name="Morgan Household Member",
            kind=PersonKind.household_member,
        ),
    )
    store.create_household(household, "Two confirmed profiles", people=list(people))
    anchors: list[AnchorIndexRow] = []
    for ordinal, person_row in enumerate(people, start=1):
        profile = ProfileId(f"profile-confirmed-{ordinal}")
        store.instantiate_profile(
            PersonProfile(
                profile_id=profile,
                household_id=household,
                person_id=person_row.person_id,
                display_name=person_row.full_name,
                instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
                instantiation_source_ref=f"fixture:confirmed-{ordinal}",
                instantiated_at=NOW,
                is_origin_profile=ordinal == 1,
            )
        )
        store.persist(
            ResearchRunRecord(
                run_id=RunId(f"run-confirmed-{ordinal}"),
                household_id=household,
                profile_id=profile,
                person_id=person_row.person_id,
                call_site=CallSite.R2,
                prompt_version="12-v2.8",
                identity_status=IdentityStatus.CONFIRMED,
                outcome=RunOutcome.completed,
                cache_key=f"confirmed-{ordinal}",
                started_at=NOW,
                completed_at=NOW,
            )
        )
        anchors.extend(
            (
                AnchorIndexRow(
                    person_id=person_row.person_id,
                    household_id=household,
                    anchor_kind=AnchorKind.name_variant,
                    value_normalized=person_row.full_name.casefold(),
                    confirmed_at=NOW.date(),
                ),
                AnchorIndexRow(
                    person_id=person_row.person_id,
                    household_id=household,
                    anchor_kind=AnchorKind.employer,
                    value_normalized=f"employer {ordinal}",
                    confirmed_at=NOW.date(),
                ),
            )
        )
    store.replace_anchor_index(anchors)

    subjects = eligible_subjects(store, AppConfig(), NOW)

    assert [(row.household_id, row.person_id) for row in subjects] == [
        (household, people[0].person_id)
    ]


def test_adopted_issue_430_route_replaces_config_fallback(monkeypatch) -> None:
    payload = RoutePolicyPayload.freeze(
        policy_version="research-route-policy-1.0.0",
        incumbent_arm=RouteArm.D_cascade_direct_then_base,
        selected_arm=RouteArm.E_cascade_direct_then_pro,
        retrieval_tier="pro",
        repeats=2,
        standard_version="v1",
        cohort_ref="a" * 64,
        decision_ref="b" * 64,
    )
    store = InMemoryStore()
    calls: list[tuple[CandidateSubjectKind, str]] = []

    def active(subject_kind, subject_key):
        calls.append((subject_kind, subject_key))
        return SimpleNamespace(
            payload_ref=payload.content_checksum,
            adopted_by_event_id="adoption-event-430",
            disabled=False,
        )

    monkeypatch.setattr(store, "active_adopted_version", active)
    monkeypatch.setattr(
        "mip_orchestrator.monitor._recorded_route_payload",
        lambda payload_ref, _config_path: (
            payload if payload_ref == payload.content_checksum else None
        ),
    )
    fallback = MonitorRoutePolicy(
        route=MonitorRoute.R4,
        policy_version="incumbent-2026-09",
        recorded_by="agent for #93",
        evidence_ref="fixture:fallback",
    )

    policy = resolve_monitor_route_policy(store=store, fallback=fallback, config_path=None)

    assert calls == [(CandidateSubjectKind.research_route, "research_route/person_research")]
    assert policy.route is MonitorRoute.R4_THEN_RETRIEVAL
    assert policy.policy_version == payload.policy_version
    assert policy.evidence_ref == f"adoption:{payload.content_checksum}"
