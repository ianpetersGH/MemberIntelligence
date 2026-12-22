from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pytest

from mip_contracts.domain import Person
from mip_contracts.enums import PersonKind
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_ingest.bootstrap_roster import (
    apply_manifest,
    approve_manifest,
    build_manifest,
    build_name_review,
    build_reconciliation,
    resolve_name_review,
    resolve_reconciliation,
    sync_roster_aliases,
)

SOURCE = b"""last_name,first_name_spouse_1,first_name_spouse_2,seasonal_membership,new_member,business_owner
Example,Ada,Grace,No,Yes,No
"""
ALIAS_SOURCE = b"""last_name,first_name_spouse_1,first_name_spouse_2,seasonal_membership,new_member,business_owner
Kessler,Buddy (Bernard),,No,No,No
"""


def test_reconciled_roster_apply_preserves_postgres_identity_and_enrichment(pg_store) -> None:
    pg_store.inventory = DEFAULT_SLOT_INVENTORY
    existing_household = HouseholdId("existing-household")
    existing_person = Person(
        person_id=PersonId("existing-person"),
        household_id=existing_household,
        full_name="Ada Example",
        spouse_name="Historical Spouse Value",
        kind=PersonKind.candidate,
        age_band="55-64",
    )
    pg_store.create_household(
        existing_household,
        "Historical Household Label",
        people=[existing_person],
    )
    pg_store._conn.execute(
        """INSERT INTO research_run
               (run_id, household_id, call_site, prompt_version, identity_status,
                outcome, cache_key)
           VALUES ('legacy-run', %s, 'R1', 'legacy-v1', 'CONFIRMED',
                   'completed', 'legacy-cache')""",
        (existing_household,),
    )
    proposed = build_manifest(
        SOURCE,
        generated_at=datetime(2026, 8, 23, 18, tzinfo=UTC),
    )
    reconciliation = build_reconciliation(
        pg_store,
        proposed.model_dump_json().encode(),
        generated_at=datetime(2026, 8, 23, 18, 30, tzinfo=UTC),
    )
    document = reconciliation.model_dump(mode="json")
    document["overlaps"][0]["decision"] = "same_person"
    document["overlaps"][0]["decision_ref"] = "operator-match:existing-person"
    resolved = resolve_reconciliation(
        pg_store,
        SOURCE,
        proposed.model_dump_json().encode(),
        json.dumps(document).encode(),
    )
    approved = approve_manifest(
        SOURCE,
        resolved.model_dump_json().encode(),
        reviewed_by="Test Operator",
        decision_ref="operator-review:2026-08-23",
        source_effective_date=date(2026, 8, 6),
        reviewed_at=datetime(2026, 8, 23, 19, tzinfo=UTC),
    )

    first = apply_manifest(
        pg_store,
        SOURCE,
        approved.model_dump_json().encode(),
        vault_path="vault/bootstrap/postgres.csv.enc",
        applied_at=datetime(2026, 8, 23, 20, tzinfo=UTC),
    )
    replay = apply_manifest(
        pg_store,
        SOURCE,
        approved.model_dump_json().encode(),
        vault_path="vault/bootstrap/postgres-replay.csv.enc",
        applied_at=datetime(2026, 8, 23, 21, tzinfo=UTC),
    )

    preserved = pg_store.person_by_id(PersonId("existing-person"))
    assert preserved is not None
    assert preserved.kind is PersonKind.member
    assert preserved.spouse_name == "Historical Spouse Value"
    assert preserved.age_band == "55-64"
    assert pg_store.snapshot(existing_household).label == "Historical Household Label"
    assert len(pg_store.profiles_for_household(existing_household)) == 2
    legacy_run = pg_store._conn.execute(
        "SELECT household_id, person_id, profile_id FROM research_run WHERE run_id='legacy-run'"
    ).fetchone()
    assert legacy_run == {
        "household_id": "existing-household",
        "person_id": None,
        "profile_id": None,
    }
    assert (first.households_created, first.people_created, first.profiles_created) == (0, 1, 2)
    assert (first.facts_written, first.facts_reused) == (4, 0)
    assert (replay.households_created, replay.people_created, replay.profiles_created) == (0, 0, 0)
    assert (replay.facts_written, replay.facts_reused) == (0, 4)


@pytest.mark.postgres
def test_postgres_roster_alias_sync_matches_memory_semantics(pg_store) -> None:
    proposed = build_manifest(ALIAS_SOURCE)
    review = build_name_review(proposed.model_dump_json().encode())
    review_document = review.model_dump(mode="json")
    review_document["reviews"][0].update(
        {
            "reviewed_display_name": "Buddy Kessler",
            "decision_ref": "operator-name-review:alias",
            "alias_disposition": "attest",
        }
    )
    review_payload = json.dumps(review_document).encode()
    resolved = resolve_name_review(
        ALIAS_SOURCE,
        proposed.model_dump_json().encode(),
        review_payload,
    )
    approved = approve_manifest(
        ALIAS_SOURCE,
        resolved.model_dump_json().encode(),
        reviewed_by="Test Operator",
        decision_ref="operator-review:alias",
        source_effective_date=date(2026, 8, 6),
        reviewed_at=datetime(2026, 8, 23, 19, tzinfo=UTC),
    )
    manifest_payload = approved.model_dump_json().encode()
    apply_manifest(
        pg_store,
        ALIAS_SOURCE,
        manifest_payload,
        vault_path="vault/bootstrap/postgres-alias.csv.enc",
    )
    person_id = PersonId(approved.households[0].profiles[0].person_id)
    imported = pg_store.person_by_id(person_id)
    assert imported is not None
    enriched = imported.model_copy(
        update={
            "name_variants": [],
            "tier": "founding",
            "cohort": "legacy",
            "crm_ref": "crm-123",
            "age_band": "55-64",
            "spouse_name": "Preserved Spouse",
        }
    )
    pg_store.update_person_from_source(enriched)

    dry_run = sync_roster_aliases(pg_store, manifest_payload, review_payload, apply=False)
    applied = sync_roster_aliases(pg_store, manifest_payload, review_payload, apply=True)
    replay = sync_roster_aliases(pg_store, manifest_payload, review_payload, apply=True)

    assert dry_run.person_update_count == 1
    assert applied.person_update_count == 1
    assert replay.person_update_count == 0
    persisted = pg_store.person_by_id(person_id)
    assert persisted is not None
    assert persisted.model_dump(exclude={"updated_at"}) == enriched.model_copy(
        update={"name_variants": ["Bernard"]}
    ).model_dump(exclude={"updated_at"})
    audits = pg_store.audit_for("person", str(person_id))
    assert len([row for row in audits if row.actor == "alias-sync:operator-name-review:alias"]) == 1
