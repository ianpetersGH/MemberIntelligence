"""Mapper adoption of provenance-aware name forms for issue #314 S2."""

from __future__ import annotations

import ast
import inspect
from datetime import UTC, date, datetime

import pytest

import mip_research.mapper as mapper_module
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
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, ProfileId, RunId
from mip_contracts.name_forms import attested_forms
from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis
from mip_contracts.research import ResearchClaim, ResearchRunRecord
from mip_contracts.testing.golden import HH_JORDAN
from mip_contracts.testing.memory_store import InMemoryStore
from mip_research.mapper import (
    RELATIVE_NOT_SUBJECT,
    _text_names_person,
    check_named_slot_semantics,
    plan_mapping,
    subject_and_relative_names,
    subject_and_relative_names_for_profile,
)
from mip_research.routing import mvp_research_config

CONFIG = mvp_research_config()
JOINT_DEED = (
    "Larkspur County's 2022 tentative assessment roll lists Osgood Frederick and "
    "Osgood Nell as co-owners of a one-family residence in Alderbrook."
)


def _claim(text: str, *, slot: str = "exec_or_founder_role") -> ResearchClaim:
    return ResearchClaim(
        claim_id=ClaimId("issue-314-claim"),
        run_id=RunId("issue-314-run"),
        category=(
            ClaimCategory.regional if slot == "regional_property_tie" else ClaimCategory.career
        ),
        state=ResearchClaimState.CONFIRMED,
        claim=text,
        source_url="https://example.org/source",
        source_date=date(2026, 1, 1),
        date_status=DateStatus.dated,
        confidence=ClaimConfidence.high,
        slot=slot,
    )


def _run(claim: ResearchClaim, *, identity: IdentityStatus = IdentityStatus.CONFIRMED):
    fields = {
        "ambiguous_candidates": ["Freddie Osgood", "Frederick Osgood"]
        if identity is IdentityStatus.AMBIGUOUS
        else [],
    }
    return ResearchRunRecord(
        run_id=claim.run_id,
        household_id=HH_JORDAN,
        call_site=CallSite.R2,
        prompt_version="12-v2.2",
        identity_status=identity,
        outcome=RunOutcome.completed,
        cache_key="issue-314",
        claims=[claim],
        claims_returned=1,
        **fields,
    )


def _person(
    person_id: str,
    full_name: str,
    *,
    kind: PersonKind,
    variants: list[str] | None = None,
    spouse_name: str | None = None,
) -> Person:
    return Person(
        person_id=PersonId(person_id),
        household_id=HH_JORDAN,
        full_name=full_name,
        name_variants=variants or [],
        spouse_name=spouse_name,
        kind=kind,
    )


def _snapshot(store, *people: Person):
    return store.snapshot(HH_JORDAN).model_copy(update={"people": list(people)})


def test_middle_initial_in_claim_identifies_the_roster_subject(store) -> None:
    """Claim-matrix row 51 reaches mapping through the shared bounded-prefix rule."""

    claim = _claim("The filing lists Philip W. Thornbury as manager of Heron Cove LLC.")
    snapshot = _snapshot(
        store,
        _person("phil", "Phil Thornbury", kind=PersonKind.candidate),
    )

    plan = plan_mapping(
        _run(claim), snapshot=snapshot, facts=store.facts_for(HH_JORDAN), config=CONFIG
    )

    assert plan.quarantined == []
    assert plan.slots_resolved == ["exec_or_founder_role"]


def test_conflicting_initial_refuses() -> None:
    claim = _claim("The filing lists James T. Smith as the founder.")

    assert (
        check_named_slot_semantics(claim, subject_names=("James R. Smith",))
        == "named_slot_semantic_mismatch"
    )


@pytest.mark.parametrize("subject", ["James Smith", "John Smith"])
def test_initial_only_given_name_refuses_for_both_smiths(subject: str) -> None:
    claim = _claim("The filing lists J. Smith as the founder.")

    assert (
        check_named_slot_semantics(
            claim,
            subject_names=(subject,),
            relative_names=("John Smith" if subject == "James Smith" else "James Smith",),
        )
        == "named_slot_semantic_mismatch"
    )


def test_unattested_nickname_still_refuses() -> None:
    claim = _claim("The organization lists Frederick Osgood on its Board.")

    assert (
        check_named_slot_semantics(claim, subject_names=("Freddie Osgood",))
        == "named_slot_semantic_mismatch"
    )


