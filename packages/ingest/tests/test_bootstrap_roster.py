from __future__ import annotations

import csv
import io
import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from mip_contracts.domain import Person
from mip_contracts.enums import PersonKind
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.testing import InMemoryStore
from mip_ingest.bootstrap_roster import (
    EXPECTED_HEADERS,
    ManifestReviewStatus,
    apply_manifest,
    approve_manifest,
    build_manifest,
    build_name_review,
    build_reconciliation,
    find_existing_name_overlaps,
    inspect_roster,
    load_manifest,
    parse_roster,
    resolve_name_review,
    resolve_reconciliation,
    sync_roster_aliases,
    verify_manifest,
)

ROOT = Path(__file__).resolve().parents[3]
ROSTER = ROOT / "packages/ingest/tests/fixtures/roster/example-roster.csv"
ALIAS_SOURCE = b"""last_name,first_name_spouse_1,first_name_spouse_2,seasonal_membership,new_member,business_owner
Kessler,Buddy (Bernard),,No,No,No
"""


def _reviewed_alias_artifacts(
    source: bytes = ALIAS_SOURCE,
    *,
    reviewed_display_name: str = "Buddy Kessler",
    alias_disposition: str | None = "attest",
):
    proposed = build_manifest(source, generated_at=datetime(2026, 8, 23, 18, tzinfo=UTC))
    review = build_name_review(
        proposed.model_dump_json().encode(),
        generated_at=datetime(2026, 8, 23, 18, 30, tzinfo=UTC),
    )
    review_document = review.model_dump(mode="json")
    review_document["reviews"][0]["reviewed_display_name"] = reviewed_display_name
    review_document["reviews"][0]["decision_ref"] = "operator-name-review:alias"
    review_document["reviews"][0]["alias_disposition"] = alias_disposition
    review_payload = json.dumps(review_document).encode()
    resolved = resolve_name_review(
        source,
        proposed.model_dump_json().encode(),
        review_payload,
    )
    approved = approve_manifest(
        source,
        resolved.model_dump_json().encode(),
        reviewed_by="Test Operator",
        decision_ref="operator-review:alias",
        source_effective_date=date(2026, 8, 6),
        reviewed_at=datetime(2026, 8, 23, 19, tzinfo=UTC),
    )
    return approved, review_payload


def _accept_flagged_names(source: bytes, manifest):
    review = build_name_review(
        manifest.model_dump_json().encode(),
        generated_at=datetime(2026, 8, 23, 18, 30, tzinfo=UTC),
    )
    document = review.model_dump(mode="json")
    for row in document["reviews"]:
        row["reviewed_display_name"] = row["proposed_display_name"]
        row["decision_ref"] = f"test-name-review:{row['source_profile_key']}"
    return resolve_name_review(
        source,
        manifest.model_dump_json().encode(),
        json.dumps(document).encode(),
    )


def _reordered(payload: bytes) -> bytes:
    reader = csv.reader(io.StringIO(payload.decode("utf-8")))
    rows = list(reader)
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(rows[0])
    writer.writerows(reversed(rows[1:]))
    return stream.getvalue().encode("utf-8")


def test_current_roster_has_the_documented_safe_aggregate_shape() -> None:
    inspection = inspect_roster(ROSTER.read_bytes())

    assert inspection.household_count == 30
    assert inspection.profile_count == 54
    assert inspection.single_profile_households == 6
    assert inspection.seasonal_households == 10
    assert inspection.new_member_households == 5
    assert inspection.business_owner_households == 9
    assert inspection.repeated_surname_groups == 4
    assert inspection.profiles_requiring_name_review > 0
    assert inspection.multi_token_spouse_cells > 0
    assert inspection.alias_notation_cells == 1


def test_reviewed_parenthetical_alias_is_added_during_roster_import() -> None:
    approved, _review = _reviewed_alias_artifacts()
    store = InMemoryStore()

    apply_manifest(
        store,
        ALIAS_SOURCE,
        approved.model_dump_json().encode(),
        vault_path="vault/bootstrap/alias.csv.enc",
    )

    profile = approved.households[0].profiles[0]
    person = store.person_by_id(PersonId(profile.person_id))
    assert person is not None
    assert person.full_name == "Buddy Kessler"
    assert person.name_variants == ["Bernard"]
    assert person.spouse_name is None


