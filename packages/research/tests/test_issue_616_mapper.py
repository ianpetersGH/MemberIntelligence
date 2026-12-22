"""Issue #616 S5: typed relationship attribution and semantic mapper audit."""

from __future__ import annotations

import ast
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from research_doubles import RecordingGates

from mip_contracts.confidence import PropositionClass
from mip_contracts.contact import ContactRecordDetail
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
from mip_contracts.errors import ResearchRelationshipImmutable
from mip_contracts.evidence import EvidenceSubjectAttribution
from mip_contracts.first_party import AgeEligibility
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, RunId
from mip_contracts.relationships import RelationshipConfidence, RelationshipType
from mip_contracts.research import (
    ResearchClaim,
    ResearchContact,
    ResearchRelationship,
    ResearchRunRecord,
)
from mip_contracts.slot_semantics import RemapBasis
from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.golden import HH_JORDAN
from mip_research import ResearchPass, mvp_research_config, plan_mapping
from mip_research.mapper import AttachEvidence

NOW = datetime(2026, 9, 8, 16, 0, tzinfo=UTC)
SOURCE = "https://example.org/sourced-household-profile"
CONFIG = mvp_research_config()
DEFAULT_RUN_ID = RunId("run-616-mapper")


def _claim(
    claim_id: str,
    *,
    category: ClaimCategory,
    text: str,
    slot: str | None = None,
    source_url: str = SOURCE,
    source_date: date | None = date(2026, 8, 1),
    family: ResearchRelationship | None = None,
    contact: ResearchContact | None = None,
    state: ResearchClaimState = ResearchClaimState.CONFIRMED,
) -> ResearchClaim:
    return ResearchClaim(
        claim_id=ClaimId(claim_id),
        run_id=RunId("run-616-mapper"),
        category=category,
        state=state,
        claim=text,
        source_url=source_url,
        source_date=source_date,
        date_status=DateStatus.dated if source_date is not None else DateStatus.undated,
        confidence=ClaimConfidence.high,
        slot=slot,
        family=family,
        contact=contact,
    )


def _run(
    claims: list[ResearchClaim],
    *,
    run_id: RunId = DEFAULT_RUN_ID,
    **updates: object,
) -> ResearchRunRecord:
    bound_claims = [claim.model_copy(update={"run_id": run_id}) for claim in claims]
    values: dict[str, object] = {
        "run_id": run_id,
        "household_id": HH_JORDAN,
        "call_site": CallSite.R2,
        "prompt_version": "12-v2.9",
        "identity_status": IdentityStatus.CONFIRMED,
        "identity_anchors_used": ["name+employer", "name+geography"],
        "outcome": RunOutcome.completed,
        "cache_key": "issue-616-mapper",
        "claims": bound_claims,
        "claims_returned": len(bound_claims),
        "started_at": NOW,
        "completed_at": NOW,
    }
    values.update(updates)
    return ResearchRunRecord.model_validate(values)


def _plan(store: object, claims: list[ResearchClaim], **run_updates: object):
    return plan_mapping(
        _run(claims, **run_updates),
        snapshot=store.snapshot(HH_JORDAN),  # type: ignore[attr-defined]
        facts=store.facts_for(HH_JORDAN),  # type: ignore[attr-defined]
        config=CONFIG,
    )


def _pass(store: object) -> ResearchPass:
    return ResearchPass(
        household=HH_JORDAN,
        store=store,
        llm=None,
        gates=RecordingGates(store),  # type: ignore[arg-type]
        config=CONFIG,
    )


def _evidence(plan: object, claim_id: str):
    return next(
        operation.record
        for operation in plan.operations  # type: ignore[attr-defined]
        if isinstance(operation, AttachEvidence) and operation.record.claim_id == ClaimId(claim_id)
    )


def _fixture_date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value is not None else None


