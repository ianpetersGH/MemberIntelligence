"""X19: equivalent evidence earns equivalent writes through the production standard."""

from __future__ import annotations

import ast
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from mip_contracts.domain import Person
from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    IdentityStatus,
    PersonKind,
    ResearchClaimState,
    RunOutcome,
)
from mip_contracts.evidence_admission import (
    ADMISSION_STANDARD_V1,
    AdmissionCheck,
    AdmissionCheckGroup,
    AdmissionStandard,
)
from mip_contracts.gates import GateVerdict
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, RunId
from mip_contracts.relationships import RelationshipType
from mip_contracts.research import ResearchClaim, ResearchRelationship, ResearchRunRecord
from mip_contracts.testing.memory_store import InMemoryStore
from mip_research.mapper import AppendFact, AttachEvidence, ResolveSlot, plan_mapping
from mip_research.routing import mvp_research_config
from mip_research.service import ResearchPass

HH = HouseholdId("hh-route-neutral")
NOW = datetime(2026, 9, 9, tzinfo=UTC)
CONFIG = mvp_research_config()


def _store() -> InMemoryStore:
    store = InMemoryStore()
    store.create_household(
        HH,
        "Jane and John Doe",
        people=[
            Person(
                person_id=PersonId("jane"),
                household_id=HH,
                full_name="Jane Doe",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=PersonId("john"),
                household_id=HH,
                full_name="John Doe",
                kind=PersonKind.household_member,
            ),
        ],
    )
    return store


def _run(route: CallSite = CallSite.R2, *, run_id: str = "run-neutral") -> ResearchRunRecord:
    return ResearchRunRecord(
        run_id=RunId(run_id),
        household_id=HH,
        call_site=route,
        gateway="fixture",
        prompt_version="12-v2.9",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        started_at=NOW,
        completed_at=NOW,
        cache_key=run_id,
        claims_returned=1,
        claims=[
            ResearchClaim(
                claim_id=ClaimId(f"{run_id}-claim"),
                run_id=RunId(run_id),
                category=ClaimCategory.career,
                state=ResearchClaimState.CONFIRMED,
                claim="Jane Doe founded Example Widgets.",
                source_url="https://example.org/jane",
                source_date=date(2026, 8, 1),
                date_status=DateStatus.dated,
                confidence=ClaimConfidence.high,
                slot="exec_or_founder_role",
            )
        ],
    )


def _plan(store: InMemoryStore, run: ResearchRunRecord):
    return plan_mapping(
        run,
        snapshot=store.snapshot(HH),
        facts=store.facts_for(HH),
        config=CONFIG,
        standard=ADMISSION_STANDARD_V1,
    )


class _PassingGates:
    def review_research(self, _run, _claims) -> GateVerdict:
        return GateVerdict(passed=True, reasons=[], reviewer_model="fixture", at=NOW)


def _pass(store: InMemoryStore, route: CallSite) -> ResearchPass:
    return ResearchPass(household=HH, store=store, llm=None, gates=_PassingGates(), call_site=route)


def test_same_evidence_admits_equally_regardless_of_route() -> None:
    store = _store()
    primary = _plan(store, _run())
    retrieval = _plan(store, _run(CallSite.RETRIEVAL))
    assert primary == retrieval
    assert [type(op) for op in primary.operations] == [AppendFact, ResolveSlot]


@pytest.mark.parametrize("route", [CallSite.R2, CallSite.RETRIEVAL])
def test_admit_run_evidence_reaches_standard_and_maps_open_slot(route: CallSite) -> None:
    store = _store()
    run = _run(route)
    store.persist(run)
    outcome = _pass(store, route).admit_run_evidence(run.run_id, standard=ADMISSION_STANDARD_V1)
    assert outcome.report.slots_resolved == ["exec_or_founder_role"]
    assert outcome.run.claims[0].mapped_slot == "exec_or_founder_role"
    assert len(store.facts_for(HH)) == 1


