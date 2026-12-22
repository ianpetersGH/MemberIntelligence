"""Issue #308 slice 1 — the manifest and denominator inventory for coverage reporting.

#256's education coverage report was unmeasurable the day it merged: there was no explicit,
sourced roster denominator to check its percentage against. This module's contract
(:mod:`mip_orchestrator.roster_manifest`) is that a snapshot of the same store state always
produces the same manifest and the same checksum, and that every profile in it can be
reconciled: accounted for, sourced, and correctly marked live or superseded. The tests below
are organised around those two properties plus the one field a denominator gets easy to get
wrong twice — effective-owner state — because a manifest that silently mis-marked a
superseded profile as live would inflate the very denominator #308 exists to fix.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from mip_contracts.domain import Person
from mip_contracts.enums import PersonKind
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileRepairKind,
    ProfileSupersession,
)
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.roster_manifest import (
    UNSOURCED_RECEIPT,
    ProfileManifestEntry,
    RosterManifest,
    build_roster_manifest,
    denominator_inventory_markdown,
)

NOW = datetime(2026, 9, 9, 12, tzinfo=UTC)
HH1 = HouseholdId("hh-308-a")
HH2 = HouseholdId("hh-308-b")


def _profile(
    household: HouseholdId,
    person_id: str,
    display_name: str,
    *,
    source_ref: str = "patron_crm:import-1",
) -> PersonProfile:
    return PersonProfile(
        profile_id=ProfileId(f"profile-{person_id}"),
        household_id=household,
        person_id=PersonId(person_id),
        display_name=display_name,
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref=source_ref,
        instantiated_at=NOW,
    )


def _store_with_one_household() -> tuple[InMemoryStore, PersonProfile, PersonProfile]:
    store = InMemoryStore()
    store.create_household(
        HH1,
        "Duncan / Renata household",
        people=[
            Person(
                person_id=PersonId("duncan"),
                household_id=HH1,
                full_name="Duncan Rutledge",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=PersonId("renata"),
                household_id=HH1,
                full_name="Renata Rutledge",
                kind=PersonKind.household_member,
            ),
        ],
    )
    duncan = store.instantiate_profile(_profile(HH1, "duncan", "Duncan Rutledge"))
    renata = store.instantiate_profile(_profile(HH1, "renata", "Renata Rutledge"))
    return store, duncan, renata


class TestEmptyRoster:
    def test_no_households_gives_an_empty_but_valid_manifest(self) -> None:
        store = InMemoryStore()
        manifest = build_roster_manifest(store, cohort_label="empty-cohort")
        assert manifest.household_count == 0
        assert manifest.profile_count == 0
        assert manifest.effective_owner_count == 0
        assert manifest.reconcile() == ()
        # A 64-hex-char checksum was still computed over the (empty) document.
        assert len(manifest.manifest_checksum) == 64
        int(manifest.manifest_checksum, 16)


class TestDenominatorCounts:
    def test_two_live_profiles_are_both_effective_owners(self) -> None:
        store, duncan, renata = _store_with_one_household()
        manifest = build_roster_manifest(store, cohort_label="cohort-1")
        assert manifest.household_count == 1
        assert manifest.profile_count == 2
        assert manifest.effective_owner_count == 2
        assert manifest.superseded_count == 0
        assert manifest.reconcile() == ()

    def test_explicit_household_list_scopes_the_manifest(self) -> None:
        store, duncan, renata = _store_with_one_household()
        store.create_household(HH2, "Other household", people=[])
        manifest = build_roster_manifest(store, [HH1], cohort_label="scoped")
        assert manifest.households == (HH1,)
        assert manifest.household_count == 1
        assert manifest.profile_count == 2

    def test_duplicated_household_input_is_counted_once(self) -> None:
        """Plan §3: household input ids are deduplicated, so naming HH1 twice yields the
        same denominator as naming it once rather than double-counting every profile."""
        store, duncan, renata = _store_with_one_household()
        once = build_roster_manifest(store, [HH1], cohort_label="cohort-1")
        twice = build_roster_manifest(store, [HH1, HH1], cohort_label="cohort-1")
        assert twice.households == (HH1,)
        assert twice.household_count == once.household_count == 1
        assert twice.profile_count == once.profile_count == 2
        assert twice.effective_owner_count == once.effective_owner_count == 2
        assert twice.manifest_checksum == once.manifest_checksum
        assert twice.reconcile() == ()

    def test_default_households_cover_the_whole_store(self) -> None:
        store, duncan, renata = _store_with_one_household()
        store.create_household(HH2, "Other household", people=[])
        manifest = build_roster_manifest(store, cohort_label="whole-store")
        assert set(manifest.households) == {HH1, HH2}
        assert manifest.household_count == 2
        # HH2 has no profiled adults yet, so it contributes zero profile rows.
        assert manifest.profile_count == 2


class TestSupersessionMarksEffectiveOwnerState:
    def test_superseded_profile_is_excluded_from_the_denominator(self) -> None:
        # ADR-0024 §1: a repair supersedes one profile in favour of another person's
        # existing profile (a merge) or a freshly instantiated one (a split) — never the
        # same person re-instantiated under a second basis, which the store itself refuses.
        # A duplicate-entry person merging into the survivor "duncan" exercises the merge case.
        store, duncan, renata = _store_with_one_household()
        store.people[PersonId("duncan-dup")] = Person(
            person_id=PersonId("duncan-dup"),
            household_id=HH1,
            full_name="Duncan Rutledge (duplicate entry)",
            kind=PersonKind.candidate,
        )
        duplicate = store.instantiate_profile(
            _profile(
                HH1, "duncan-dup", "Duncan Rutledge (duplicate entry)", source_ref="patron_crm:dup"
            )
        )
        store.supersede_profile(
            ProfileSupersession(
                superseded_profile_id=duplicate.profile_id,
                successor_profile_id=duncan.profile_id,
                repair_kind=ProfileRepairKind.MERGE,
                operator="ops.astra",
                reason="duplicate CRM entry merged into the survivor profile",
                disposition_ref="disposition-42",
                repaired_at=NOW,
            )
        )

        manifest = build_roster_manifest(store, cohort_label="cohort-superseded")

        # Three profile rows total (the duplicate, duncan, renata), but only two are effective
        # owners — the superseded duplicate is counted and named, not dropped.
        assert manifest.profile_count == 3
        assert manifest.effective_owner_count == 2
        assert manifest.superseded_count == 1

        by_id = {row.profile_id: row for row in manifest.profiles}
        superseded_row = by_id[duplicate.profile_id]
        assert superseded_row.is_effective_owner is False
        assert superseded_row.superseded_by == duncan.profile_id

        survivor_row = by_id[duncan.profile_id]
        assert survivor_row.is_effective_owner is True
        assert survivor_row.superseded_by is None

        assert manifest.reconcile() == ()


class TestSourceReceipts:
    def test_source_receipt_is_carried_verbatim(self) -> None:
        store, duncan, renata = _store_with_one_household()
        manifest = build_roster_manifest(store, cohort_label="cohort-receipts")
        by_person = {row.person_id: row for row in manifest.profiles}
        assert by_person[PersonId("duncan")].source_receipt == "patron_crm:import-1"

    def test_missing_source_ref_falls_back_to_the_named_unsourced_marker(self) -> None:
        """Defensive: today's ``PersonProfile`` validator always requires a source ref for a
        runtime-instantiated profile, but the manifest's own read must never fabricate one
        if a future basis or a foreign store ever hands it a blank ref."""
        store, duncan, renata = _store_with_one_household()
        # bypasses validation deliberately -- model_copy does not re-run validators, and
        # this constructs exactly the row shape a defensive read must survive.
        blank_ref_duncan = duncan.model_copy(update={"instantiation_source_ref": None})
        store.person_profiles[str(duncan.profile_id)] = blank_ref_duncan

        manifest = build_roster_manifest(store, cohort_label="cohort-unsourced")
        by_person = {row.person_id: row for row in manifest.profiles}
        assert by_person[PersonId("duncan")].source_receipt == UNSOURCED_RECEIPT


class TestDeterminism:
    def test_same_store_state_gives_the_same_checksum(self) -> None:
        store, duncan, renata = _store_with_one_household()
        first = build_roster_manifest(store, cohort_label="cohort-1")
        second = build_roster_manifest(store, cohort_label="cohort-1")
        assert first.manifest_checksum == second.manifest_checksum
        assert first.as_document() == second.as_document()

    def test_a_different_cohort_label_changes_the_checksum(self) -> None:
        store, duncan, renata = _store_with_one_household()
        first = build_roster_manifest(store, cohort_label="cohort-1")
        second = build_roster_manifest(store, cohort_label="cohort-2")
        assert first.manifest_checksum != second.manifest_checksum

    def test_a_new_profile_changes_the_checksum(self) -> None:
        store, duncan, renata = _store_with_one_household()
        before = build_roster_manifest(store, cohort_label="cohort-1")
        store.create_household(HH2, "Second household", people=[])
        after = build_roster_manifest(store, cohort_label="cohort-1")
        assert before.manifest_checksum != after.manifest_checksum

    def test_household_order_does_not_change_the_checksum(self) -> None:
        """The manifest is a set-like snapshot, not an ordered log: two builds naming the
        same households in a different order must reconcile to the same document."""
        store, duncan, renata = _store_with_one_household()
        store.create_household(HH2, "Second household", people=[])
        forward = build_roster_manifest(store, [HH1, HH2], cohort_label="cohort-1")
        backward = build_roster_manifest(store, [HH2, HH1], cohort_label="cohort-1")
        assert forward.manifest_checksum == backward.manifest_checksum


class TestReconciliation:
    def test_a_profile_naming_an_unlisted_household_is_flagged(self) -> None:
        manifest = RosterManifest(
            cohort_label="broken",
            households=(HH1,),
            profiles=(
                ProfileManifestEntry(
                    household_id=HH2,
                    person_id=PersonId("ghost"),
                    profile_id=ProfileId("profile-ghost"),
                    display_name="Ghost",
                    instantiation_basis="first_party_declaration",
                    source_receipt="patron_crm:1",
                    is_effective_owner=True,
                    superseded_by=None,
                ),
            ),
        )
        problems = manifest.reconcile()
        assert any("not in this manifest" in problem for problem in problems)

    def test_a_dangling_successor_reference_is_flagged(self) -> None:
        manifest = RosterManifest(
            cohort_label="broken-lineage",
            households=(HH1,),
            profiles=(
                ProfileManifestEntry(
                    household_id=HH1,
                    person_id=PersonId("duncan"),
                    profile_id=ProfileId("profile-duncan"),
                    display_name="Duncan",
                    instantiation_basis="first_party_declaration",
                    source_receipt="patron_crm:1",
                    is_effective_owner=False,
                    superseded_by=ProfileId("profile-does-not-exist"),
                ),
            ),
        )
        problems = manifest.reconcile()
        assert any("not a profile this manifest holds" in problem for problem in problems)

    def test_duplicate_household_is_flagged(self) -> None:
        manifest = RosterManifest(cohort_label="dupe", households=(HH1, HH1), profiles=())
        assert any("duplicate household" in problem for problem in manifest.reconcile())

    def test_duplicate_profile_id_is_flagged(self) -> None:
        row = ProfileManifestEntry(
            household_id=HH1,
            person_id=PersonId("duncan"),
            profile_id=ProfileId("profile-duncan"),
            display_name="Duncan",
            instantiation_basis="first_party_declaration",
            source_receipt="patron_crm:1",
            is_effective_owner=True,
            superseded_by=None,
        )
        manifest = RosterManifest(
            cohort_label="dupe-profile", households=(HH1,), profiles=(row, row)
        )
        assert any("duplicate profile" in problem for problem in manifest.reconcile())


class TestCohortLabel:
    def test_blank_cohort_label_is_rejected(self) -> None:
        store, duncan, renata = _store_with_one_household()
        with pytest.raises(ValueError, match="cohort"):
            build_roster_manifest(store, cohort_label="  ")


class TestMarkdownRendering:
    def test_denominator_inventory_states_the_counts_and_every_row(self) -> None:
        store, duncan, renata = _store_with_one_household()
        manifest = build_roster_manifest(store, cohort_label="cohort-render")
        rendered = denominator_inventory_markdown(manifest)
        assert "Effective owners (the coverage denominator): 2" in rendered
        assert "Superseded (excluded from the denominator): 0" in rendered
        assert manifest.manifest_checksum in rendered
        assert "Duncan Rutledge" in rendered
        assert "Renata Rutledge" in rendered

    def test_no_percentage_or_recommendation_language(self) -> None:
        """A denominator inventory is not a coverage report (#256's original defect was
        publishing a percentage with no checkable denominator); this document states no
        percentage of its own."""
        store, duncan, renata = _store_with_one_household()
        manifest = build_roster_manifest(store, cohort_label="cohort-render")
        rendered = denominator_inventory_markdown(manifest)
        assert "%" not in rendered