def _fixture_plan(
    subject: str,
    claims: list[ResearchClaim],
    suffix: str,
    *,
    subject_variants: list[str] | None = None,
):
    household = HouseholdId(f"hh-616-{suffix}")
    store = InMemoryStore()
    store.create_household(household, f"{subject} household")
    store.add_person(
        Person(
            person_id=PersonId(f"person-{suffix}"),
            household_id=household,
            full_name=subject,
            name_variants=subject_variants or [],
            kind=PersonKind.candidate,
        )
    )
    run_id = RunId(f"run-616-{suffix}")
    bound = [claim.model_copy(update={"run_id": run_id}) for claim in claims]
    run = _run(
        bound,
        run_id=run_id,
        household_id=household,
        cache_key=f"issue-616-{suffix}",
    )
    return plan_mapping(
        run,
        snapshot=store.snapshot(household),
        facts=store.facts_for(household),
        config=CONFIG,
    )


def _adr_fixture() -> dict[str, Any]:
    path = Path(__file__).parent / "fixtures" / "issue_616_adr0020_dispositions.yaml"
    return json.loads(path.read_text())


def test_typed_same_source_spouse_relationship_attributes_fund_and_contact(store) -> None:
    relationship = _claim(
        "relationship",
        category=ClaimCategory.family,
        text="The profile identifies John Doe as Jane Doe's spouse.",
        family=ResearchRelationship(
            related_person_name="John Doe",
            relationship_type=RelationshipType.SPOUSE,
            direction="related_is",
        ),
    )
    fund = _claim(
        "castellan-c18",
        category=ClaimCategory.career,
        text="John Doe led the cited fund when it closed above $1 billion.",
        slot="exec_or_founder_role",
    )
    contact = _claim(
        "spouse-contact",
        category=ClaimCategory.contact,
        text="The directory lists John Doe as reachable at john@example.org.",
        contact=ResearchContact(kind="email", value="john@example.org", label="work"),
    )

    plan = _plan(store, [relationship, fund, contact])

    assert len(plan.relationships) == 1
    assert plan.relationships[0].confidence is RelationshipConfidence.probable
    assert _evidence(plan, "castellan-c18").subject_attribution is EvidenceSubjectAttribution.spouse
    contact_record = _evidence(plan, "spouse-contact")
    assert contact_record.subject_attribution is EvidenceSubjectAttribution.spouse
    assert isinstance(contact_record.detail, ContactRecordDetail)
    assert contact_record.person_id is None
    assert all(
        operation.fact.body.get("claim") != fund.claim
        for operation in plan.operations
        if hasattr(operation, "fact")
    )


def test_actual_adr0020_cross_source_rows_keep_relative_ownership() -> None:
    fixture = _adr_fixture()
    castellan = fixture["castellan"]
    relation_row = castellan["relationship"]
    relationship = _claim(
        relation_row["claim_id"],
        category=ClaimCategory.family,
        text=relation_row["claim"],
        source_url=relation_row["source_url"],
        source_date=_fixture_date(relation_row["source_date"]),
        family=ResearchRelationship(
            related_person_name=relation_row["related_person_name"],
            relationship_type=RelationshipType(relation_row["relationship_type"]),
            direction=relation_row["direction"],
        ),
    )
    target_rows = castellan["claims"]
    targets = [
        _claim(
            row["claim_id"],
            category=ClaimCategory(row["category"]),
            text=row["claim"],
            source_url=row["source_url"],
            source_date=_fixture_date(row["source_date"]),
            slot=row["slot"],
        )
        for row in target_rows
    ]

    plan = _fixture_plan(castellan["subject"], [relationship, *targets], "castellan")

    for row in target_rows:
        record = _evidence(plan, row["claim_id"])
        assert record.subject_attribution.value == row["attribution"]
    assert plan.mapped_claims == []

    thornbury = fixture["thornbury"]
    relationship_claims = [
        _claim(
            row["claim_id"],
            category=ClaimCategory.family,
            text=(
                f"The Marlowe release identifies {row['related_person_name']} "
                "as Phil Thornbury's parent."
            ),
            source_url=thornbury["relationship_source"],
            source_date=_fixture_date(thornbury["relationship_date"]),
            family=ResearchRelationship(
                related_person_name=row["related_person_name"],
                relationship_type=RelationshipType.PARENT,
                direction="related_is",
            ),
        )
        for row in thornbury["relationships"]
    ]
    thornbury_rows = thornbury["claims"]
    thornbury_claims = [
        _claim(
            row["claim_id"],
            category=ClaimCategory(row["category"]),
            text=row["claim"],
            source_url=row["source_url"],
            source_date=_fixture_date(row["source_date"]),
            slot=row["slot"],
        )
        for row in thornbury_rows
    ]

    plan = _fixture_plan(
        thornbury["subject"], [*relationship_claims, *thornbury_claims], "thornbury"
    )

    for row in thornbury_rows:
        record = _evidence(plan, row["claim_id"])
        assert record.subject_attribution.value == row["attribution"]
    assert plan.mapped_claims == []