def test_attested_nickname_identifies() -> None:
    claim = _claim("The organization lists Frederick Osgood on its Board.")
    subject = attested_forms("Freddie Osgood", ("Frederick",))

    assert check_named_slot_semantics(claim, subject_names=subject) is None


def test_unattested_spelling_still_refuses_with_a_different_attested_variant() -> None:
    claim = _claim("The filing identified Freddy Osgood and Greta Castellan.")
    subject = attested_forms("Freddie Osgood", ("Frederick",))

    assert (
        check_named_slot_semantics(claim, subject_names=subject) == "named_slot_semantic_mismatch"
    )


def test_attested_spelling_identifies() -> None:
    claim = _claim("The filing identified Freddy Osgood and Greta Castellan.")
    subject = attested_forms("Freddie Osgood", ("Freddy",))

    assert check_named_slot_semantics(claim, subject_names=subject) is None


@pytest.mark.parametrize(
    ("text", "slot", "expected"),
    [
        ("Carla Smith founded Acme Corporation.", "exec_or_founder_role", RELATIVE_NOT_SUBJECT),
        (
            "Carla L. Smith founded Acme Corporation.",
            "exec_or_founder_role",
            RELATIVE_NOT_SUBJECT,
        ),
        (
            "The assessment roll lists Carla Smith and Jane Doe as co-owners of an Alderbrook residence.",
            "regional_property_tie",
            RELATIVE_NOT_SUBJECT,
        ),
        ("Carl Smith founded Acme Corporation.", "exec_or_founder_role", None),
        (
            "The assessment roll lists Carl Smith and Carla Smith as co-owners of an Alderbrook residence.",
            "regional_property_tie",
            None,
        ),
    ],
)
def test_known_relative_full_name_beats_a_subjects_bounded_prefix(
    text: str, slot: str, expected: str | None
) -> None:
    assert (
        check_named_slot_semantics(
            _claim(text, slot=slot),
            subject_names=("Carl Smith",),
            relative_names=("Carla Smith",),
            require_subject_identity=True,
        )
        == expected
    )


def test_spouse_name_never_identifies_the_subject_when_a_variant_is_contaminated(store) -> None:
    """A copied spouse name in name_variants fails closed instead of moving a subject slot."""

    snapshot = _snapshot(
        store,
        _person(
            "marina",
            "Marina Castellan",
            kind=PersonKind.candidate,
            variants=["Victor Lindahl"],
            spouse_name="Victor Lindahl",
        ),
    )
    subjects, relatives = subject_and_relative_names(snapshot)
    claim = _claim("Fernwood lists Victor Lindahl as Co-Head, Ports & Rail.")

    assert any(form.source == "Victor Lindahl" for form in subjects)
    assert any(form.source == "Victor Lindahl" for form in relatives)
    assert (
        check_named_slot_semantics(claim, subject_names=subjects, relative_names=relatives)
        == RELATIVE_NOT_SUBJECT
    )


def test_reciprocal_spouse_backlink_does_not_reclassify_the_household_subject(store) -> None:
    snapshot = _snapshot(
        store,
        _person(
            "alice",
            "Alice Smith",
            kind=PersonKind.candidate,
            spouse_name="Bob Smith",
        ),
        _person(
            "bob",
            "Bob Smith",
            kind=PersonKind.household_member,
            spouse_name="Alice Smith",
        ),
    )

    subjects, relatives = subject_and_relative_names(snapshot)

    assert {form.source for form in subjects} == {"Alice Smith"}
    assert {form.source for form in relatives} == {"Bob Smith"}
    assert (
        check_named_slot_semantics(
            _claim("Alice Smith founded the firm."),
            subject_names=subjects,
            relative_names=relatives,
        )
        is None
    )


