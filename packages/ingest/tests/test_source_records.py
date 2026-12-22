"""Phase 7.4 immutable source-record coverage for both working ingest paths."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from mip_contracts.config import TerritorialConfig
from mip_contracts.enums import SourceKind
from mip_contracts.errors import SourceRecordImmutable
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.ingest import CanonicalRow, DateRange, RawBatch
from mip_contracts.testing import InMemoryStore
from mip_ingest import ManualSeedAdapter, Vault
from mip_ingest.feeds import TerritorialIngest

NOW = datetime(2026, 8, 4, tzinfo=UTC)


def _seed(path: Path, *, name: str = "Alex Source") -> None:
    path.write_text(
        f'person:\n  name: "{name}"\n  municipality: "Alderbrook, NY"\n  age_band: "unknown"\nkind: candidate\n'
    )


class _Deeds:
    def pull(self, window: DateRange) -> RawBatch:
        return RawBatch(source_id="county_deeds_area", window=window, vault_path="vault/deed")

    def parse(self, raw: RawBatch) -> list[CanonicalRow]:
        return [
            CanonicalRow(
                source_id="county_deeds_area",
                source_kind=SourceKind.enrichment,
                external_ref="instrument-source-record",
                body={
                    "grantee_kind": "person",
                    "grantee_name": "Taylor Deed",
                    "municipality": "Alderbrook",
                    "parcel_ref": None,
                    "instrument_ref": "INST-SOURCE-1",
                    "consideration_band": "1m_2m",
                    "recorded_on": "2026-08-01",
                    "vault_path": "vault/deed",
                },
            )
        ]


class _Parcels:
    def pull(self, window: DateRange) -> RawBatch:
        return RawBatch(source_id="nys_parcel_area", window=window, vault_path="vault/parcel")

    def parse(self, raw: RawBatch) -> list[CanonicalRow]:
        return []


def _territorial(store: InMemoryStore) -> None:
    pipeline = TerritorialIngest(
        deeds=_Deeds(),  # type: ignore[arg-type] - narrow fixture satisfies the called surface
        parcel_factory=lambda refs: _Parcels(),  # type: ignore[arg-type]
        config=TerritorialConfig(),
        now=lambda: NOW,
    )
    pipeline.run(store, DateRange(start=date(2026, 8, 1), end=date(2026, 8, 4)))


def test_every_ingest_path_records_a_source_ref(tmp_path: Path) -> None:
    store = InMemoryStore()
    path = tmp_path / "manual-source.yaml"
    _seed(path)
    run = ManualSeedAdapter(paths=[path], vault=Vault(tmp_path / "vault")).seed_into(store)
    _territorial(store)

    manual_person = run.receipts[0].person
    assert [ref.source_kind.value for ref in store.source_refs_for(manual_person)] == [
        "manual_seed"
    ]
    territorial_person = next(
        person.person_id for person in store.people.values() if person.full_name == "Taylor Deed"
    )
    assert [ref.source_kind.value for ref in store.source_refs_for(territorial_person)] == [
        "territorial_deed"
    ]


def test_same_upstream_id_maps_to_the_same_person(tmp_path: Path) -> None:
    store = InMemoryStore()
    path = tmp_path / "same-upstream.yaml"
    _seed(path, name="Same Upstream")
    adapter = ManualSeedAdapter(paths=[path], vault=Vault(tmp_path / "vault"))
    first = adapter.seed_into(store).receipts[0]
    second = adapter.seed_into(store).receipts[0]

    assert second.person == first.person
    assert second.household == first.household
    assert len(store.source_refs_for(first.person)) == 1


def test_same_named_seed_files_in_different_directories_do_not_share_source_authority(
    tmp_path: Path,
) -> None:
    store = InMemoryStore()
    first_path = tmp_path / "first" / "person.yaml"
    second_path = tmp_path / "second" / "person.yaml"
    first_path.parent.mkdir()
    second_path.parent.mkdir()
    _seed(first_path, name="Casey A. Morgan")
    _seed(second_path, name="Casey B. Morgan")

    receipts = (
        ManualSeedAdapter(paths=[first_path, second_path], vault=Vault(tmp_path / "vault"))
        .seed_into(store)
        .receipts
    )
    first, second = receipts

    assert first.person != second.person
    assert store.person_by_id(first.person).full_name == "Casey A. Morgan"  # type: ignore[union-attr]
    assert store.person_by_id(second.person).full_name == "Casey B. Morgan"  # type: ignore[union-attr]
    assert (
        store.source_refs_for(first.person)[0].upstream_id
        != store.source_refs_for(second.person)[0].upstream_id
    )
    assert store.open_identity_holds(), (
        "the guarded candidate path must hold the middle-name conflict"
    )


def test_source_ref_is_immutable(tmp_path: Path) -> None:
    store = InMemoryStore()
    path = tmp_path / "immutable-source.yaml"
    _seed(path)
    receipt = (
        ManualSeedAdapter(paths=[path], vault=Vault(tmp_path / "vault"))
        .seed_into(store)
        .receipts[0]
    )
    [original] = store.source_refs_for(receipt.person)

    with pytest.raises(SourceRecordImmutable):
        store.record_source_ref(
            receipt.person,
            original.model_copy(update={"payload_fingerprint": "f" * 64}),
        )
    assert store.source_refs_for(receipt.person) == [original]


def test_manual_seed_fact_provenance_drives_a_source_traceable_split(tmp_path: Path) -> None:
    store = InMemoryStore()
    path = tmp_path / "split-manual-source.yaml"
    _seed(path)
    receipt = (
        ManualSeedAdapter(paths=[path], vault=Vault(tmp_path / "vault"))
        .seed_into(store)
        .receipts[0]
    )
    [ref] = store.source_refs_for(receipt.person)

    result = store.repair_split(
        receipt.person,
        [ref],
        reason="manual source was two people",
        operator="operator",
        new_person_id=PersonId("manual-source-split"),
        new_household_id=HouseholdId("manual-source-split-household"),
        apply=True,
    )

    assert set(result.moved_fact_ids) == {str(fact_id) for fact_id in receipt.facts_written}
    assert {
        fact.fact_id for fact in store.facts_for_person(PersonId("manual-source-split"))
    } == set(receipt.facts_written)


def test_in_memory_identity_transaction_rolls_back_on_failure(tmp_path: Path) -> None:
    store = InMemoryStore()
    path = tmp_path / "atomic-source.yaml"
    _seed(path)
    receipt = (
        ManualSeedAdapter(paths=[path], vault=Vault(tmp_path / "vault"))
        .seed_into(store)
        .receipts[0]
    )
    before_people = dict(store.people)
    before_refs = dict(store.source_refs)
    with pytest.raises(RuntimeError, match="force rollback"):
        with store.identity_transaction():
            store.add_person(
                store.people[receipt.person].model_copy(update={"person_id": "rollback-person"})
            )
            raise RuntimeError("force rollback")
    assert store.people == before_people
    assert store.source_refs == before_refs