def test_display_name_review_without_alias_attestation_adds_no_variant() -> None:
    approved, _review = _reviewed_alias_artifacts(alias_disposition=None)
    store = InMemoryStore()

    apply_manifest(
        store,
        ALIAS_SOURCE,
        approved.model_dump_json().encode(),
        vault_path="vault/bootstrap/display-only.csv.enc",
    )

    person = store.person_by_id(PersonId(approved.households[0].profiles[0].person_id))
    assert person is not None and person.name_variants == []


def test_attested_initial_only_parenthetical_fails_name_form_shape_check() -> None:
    source = ALIAS_SOURCE.replace(b"Buddy (Bernard)", b"Buddy (B.)")
    approved, _review = _reviewed_alias_artifacts(source)
    store = InMemoryStore()

    apply_manifest(
        store,
        source,
        approved.model_dump_json().encode(),
        vault_path="vault/bootstrap/initial-only.csv.enc",
    )

    person = store.person_by_id(PersonId(approved.households[0].profiles[0].person_id))
    assert person is not None and person.name_variants == []


def test_alias_review_does_not_duplicate_a_multi_token_household_surname() -> None:
    source = b"""last_name,first_name_spouse_1,first_name_spouse_2,seasonal_membership,new_member,business_owner
Van Dyke,Buddy Van Dyke (Bernard),,No,No,No
"""
    approved, _review = _reviewed_alias_artifacts(
        source,
        reviewed_display_name="Buddy Van Dyke",
    )
    store = InMemoryStore()

    apply_manifest(
        store,
        source,
        approved.model_dump_json().encode(),
        vault_path="vault/bootstrap/multi-token-surname.csv.enc",
    )

    person = store.person_by_id(PersonId(approved.households[0].profiles[0].person_id))
    assert person is not None
    assert person.full_name == "Buddy Van Dyke"
    assert person.name_variants == ["Bernard"]


def test_reviewed_non_name_parenthetical_does_not_become_an_alias() -> None:
    source = b"""last_name,first_name_spouse_1,first_name_spouse_2,seasonal_membership,new_member,business_owner
Example,Ada (seasonal),,Yes,No,No
"""
    approved, review = _reviewed_alias_artifacts(
        source,
        reviewed_display_name="Ada Example",
        alias_disposition="decline",
    )
    store = InMemoryStore()
    apply_manifest(
        store,
        source,
        approved.model_dump_json().encode(),
        vault_path="vault/bootstrap/seasonal.csv.enc",
    )

    person = store.person_by_id(PersonId(approved.households[0].profiles[0].person_id))
    assert person is not None and person.name_variants == []
    receipt = sync_roster_aliases(store, approved.model_dump_json().encode(), review, apply=False)
    assert receipt.alias_candidate_count == 0
    assert receipt.changes == ()


def test_alias_sync_dry_run_apply_and_replay_preserve_persisted_identity() -> None:
    approved, review = _reviewed_alias_artifacts()
    manifest_payload = approved.model_dump_json().encode()
    store = InMemoryStore()
    apply_manifest(
        store,
        ALIAS_SOURCE,
        manifest_payload,
        vault_path="vault/bootstrap/pre-s3.csv.enc",
    )
    profile = approved.households[0].profiles[0]
    person_id = PersonId(profile.person_id)
    imported = store.person_by_id(person_id)
    assert imported is not None
    enriched = imported.model_copy(
        update={
            "name_variants": ["B. Kessler"],
            "tier": "founding",
            "cohort": "legacy",
            "crm_ref": "crm-123",
            "age_band": "55-64",
            "spouse_name": "Preserved Spouse",
        }
    )
    store.update_person_from_source(enriched)
    before = (
        store.person_by_id(person_id).model_copy(deep=True),
        tuple(store.audit),
        tuple(store.source_refs_for(person_id)),
        tuple(store.facts_for(enriched.household_id)),
    )

    dry_run = sync_roster_aliases(store, manifest_payload, review, apply=False)

    assert dry_run.person_update_count == 1
    assert dry_run.changes[0].additions == ("Bernard",)
    assert (
        store.person_by_id(person_id),
        tuple(store.audit),
        tuple(store.source_refs_for(person_id)),
        tuple(store.facts_for(enriched.household_id)),
    ) == before

    applied = sync_roster_aliases(store, manifest_payload, review, apply=True)
    replay = sync_roster_aliases(store, manifest_payload, review, apply=True)

    assert applied.person_update_count == 1
    assert replay.person_update_count == 0
    persisted = store.person_by_id(person_id)
    assert persisted == enriched.model_copy(update={"name_variants": ["B. Kessler", "Bernard"]})
    alias_audits = [
        row for row in store.audit if row.actor == "alias-sync:operator-name-review:alias"
    ]
    assert len(alias_audits) == 1
    assert alias_audits[0].action == "update"