def test_actual_osgood_co_owner_rows_earn_one_household_regional_credit() -> None:
    fixture = _adr_fixture()["osgood"]
    relationship = _claim(
        f"{fixture['claims'][0]['claim_id']}-relationship",
        category=ClaimCategory.family,
        text=fixture["claims"][0]["claim"],
        source_url=fixture["source_url"],
        source_date=None,
        family=ResearchRelationship(
            related_person_name=fixture["related_person_name"],
            relationship_type=RelationshipType.CO_OWNER,
            direction="related_is",
            co_actor=True,
        ),
    )
    regional_claims = [
        _claim(
            row["claim_id"],
            category=ClaimCategory.regional,
            text=row["claim"],
            source_url=fixture["source_url"],
            source_date=None,
            slot="regional_property_tie",
        )
        for row in fixture["claims"]
    ]

    claims = [relationship, *regional_claims]
    plan = _fixture_plan(
        fixture["subject"],
        claims,
        "osgood",
        subject_variants=fixture["subject_variants"],
    )

    assert len(plan.relationships) == 1
    assert plan.mapped_claims == [(regional_claims[0].claim_id, "regional_property_tie")]
    retained = _evidence(plan, str(regional_claims[1].claim_id))
    assert retained.subject_attribution is EvidenceSubjectAttribution.household
    assert retained.person_id is None


def test_typed_relationship_context_attributes_across_sources_in_the_same_run(store) -> None:
    relationship = _claim(
        "relationship-date",
        category=ClaimCategory.family,
        text="The profile identifies John Doe as Jane Doe's spouse.",
        source_date=date(2026, 7, 1),
        family=ResearchRelationship(
            related_person_name="John Doe",
            relationship_type=RelationshipType.SPOUSE,
            direction="related_is",
        ),
    )
    updated_claim = _claim(
        "updated-biography",
        category=ClaimCategory.contact,
        text="The updated directory lists John Doe at john@example.org.",
        source_url="https://example.org/updated-directory",
        source_date=date(2026, 8, 1),
        contact=ResearchContact(kind="email", value="john@example.org"),
    )

    plan = _plan(store, [relationship, updated_claim])

    assert (
        _evidence(plan, "updated-biography").subject_attribution
        is EvidenceSubjectAttribution.spouse
    )