@pytest.mark.parametrize("route", [CallSite.R2, CallSite.RETRIEVAL])
@pytest.mark.parametrize("status", [IdentityStatus.AMBIGUOUS, IdentityStatus.NOT_FOUND])
def test_unresolved_identity_writes_zero_facts(route: CallSite, status: IdentityStatus) -> None:
    store = _store()
    run = _run(route).model_copy(
        update={
            "identity_status": status,
            "ambiguous_candidates": ["Jane Doe in Boston", "Jane Doe in New York"]
            if status is IdentityStatus.AMBIGUOUS
            else [],
        }
    )
    before = store.snapshot(HH)
    assert _plan(store, run).operations == []
    store.persist(run)
    result = _pass(store, route).admit_run_evidence(run.run_id, standard=ADMISSION_STANDARD_V1)
    assert result.report.slots_resolved == []
    assert result.report.claims_mapped == 0
    assert store.facts_for(HH) == []
    assert store.snapshot(HH).slots == before.slots
    assert result.run.claims[0].quarantine_reason == "identity_not_confirmed"


@pytest.mark.parametrize("route", [CallSite.R2, CallSite.RETRIEVAL])
def test_relative_claim_never_fills_the_subject_slot_on_either_route(route: CallSite) -> None:
    store = _store()
    run = _run(route)
    run = run.model_copy(
        update={
            "claims": [
                run.claims[0].model_copy(update={"claim": "John Doe founded Example Widgets."})
            ]
        }
    )
    plan = _plan(store, run)
    [operation] = plan.operations
    assert isinstance(operation, AttachEvidence)
    assert operation.record.attachment_reason == "claim_attributes_to_relative_not_subject"
    store.persist(run)
    result = _pass(store, route).admit_run_evidence(run.run_id, standard=ADMISSION_STANDARD_V1)
    assert result.report.slots_resolved == []
    assert store.facts_for(HH) == []
    [record] = store.evidence_records_for(HH)
    assert record.person_id is None
    assert record.attachment_reason == "claim_attributes_to_relative_not_subject"


@pytest.mark.parametrize("route", [CallSite.R2, CallSite.RETRIEVAL])
@pytest.mark.parametrize(
    "fields,reason",
    [
        ({"source_url": ""}, "claim_missing_source_url"),
        ({"source_date": None}, "claim_missing_date_field"),
        ({"slot": "regional_property_tie"}, "named_slot_rejects_category"),
    ],
)
def test_invalid_claim_is_denied_on_either_route(
    route: CallSite, fields: dict, reason: str
) -> None:
    store = _store()
    run = _run(route)
    run = run.model_copy(update={"claims": [run.claims[0].model_copy(update=fields)]})
    plan = _plan(store, run)
    assert plan.operations == []
    assert plan.quarantined == [(run.claims[0].claim_id, reason)]


@pytest.mark.parametrize("route", [CallSite.R2, CallSite.RETRIEVAL])
def test_custom_standard_is_enforced_on_the_production_admission_path(route: CallSite) -> None:
    standard = AdmissionStandard(
        version="fixture-extra-check",
        checks=(
            *ADMISSION_STANDARD_V1.checks,
            AdmissionCheck(
                check_id="provenance.fixture_unknown",
                group=AdmissionCheckGroup.provenance,
                description="An unimplemented check must fail closed.",
            ),
        ),
    )
    store = _store()
    run = _run(route)
    store.persist(run)
    result = _pass(store, route).admit_run_evidence(run.run_id, standard=standard)
    assert result.report.slots_resolved == []
    assert result.run.claims[0].quarantine_reason == "provenance.fixture_unknown"
    assert store.facts_for(HH) == []