def test_alias_sync_rejects_edited_review_before_any_write() -> None:
    approved, review = _reviewed_alias_artifacts()
    store = InMemoryStore()
    apply_manifest(
        store,
        ALIAS_SOURCE,
        approved.model_dump_json().encode(),
        vault_path="vault/bootstrap/invalid-review.csv.enc",
    )
    edited = json.loads(review)
    edited["reviews"][0]["source_name_value"] = "Buddy (Unreviewed)"
    before = tuple(store.audit)

    with pytest.raises(ValueError, match="stale or edited"):
        sync_roster_aliases(
            store,
            approved.model_dump_json().encode(),
            json.dumps(edited).encode(),
            apply=True,
        )

    assert tuple(store.audit) == before


def test_manifest_assigns_opaque_unique_ids_and_stays_inert() -> None:
    manifest = build_manifest(
        ROSTER.read_bytes(), generated_at=datetime(2026, 8, 23, 18, tzinfo=UTC)
    )

    assert manifest.review_status is ManifestReviewStatus.proposed
    assert len(manifest.households) == 30
    profiles = [profile for household in manifest.households for profile in household.profiles]
    assert len(profiles) == 54
    assert len({household.household_id for household in manifest.households}) == 30
    assert len({profile.person_id for profile in profiles}) == 54
    assert len({profile.profile_id for profile in profiles}) == 54
    assert all(
        household.last_name not in household.household_id for household in manifest.households
    )
    assert all(profile.source_name_value not in profile.person_id for profile in profiles)
    assert load_manifest(manifest.model_dump_json().encode()) == manifest


def test_alias_review_extension_preserves_historical_manifest_and_review_round_trips() -> None:
    manifest = build_manifest(ALIAS_SOURCE)
    serialized_manifest = manifest.model_dump_json().encode()
    assert b"alias_disposition" not in serialized_manifest
    assert load_manifest(serialized_manifest) == manifest

    review = build_name_review(serialized_manifest)
    historical = review.model_dump(mode="json")
    for row in historical["reviews"]:
        row.pop("alias_disposition")
    historical_payload = json.dumps(historical).encode()

    assert type(review).model_validate_json(historical_payload) == review


def test_row_reordering_preserves_content_identity_and_manifest_binding() -> None:
    source = ROSTER.read_bytes()
    reordered = _reordered(source)
    original = parse_roster(source)
    moved = parse_roster(reordered)
    manifest = build_manifest(source)

    assert original.artifact_sha256 != moved.artifact_sha256
    assert original.source_content_checksum == moved.source_content_checksum
    verified = verify_manifest(reordered, manifest.model_dump_json().encode())
    assert verified.artifact_exact is False
    assert verified.row_reordering_only is True
    assert verified.household_count == 30
    assert verified.profile_count == 54


def test_changed_source_row_requires_correction_review() -> None:
    source = ROSTER.read_bytes()
    manifest = build_manifest(source)
    changed = source.replace(b"Barbury,Winona,Emeric", b"Barbury,Winona,Changed", 1)

    with pytest.raises(ValueError, match="correction/rebind review"):
        verify_manifest(changed, manifest.model_dump_json().encode())


def test_manifest_checksum_refuses_an_unreviewed_edit() -> None:
    manifest = build_manifest(ROSTER.read_bytes())
    document = manifest.model_dump(mode="json")
    document["households"][0]["profiles"][0]["display_name"] = "Changed Name"

    with pytest.raises(ValueError, match="checksum"):
        load_manifest(json.dumps(document).encode())


def test_name_review_resolves_all_flagged_interpretations_before_reconciliation() -> None:
    source = ROSTER.read_bytes()
    proposed = build_manifest(source)
    review = build_name_review(
        proposed.model_dump_json().encode(),
        generated_at=datetime(2026, 8, 23, 18, 30, tzinfo=UTC),
    )
    assert len(review.reviews) == 3
    with pytest.raises(ValueError, match="3 pending"):
        resolve_name_review(
            source,
            proposed.model_dump_json().encode(),
            review.model_dump_json().encode(),
        )

    resolved = _accept_flagged_names(source, proposed)

    assert (
        sum(
            bool(profile.display_name_decision_ref)
            for household in resolved.households
            for profile in household.profiles
        )
        == 3
    )
    assert resolved.review_status is ManifestReviewStatus.proposed
    assert load_manifest(resolved.model_dump_json().encode()) == resolved