def test_profile_mapper_uses_variants_without_importing_reciprocal_spouse_backlink() -> None:
    household_id = HouseholdId("hh-issue-314-profile")
    alice = Person(
        person_id=PersonId("alice"),
        household_id=household_id,
        full_name="Alice Smith",
        name_variants=["Ally"],
        spouse_name="Bob Smith",
        kind=PersonKind.candidate,
    )
    bob = Person(
        person_id=PersonId("bob"),
        household_id=household_id,
        full_name="Bob Smith",
        spouse_name="Alice Smith",
        kind=PersonKind.household_member,
    )
    store = InMemoryStore()
    store.create_household(household_id, "Alice and Bob Smith", people=[alice, bob])
    profile = store.instantiate_profile(
        PersonProfile(
            profile_id=ProfileId("profile-alice"),
            household_id=household_id,
            person_id=alice.person_id,
            display_name="Alice Smith",
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref="roster:alice",
            instantiated_at=datetime(2026, 9, 7, tzinfo=UTC),
        )
    )
    snapshot = store.snapshot(household_id)
    subjects, relatives = subject_and_relative_names_for_profile(snapshot, profile)
    claim = _claim("The filing lists Ally Smith as the founder.").model_copy(
        update={"run_id": RunId("issue-314-profile-run")}
    )
    run = _run(claim).model_copy(
        update={
            "run_id": claim.run_id,
            "household_id": household_id,
            "profile_id": profile.profile_id,
            "person_id": profile.person_id,
        }
    )

    assert {form.source for form in subjects} == {"Alice Smith", "Ally"}
    assert {form.source for form in relatives} == {"Bob Smith"}
    plan = plan_mapping(
        run,
        profile=profile,
        profile_slots=store.slots_for_profile(household_id, profile.person_id),
        snapshot=snapshot,
        facts=store.facts_for(household_id),
        config=CONFIG,
    )
    assert plan.quarantined == []
    assert plan.slots_resolved == ["exec_or_founder_role"]


def test_relative_attested_variant_never_becomes_a_subject_form(store) -> None:
    snapshot = _snapshot(
        store,
        _person("clement", "Clement Whitlow", kind=PersonKind.candidate),
        _person(
            "audrey",
            "Audrey Whitlow",
            kind=PersonKind.household_member,
            variants=["Aud Whitlow"],
        ),
    )
    subjects, relatives = subject_and_relative_names(snapshot)
    claim = _claim("The filing lists Aud Whitlow as the founder.")

    assert {form.source for form in subjects} == {"Clement Whitlow"}
    assert "Aud Whitlow" in {form.source for form in relatives}
    assert (
        check_named_slot_semantics(claim, subject_names=subjects, relative_names=relatives)
        == RELATIVE_NOT_SUBJECT
    )


def test_shared_surname_co_primary_names_the_relative(store) -> None:
    snapshot = _snapshot(
        store,
        _person("clement", "Clement Whitlow", kind=PersonKind.candidate),
        _person("audrey", "Audrey Whitlow", kind=PersonKind.household_member),
    )
    subjects, relatives = subject_and_relative_names(snapshot)
    claim = _claim("The filing lists Audrey Whitlow as the founder.")

    assert (
        check_named_slot_semantics(claim, subject_names=subjects, relative_names=relatives)
        == RELATIVE_NOT_SUBJECT
    )


@pytest.mark.parametrize("text", ["Mary Smith founded the firm.", "Mary Jones founded the firm."])
def test_hyphenated_surname_refuses_either_half(text: str) -> None:
    assert (
        check_named_slot_semantics(_claim(text), subject_names=("Mary Smith-Jones",))
        == "named_slot_semantic_mismatch"
    )


def test_suffix_namesake_refuses_when_father_is_on_the_record(store) -> None:
    """The exact John Smith phrase inside John Smith Sr. cannot identify John Smith Jr."""

    snapshot = _snapshot(
        store,
        _person("john-jr", "John Smith Jr.", kind=PersonKind.candidate),
        _person("john-sr", "John Smith Sr.", kind=PersonKind.household_member),
    )
    subjects, relatives = subject_and_relative_names(snapshot)

    assert (
        check_named_slot_semantics(
            _claim("The filing lists John Smith Sr. as the founder."),
            subject_names=subjects,
            relative_names=relatives,
        )
        == RELATIVE_NOT_SUBJECT
    )
    assert (
        check_named_slot_semantics(
            _claim("The filing lists John Smith as the founder."),
            subject_names=subjects,
            relative_names=relatives,
        )
        == "named_slot_semantic_mismatch"
    )