def test_parent_direction_controls_attribution_and_keeps_birth_date_with_parent(store) -> None:
    related_is_parent = _claim(
        "thornbury-c18",
        category=ClaimCategory.family,
        text="The release identifies Judith Doe as Jane Doe's parent.",
        family=ResearchRelationship(
            related_person_name="Judith Doe",
            relationship_type=RelationshipType.PARENT,
            direction="related_is",
            related_birth_date=date(1950, 4, 2),
        ),
    )
    parent_fact = _claim(
        "thornbury-c22",
        category=ClaimCategory.regional,
        text="Judith Doe owned the cited Alderbrook parcel.",
        slot="regional_property_tie",
    )

    plan = _plan(store, [related_is_parent, parent_fact])

    edge = plan.relationships[0]
    assert edge.relationship_type is RelationshipType.CHILD
    assert edge.related_birth_date == date(1950, 4, 2)
    assert edge.related_age_eligibility is AgeEligibility.adult
    assert edge.related_subject_key.startswith("name:judith doe")
    record = _evidence(plan, "thornbury-c22")
    assert record.subject_attribution is EvidenceSubjectAttribution.parent
    assert record.person_id is None
    assert plan.mapped_claims == []

    reversed_plan = _plan(
        store,
        [
            related_is_parent.model_copy(
                update={
                    "family": related_is_parent.family.model_copy(
                        update={"direction": "subject_is"}
                    )
                }
            ),
            parent_fact,
        ],
    )
    assert (
        _evidence(reversed_plan, "thornbury-c22").subject_attribution
        is EvidenceSubjectAttribution.adult_child
    )


def test_symmetric_relationship_direction_never_moves_named_birth_date_to_subject(store) -> None:
    relationship = _claim(
        "spouse-dob",
        category=ClaimCategory.family,
        text="The profile identifies John Doe as Jane Doe's spouse.",
        family=ResearchRelationship(
            related_person_name="John Doe",
            relationship_type=RelationshipType.SPOUSE,
            direction="related_is",
            related_birth_date=date(1971, 1, 2),
        ),
    )

    edge = _plan(store, [relationship]).relationships[0]

    assert edge.related_subject_key.startswith("name:john doe")
    assert edge.related_birth_date == date(1971, 1, 2)


def test_undated_relationship_uses_observation_time_and_explicit_null_source_date(store) -> None:
    claim = _claim(
        "undated-parent",
        category=ClaimCategory.family,
        text="The biography identifies Judith Doe as Jane Doe's parent.",
        source_date=None,
        family=ResearchRelationship(
            related_person_name="Judith Doe",
            relationship_type=RelationshipType.PARENT,
            direction="related_is",
        ),
    )

    edge = _plan(store, [claim]).relationships[0]

    assert edge.source_date is None
    assert "source_date" in edge.document()
    assert edge.document()["source_date"] is None
    assert edge.valid_from == NOW


def test_undated_relationship_replay_preserves_first_observation_time(store) -> None:
    first_claim = _claim(
        "undated-parent-a",
        category=ClaimCategory.family,
        text="The biography identifies Judith Doe as Jane Doe's parent.",
        source_date=None,
        family=ResearchRelationship(
            related_person_name="Judith Doe",
            relationship_type=RelationshipType.PARENT,
            direction="related_is",
        ),
    )
    assert first_claim.family is not None
    first = _run(
        [first_claim],
        run_id=RunId("run-undated-first"),
        cache_key="undated-first",
    )
    later = NOW.replace(hour=20)
    replay = _run(
        [first_claim.model_copy(update={"claim_id": ClaimId("undated-parent-b")})],
        run_id=RunId("run-undated-second"),
        cache_key="undated-second",
        started_at=later,
        completed_at=later,
    )
    pass_ = _pass(store)

    store.persist(first)
    pass_.apply_persisted_run(first.run_id)
    store.persist(replay)
    pass_.apply_persisted_run(replay.run_id)

    relationships = store.research_relationships_for(HH_JORDAN)
    assert len(relationships) == 1
    assert relationships[0].valid_from == NOW

    changed = _run(
        [
            first_claim.model_copy(
                update={
                    "claim_id": ClaimId("undated-parent-c"),
                    "family": first_claim.family.model_copy(
                        update={"related_birth_date": date(1950, 4, 2)}
                    ),
                }
            )
        ],
        run_id=RunId("run-undated-changed"),
        cache_key="undated-changed",
        started_at=later,
        completed_at=later,
    )
    store.persist(changed)
    with pytest.raises(ResearchRelationshipImmutable, match="different content"):
        pass_.apply_persisted_run(changed.run_id)