def test_approval_seals_review_evidence_and_allows_reviewed_name_edits() -> None:
    source = ROSTER.read_bytes()
    proposed = build_manifest(source)
    document = proposed.model_dump(mode="json")
    document["households"][0]["profiles"][0]["display_name"] = "Reviewed Display Name"
    for household in document["households"]:
        for profile in household["profiles"]:
            if profile["review_reasons"]:
                profile["display_name_decision_ref"] = "operator-name-review:2026-08-23"

    approved = approve_manifest(
        source,
        json.dumps(document).encode(),
        reviewed_by="Test Operator",
        decision_ref="operator-review:2026-08-23",
        source_effective_date=date(2026, 8, 6),
        reviewed_at=datetime(2026, 8, 23, 19, tzinfo=UTC),
    )

    assert approved.review_status is ManifestReviewStatus.approved
    assert approved.reviewed_by == "Test Operator"
    assert approved.source_effective_date == date(2026, 8, 6)
    assert load_manifest(approved.model_dump_json().encode()) == approved


def test_approved_manifest_import_and_replay_are_atomic_and_idempotent() -> None:
    source = ROSTER.read_bytes()
    approved = approve_manifest(
        source,
        _accept_flagged_names(source, build_manifest(source)).model_dump_json().encode(),
        reviewed_by="Test Operator",
        decision_ref="operator-review:2026-08-23",
        source_effective_date=date(2026, 8, 6),
        reviewed_at=datetime(2026, 8, 23, 19, tzinfo=UTC),
    )
    payload = approved.model_dump_json().encode()
    store = InMemoryStore()

    first = apply_manifest(
        store,
        source,
        payload,
        vault_path="vault/bootstrap/first.csv.enc",
        applied_at=datetime(2026, 8, 23, 20, tzinfo=UTC),
    )
    replay = apply_manifest(
        store,
        source,
        payload,
        vault_path="vault/bootstrap/replay.csv.enc",
        applied_at=datetime(2026, 8, 23, 21, tzinfo=UTC),
    )

    assert (first.households_created, first.people_created, first.profiles_created) == (
        30,
        54,
        54,
    )
    assert (first.facts_written, first.facts_reused) == (120, 0)
    assert (replay.households_created, replay.people_created, replay.profiles_created) == (0, 0, 0)
    assert (replay.facts_written, replay.facts_reused) == (0, 120)
    assert len(store.list_households()) == 30
    assert sum(len(store.profiles_for_household(row)) for row in store.list_households()) == 54


def test_existing_exact_name_overlap_refuses_the_entire_import_before_writing() -> None:
    source = ROSTER.read_bytes()
    approved = approve_manifest(
        source,
        _accept_flagged_names(source, build_manifest(source)).model_dump_json().encode(),
        reviewed_by="Test Operator",
        decision_ref="operator-review:2026-08-23",
        source_effective_date=date(2026, 8, 6),
        reviewed_at=datetime(2026, 8, 23, 19, tzinfo=UTC),
    )
    payload = approved.model_dump_json().encode()
    overlapping_name = approved.households[0].profiles[0].display_name
    store = InMemoryStore()
    existing_household = HouseholdId("existing-household")
    store.create_household(
        existing_household,
        f"{overlapping_name} Household",
        people=[
            Person(
                person_id=PersonId("existing-person"),
                household_id=existing_household,
                full_name=overlapping_name,
                kind=PersonKind.member,
                age_band="unknown",
            )
        ],
    )

    overlaps = find_existing_name_overlaps(store, payload)
    assert len(overlaps) == 1
    assert overlaps[0].existing_person_id == "existing-person"
    with pytest.raises(ValueError, match="attended reconciliation"):
        apply_manifest(store, source, payload, vault_path="vault/refused.csv.enc")
    assert store.list_households() == [existing_household]