def test_explicit_suffix_still_identifies_when_the_namesake_has_no_suffix(store) -> None:
    snapshot = _snapshot(
        store,
        _person("john-jr", "John Smith Jr.", kind=PersonKind.candidate),
        _person("john", "John Smith", kind=PersonKind.household_member),
    )
    subjects, relatives = subject_and_relative_names(snapshot)

    assert (
        check_named_slot_semantics(
            _claim("The filing lists John Smith Jr. as the founder."),
            subject_names=subjects,
            relative_names=relatives,
        )
        is None
    )
    assert (
        check_named_slot_semantics(
            _claim("The filing lists John Smith as the founder."),
            subject_names=subjects,
            relative_names=relatives,
        )
        == RELATIVE_NOT_SUBJECT
    )


def test_joint_deed_still_resolves_with_the_shared_rule() -> None:
    claim = _claim(JOINT_DEED, slot="regional_property_tie")

    assert check_named_slot_semantics(claim, subject_names=("Frederick Osgood",)) is None


def test_joint_deed_with_attested_alias_resolves() -> None:
    claim = _claim(JOINT_DEED, slot="regional_property_tie")
    subject = attested_forms("Freddie Osgood", ("Frederick",))

    assert check_named_slot_semantics(claim, subject_names=subject) is None


def test_possessive_still_identifies_the_subject() -> None:
    claim = _claim("Philip W. Thornbury's filing identifies him as the manager.")

    assert check_named_slot_semantics(claim, subject_names=("Phil Thornbury",)) is None


def test_attested_alias_does_not_bypass_identity_confirmation(store) -> None:
    claim = _claim("The organization lists Frederick Osgood on its Board.")
    snapshot = _snapshot(
        store,
        _person(
            "freddie",
            "Freddie Osgood",
            kind=PersonKind.candidate,
            variants=["Frederick"],
        ),
    )

    plan = plan_mapping(
        _run(claim, identity=IdentityStatus.AMBIGUOUS),
        snapshot=snapshot,
        facts=store.facts_for(HH_JORDAN),
        config=CONFIG,
    )

    assert plan.slots_resolved == []
    assert plan.quarantined == [(claim.claim_id, "identity_not_confirmed")]


def test_attested_alias_does_not_bypass_source_support(store) -> None:
    claim = _claim("The organization lists Frederick Osgood on its Board.").model_copy(
        update={"source_url": ""}
    )
    snapshot = _snapshot(
        store,
        _person(
            "freddie",
            "Freddie Osgood",
            kind=PersonKind.candidate,
            variants=["Frederick"],
        ),
    )

    plan = plan_mapping(
        _run(claim),
        snapshot=snapshot,
        facts=store.facts_for(HH_JORDAN),
        config=CONFIG,
    )

    assert plan.slots_resolved == []
    assert plan.quarantined == [(claim.claim_id, "claim_missing_source_url")]


def test_check_named_slot_semantics_is_reached_from_plan_mapping_with_attested_forms() -> None:
    module_tree = ast.parse(inspect.getsource(mapper_module))
    functions = {node.name: node for node in module_tree.body if isinstance(node, ast.FunctionDef)}
    plan = functions["plan_mapping"]
    plan_calls = {
        node.func.id
        for node in ast.walk(plan)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    gate_call = next(
        node
        for node in ast.walk(plan)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "check_named_slot_semantics"
    )
    gate_arguments = {
        keyword.arg: keyword.value.id
        for keyword in gate_call.keywords
        if keyword.arg is not None and isinstance(keyword.value, ast.Name)
    }

    assert {
        "subject_and_relative_names",
        "subject_and_relative_names_for_profile",
        "check_named_slot_semantics",
    } <= plan_calls
    assert gate_arguments["subject_names"] == "subject_names"
    assert gate_arguments["relative_names"] == "relative_names"
    for function_name in (
        "subject_and_relative_names",
        "subject_and_relative_names_for_profile",
    ):
        assert any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "attested_forms"
            for node in ast.walk(functions[function_name])
        )


def test_issue_815_professional_suffix_named_by_claim_without_suffix() -> None:
    claim = _claim("The filing lists John A. Smith as director.")
    assert check_named_slot_semantics(claim, subject_names=("John A. Smith MD",)) is None
    assert _text_names_person("John A. Smith is employed", ["John A. Smith MD"])


def test_issue_815_professional_suffix_not_named_by_claim_about_surname_prefix() -> None:
    claim = _claim("The filing lists John Smithson MD as director.")
    assert (
        check_named_slot_semantics(claim, subject_names=("John A. Smith MD",))
        == "named_slot_semantic_mismatch"
    )
    assert not _text_names_person(
        "The filing lists John Smithson MD as director.", ["John A. Smith MD"]
    )