def test_contradicted_or_barely_mentioned_relationship_cannot_attribute(store) -> None:
    confirmed = _claim(
        "confirmed",
        category=ClaimCategory.family,
        text="The older profile identifies John Doe as Jane Doe's spouse.",
        family=ResearchRelationship(
            related_person_name="John Doe",
            relationship_type=RelationshipType.SPOUSE,
            direction="related_is",
        ),
    )
    contradicted = _claim(
        "contradicted",
        category=ClaimCategory.family,
        text="The profile identifies John Doe as Jane Doe's spouse.",
        family=ResearchRelationship(
            related_person_name="John Doe",
            relationship_type=RelationshipType.SPOUSE,
            direction="related_is",
        ),
        state=ResearchClaimState.CONTRADICTED,
    )
    mention = _claim(
        "mention",
        category=ClaimCategory.contact,
        text="Jane Doe's directory mentions John Doe and gives jane@example.org.",
        contact=ResearchContact(kind="email", value="jane@example.org"),
    )

    actor = _claim(
        "actor",
        category=ClaimCategory.contact,
        text="John Doe is listed at john@example.org.",
        source_url="https://example.org/other-source",
        contact=ResearchContact(kind="email", value="john@example.org"),
    )

    plan = _plan(store, [confirmed, contradicted, mention, actor])

    assert len(plan.relationships) == 1
    assert (contradicted.claim_id, "named_slot_semantic_mismatch") in plan.quarantined
    assert _evidence(plan, "mention").subject_attribution is EvidenceSubjectAttribution.other
    assert _evidence(plan, "actor").subject_attribution is EvidenceSubjectAttribution.other


def test_ambiguous_typed_relationships_cannot_attribute(store) -> None:
    spouse = _claim(
        "spouse",
        category=ClaimCategory.family,
        text="One source identifies John Doe as Jane Doe's spouse.",
        family=ResearchRelationship(
            related_person_name="John Doe",
            relationship_type=RelationshipType.SPOUSE,
            direction="related_is",
        ),
    )
    parent = _claim(
        "parent",
        category=ClaimCategory.family,
        text="Another source identifies John Doe as Jane Doe's parent.",
        source_url="https://example.org/contradictory-context",
        family=ResearchRelationship(
            related_person_name="John Doe",
            relationship_type=RelationshipType.PARENT,
            direction="related_is",
        ),
    )
    actor = _claim(
        "ambiguous-actor",
        category=ClaimCategory.contact,
        text="John Doe is listed at john@example.org.",
        contact=ResearchContact(kind="email", value="john@example.org"),
    )

    plan = _plan(store, [spouse, parent, actor])

    assert (
        _evidence(plan, "ambiguous-actor").subject_attribution is EvidenceSubjectAttribution.other
    )


@pytest.mark.parametrize("reverse_relationship_order", [False, True])
def test_compatible_spouse_and_co_owner_edges_survive_and_joint_actor_is_order_independent(
    reverse_relationship_order: bool,
) -> None:
    spouse = _claim(
        "spouse-edge",
        category=ClaimCategory.family,
        text="The profile identifies John Doe as Jane Doe's spouse.",
        source_url="https://example.org/household-profile",
        family=ResearchRelationship(
            related_person_name="John Doe",
            relationship_type=RelationshipType.SPOUSE,
            direction="related_is",
        ),
    )
    co_owner = _claim(
        "co-owner-edge",
        category=ClaimCategory.family,
        text="The deed identifies John Doe and Jane Doe as co-owners.",
        source_url="https://example.org/deed",
        family=ResearchRelationship(
            related_person_name="John Doe",
            relationship_type=RelationshipType.CO_OWNER,
            direction="related_is",
            co_actor=True,
        ),
    )
    regional = _claim(
        "joint-regional",
        category=ClaimCategory.regional,
        text="John Doe and Jane Doe jointly own the regional property.",
        slot="regional_property_tie",
    )
    relationships = [spouse, co_owner]
    if reverse_relationship_order:
        relationships.reverse()

    plan = _fixture_plan("Jane Doe", [*relationships, regional], "compatible-edges")

    assert {fact.relationship_type for fact in plan.relationships} == {
        RelationshipType.SPOUSE,
        RelationshipType.CO_OWNER,
    }
    assert plan.mapped_claims == [(regional.claim_id, "regional_property_tie")]