@pytest.mark.parametrize(
    "routes", [(CallSite.R2, CallSite.RETRIEVAL), (CallSite.RETRIEVAL, CallSite.R2)]
)
def test_same_event_across_routes_creates_one_fact_and_one_corroboration(routes) -> None:
    store = _store()
    for index, route in enumerate(routes):
        run = _run(route, run_id=f"run-{index}")
        store.persist(run)
        pass_ = _pass(store, route)
        pass_.admit_run_evidence(run.run_id, standard=ADMISSION_STANDARD_V1)
        # A finished run cannot be replayed into the write path.
        with pytest.raises(ValueError, match="pending run"):
            pass_.admit_run_evidence(run.run_id, standard=ADMISSION_STANDARD_V1)
    [fact] = store.facts_for(HH)
    assert fact.corroborating_runs == 1


def test_compatibility_alias_uses_the_same_standard() -> None:
    store = _store()
    run = _run(CallSite.RETRIEVAL)
    store.persist(run)
    result = _pass(store, CallSite.RETRIEVAL).promote_retrieval_evidence(run.run_id)
    assert result.report.slots_resolved == ["exec_or_founder_role"]


@pytest.mark.parametrize("route", [CallSite.R2, CallSite.RETRIEVAL])
def test_admission_persists_semantic_remap_audit(route: CallSite) -> None:
    store = _store()
    run = _run(route)
    run = run.model_copy(
        update={
            "claims": [
                run.claims[0].model_copy(
                    update={
                        "category": ClaimCategory.life_stage,
                        "claim": "The household has two children.",
                        "slot": None,
                    }
                )
            ]
        }
    )
    store.persist(run)
    result = _pass(store, route).admit_run_evidence(run.run_id, standard=ADMISSION_STANDARD_V1)
    assert result.report.slots_resolved == ["household_has_children"]
    [audit] = store.claim_remap_records_for(run.run_id)
    assert audit.claim_id == run.claims[0].claim_id
    assert audit.rule_id == "e27-household-children"


@pytest.mark.parametrize("route", [CallSite.R2, CallSite.RETRIEVAL])
def test_admission_persists_sourced_relationship_context(route: CallSite) -> None:
    store = _store()
    run = _run(route)
    run = run.model_copy(
        update={
            "claims": [
                run.claims[0].model_copy(
                    update={
                        "category": ClaimCategory.family,
                        "claim": "The profile identifies John Doe as Jane Doe's spouse.",
                        "slot": None,
                        "family": ResearchRelationship(
                            related_person_name="John Doe",
                            relationship_type=RelationshipType.SPOUSE,
                            direction="related_is",
                        ),
                    }
                )
            ]
        }
    )
    store.persist(run)
    result = _pass(store, route).admit_run_evidence(run.run_id, standard=ADMISSION_STANDARD_V1)
    assert result.report.slots_resolved == []
    [relationship] = store.research_relationships_for(HH)
    assert relationship.source_url == run.claims[0].source_url
    assert relationship.source_date == run.claims[0].source_date
    assert relationship.relationship_type is RelationshipType.SPOUSE


def test_every_plan_mapping_caller_passes_a_standard_and_no_route() -> None:
    root = Path(__file__).resolve().parents[3]
    seen = []
    for path in (*root.glob("packages/*/src/**/*.py"), *root.glob("scripts/**/*.py")):
        if path == root / "scripts/epic614_baseline_replay_v1.py":
            # This is a test fixture harness, hash-pinned to historical evidence by
            # test_epic614_baseline_replay. It must run against old code too, and the
            # current mapper's default standard preserves its immutable calling shape.
            continue
        tree = ast.parse(path.read_text())
        aliases = {"plan_mapping", "plan_profile_mapping"}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                aliases.update(
                    alias.asname or alias.name for alias in node.names if alias.name in aliases
                )
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = (
                node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
            )
            if name in aliases:
                keywords = {keyword.arg for keyword in node.keywords}
                assert "standard" in keywords, (path, node.lineno)
                assert keywords.isdisjoint(
                    {"call_site", "route", "provider_name", "retain_only", None}
                ), (path, node.lineno)
                seen.append((path.name, name))
    assert len(seen) >= 3