def test_attended_same_person_decision_preserves_existing_identity_and_enrichment() -> None:
    source = ROSTER.read_bytes()
    proposed = _accept_flagged_names(source, build_manifest(source))
    selected_household = proposed.households[0]
    selected_profile = selected_household.profiles[0]
    store = InMemoryStore()
    existing_household = HouseholdId("existing-household")
    existing_person = Person(
        person_id=PersonId("existing-person"),
        household_id=existing_household,
        full_name=selected_profile.display_name,
        spouse_name="Preserved Historical Value",
        kind=PersonKind.candidate,
        age_band="55-64",
    )
    store.create_household(
        existing_household,
        "Preserved Existing Label",
        people=[existing_person],
    )
    reconciliation = build_reconciliation(
        store,
        proposed.model_dump_json().encode(),
        generated_at=datetime(2026, 8, 23, 18, 30, tzinfo=UTC),
    )
    document = reconciliation.model_dump(mode="json")
    assert len(document["overlaps"]) == 1
    document["overlaps"][0]["decision"] = "same_person"
    document["overlaps"][0]["decision_ref"] = "operator-match:existing-person"

    resolved = resolve_reconciliation(
        store,
        source,
        proposed.model_dump_json().encode(),
        json.dumps(document).encode(),
    )
    resolved_household = next(
        row
        for row in resolved.households
        if any(
            profile.source_profile_key == selected_profile.source_profile_key
            for profile in row.profiles
        )
    )
    resolved_profile = next(
        profile
        for profile in resolved_household.profiles
        if profile.source_profile_key == selected_profile.source_profile_key
    )
    assert resolved_household.household_id == "existing-household"
    assert resolved_household.household_binding.value == "existing"
    assert resolved_profile.person_id == "existing-person"
    assert resolved_profile.person_binding.value == "existing"

    approved = approve_manifest(
        source,
        resolved.model_dump_json().encode(),
        reviewed_by="Test Operator",
        decision_ref="operator-review:2026-08-23",
        source_effective_date=date(2026, 8, 6),
        reviewed_at=datetime(2026, 8, 23, 19, tzinfo=UTC),
    )
    receipt = apply_manifest(
        store,
        source,
        approved.model_dump_json().encode(),
        vault_path="vault/bootstrap/reconciled.csv.enc",
    )

    preserved = store.person_by_id(PersonId("existing-person"))
    assert preserved is not None
    assert preserved.spouse_name == "Preserved Historical Value"
    assert preserved.age_band == "55-64"
    assert preserved.kind is PersonKind.member
    assert store.snapshot(existing_household).label == "Preserved Existing Label"
    assert receipt.households_bound_existing == 1
    assert receipt.people_bound_existing == 1
    assert (receipt.households_created, receipt.people_created, receipt.profiles_created) == (
        29,
        53,
        54,
    )


def test_attended_different_person_decision_allows_distinct_identity() -> None:
    source = ROSTER.read_bytes()
    proposed = _accept_flagged_names(source, build_manifest(source))
    overlapping_name = proposed.households[0].profiles[0].display_name
    store = InMemoryStore()
    existing_household = HouseholdId("existing-household")
    store.create_household(
        existing_household,
        "Unrelated Same Name",
        people=[
            Person(
                person_id=PersonId("different-person"),
                household_id=existing_household,
                full_name=overlapping_name,
                kind=PersonKind.member,
                age_band="unknown",
            )
        ],
    )
    reconciliation = build_reconciliation(store, proposed.model_dump_json().encode())
    document = reconciliation.model_dump(mode="json")
    document["overlaps"][0]["decision"] = "different_person"
    document["overlaps"][0]["decision_ref"] = "operator-distinct:2026-08-23"
    resolved = resolve_reconciliation(
        store,
        source,
        proposed.model_dump_json().encode(),
        json.dumps(document).encode(),
    )
    approved = approve_manifest(
        source,
        resolved.model_dump_json().encode(),
        reviewed_by="Test Operator",
        decision_ref="operator-review:2026-08-23",
        source_effective_date=date(2026, 8, 6),
    )

    receipt = apply_manifest(
        store,
        source,
        approved.model_dump_json().encode(),
        vault_path="vault/bootstrap/distinct.csv.enc",
    )

    assert receipt.households_bound_existing == 0
    assert receipt.people_bound_existing == 0
    assert receipt.households_created == 30
    assert len(store.list_households()) == 31


@pytest.mark.parametrize(
    "payload, message",
    [
        (
            b"last_name,first_name_spouse_1\nExample,Ada\n",
            "headers must exactly match",
        ),
        (
            (",".join(EXPECTED_HEADERS) + "\nExample,Ada,,Maybe,No,No\n").encode(),
            "must be exactly Yes or No",
        ),
        (
            (
                ",".join(EXPECTED_HEADERS) + "\nExample,Ada,,No,No,No\nExample,Ada,,No,No,No\n"
            ).encode(),
            "duplicate roster row",
        ),
    ],
)
def test_strict_source_contract(payload: bytes, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_roster(payload)