def test_invalid_slot_family_claim_cannot_poison_relative_attribution(store) -> None:
    poisoned = _claim(
        "poisoned-family",
        category=ClaimCategory.family,
        text="The profile identifies John Doe as Jane Doe's spouse.",
        slot="not_a_real_slot",
        family=ResearchRelationship(
            related_person_name="John Doe",
            relationship_type=RelationshipType.SPOUSE,
            direction="related_is",
        ),
    )
    actor = _claim(
        "poison-target",
        category=ClaimCategory.contact,
        text="John Doe is listed at john@example.org.",
        contact=ResearchContact(kind="email", value="john@example.org"),
    )

    plan = _plan(store, [poisoned, actor])

    assert plan.relationships == []
    assert (poisoned.claim_id, "named_slot_not_in_inventory") in plan.quarantined
    assert _evidence(plan, "poison-target").subject_attribution is EvidenceSubjectAttribution.other


def test_same_identity_relationship_content_conflict_remains_unbound(store) -> None:
    first = _claim(
        "relationship-first",
        category=ClaimCategory.family,
        text="The profile identifies John Doe as Jane Doe's spouse.",
        family=ResearchRelationship(
            related_person_name="John Doe",
            relationship_type=RelationshipType.SPOUSE,
            direction="related_is",
            related_birth_date=date(1970, 1, 1),
        ),
    )
    assert first.family is not None
    changed = first.model_copy(
        update={
            "claim_id": ClaimId("relationship-changed"),
            "family": first.family.model_copy(update={"related_birth_date": date(1971, 1, 1)}),
        }
    )
    actor = _claim(
        "conflict-target",
        category=ClaimCategory.contact,
        text="John Doe is listed at john@example.org.",
        contact=ResearchContact(kind="email", value="john@example.org"),
    )

    plan = _plan(store, [first, changed, actor])

    assert plan.relationships == []
    assert {claim_id for claim_id, _ in plan.quarantined} == {
        first.claim_id,
        changed.claim_id,
    }
    assert (
        _evidence(plan, "conflict-target").subject_attribution is EvidenceSubjectAttribution.other
    )


def test_semantic_life_stage_rules_map_uniquely_and_record_audit(store) -> None:
    milestone = _claim(
        "milestone",
        category=ClaimCategory.life_stage,
        text="He was replaced as CIO in April.",
    )
    children = _claim(
        "children",
        category=ClaimCategory.life_stage,
        text="The household has two children.",
    )

    plan = _plan(store, [milestone, children])

    assert plan.mapped_claims == [
        (milestone.claim_id, "recent_life_milestone"),
        (children.claim_id, "household_has_children"),
    ]
    assert [record.basis for record in plan.remaps] == [
        RemapBasis.semantic_rule,
        RemapBasis.semantic_rule,
    ]
    assert {record.rule_id for record in plan.remaps} == {
        "e27-life-milestone",
        "e27-household-children",
    }
    assert {
        operation.proposition_class
        for operation in plan.operations
        if hasattr(operation, "proposition_class")
    } == {PropositionClass.recent_event, PropositionClass.enduring_affiliation}


def test_semantic_ambiguity_and_relative_actor_write_nothing(store) -> None:
    both = _claim(
        "both",
        category=ClaimCategory.life_stage,
        text="The household has two children and launched a new venture.",
    )
    relative = _claim(
        "relative",
        category=ClaimCategory.life_stage,
        text="John Doe was replaced as CIO in April.",
    )

    plan = _plan(store, [both, relative])

    assert plan.operations == []
    assert plan.remaps == []
    assert dict(plan.quarantined) == {
        both.claim_id: "category_ambiguous_without_slot",
        relative.claim_id: "named_slot_semantic_mismatch",
    }


def test_identity_gate_precedes_relationship_and_remap_producers(store) -> None:
    relationship = _claim(
        "relationship",
        category=ClaimCategory.family,
        text="The profile identifies John Doe as Jane Doe's spouse.",
        family=ResearchRelationship(
            related_person_name="John Doe",
            relationship_type=RelationshipType.SPOUSE,
            direction="related_is",
        ),
    )
    milestone = _claim(
        "milestone",
        category=ClaimCategory.life_stage,
        text="He was replaced as CIO in April.",
    )

    plan = _plan(
        store,
        [relationship, milestone],
        identity_status=IdentityStatus.AMBIGUOUS,
        ambiguous_candidates=["Jane Doe", "Jane Roe"],
    )

    assert plan.operations == []
    assert plan.relationships == []
    assert plan.remaps == []


def test_mapper_reachability_keeps_relationship_and_semantic_writes_narrow() -> None:
    packages = Path(__file__).parents[2]
    mapper_path = packages / "research" / "src" / "mip_research" / "mapper.py"
    service_path = packages / "research" / "src" / "mip_research" / "service.py"

    mapper_tree = ast.parse(mapper_path.read_text())
    semantic_callers = {
        node.name
        for node in ast.walk(mapper_tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(
            isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id == "semantic_slot_for"
            for child in ast.walk(node)
        )
    }
    assert semantic_callers == {"_choose_slot"}

    relationship_callers: list[tuple[Path, str]] = []
    for path in packages.glob("*/src/**/*.py"):
        if "testing" in path.parts:
            continue
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if any(
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr == "append_research_relationship"
                for child in ast.walk(node)
            ):
                relationship_callers.append((path, node.name))
    assert relationship_callers == [(service_path, "_append_planned_relationships")]
    assert "check_no_contact_detail" not in mapper_path.read_text()


@pytest.mark.parametrize("case", ["dated_validity", "undated_age", "undated_birthday"])
def test_relationship_replay_preserves_only_true_observation_time_changes(store, case) -> None:
    dated = case == "dated_validity"
    birthday = date(2008, 9, 8) if case == "undated_birthday" else None
    claim = _claim(
        "replay-validity",
        category=ClaimCategory.family,
        text="The biography identifies Judith Doe as Jane Doe's parent.",
        source_date=NOW.date() if dated else None,
        family=ResearchRelationship(
            related_person_name="Judith Doe",
            relationship_type=RelationshipType.PARENT,
            direction="related_is",
            related_birth_date=birthday,
        ),
    )
    plan = _plan(store, [claim])
    [current] = plan.relationships
    updates = {}
    if case in {"dated_validity", "undated_birthday"}:
        updates["valid_from"] = current.valid_from - timedelta(days=1)
    if case == "undated_age":
        updates["related_age_eligibility"] = AgeEligibility.adult
    elif case == "undated_birthday":
        updates["related_age_eligibility"] = AgeEligibility.minor
    existing = current.model_copy(update=updates)
    existing = store.append_research_relationship(existing)
    run = _run([claim])
    store.persist(run)

    if case == "undated_birthday":
        _pass(store).apply_persisted_run(run.run_id)
    else:
        with pytest.raises(ResearchRelationshipImmutable, match="different content"):
            _pass(store).apply_persisted_run(run.run_id)
    assert store.research_relationships_for(HH_JORDAN) == (existing,)
