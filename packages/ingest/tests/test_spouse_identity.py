"""A seed spouse is an independently matchable household member, never an alias."""

from __future__ import annotations

from pathlib import Path

from mip_contracts.enums import PersonKind
from mip_contracts.testing import InMemoryStore
from mip_enrichment.connectors.deeds import matches_person
from mip_ingest import ManualSeedAdapter, Vault


def _seed(path: Path) -> None:
    path.write_text(
        'person:\n  name: "Jane Doe"\n  spouse_name: "John Doe"\n'
        '  municipality: "Brooklyn, NY"\n  age_band: "40s"\nkind: candidate\n'
    )


def _snapshot(tmp_path: Path):
    path = tmp_path / "spouse.yaml"
    _seed(path)
    store = InMemoryStore()
    receipt = (
        ManualSeedAdapter(paths=[path], vault=Vault(tmp_path / "vault"))
        .seed_into(store)
        .receipts[0]
    )
    return store.snapshot(receipt.household)


def test_seed_spouse_becomes_second_person_in_household(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    assert len(snapshot.people) == 2
    assert {person.full_name for person in snapshot.people} == {"Jane Doe", "John Doe"}
    spouse = next(person for person in snapshot.people if person.full_name == "John Doe")
    assert spouse.kind is PersonKind.household_member


def test_spouse_is_not_a_name_variant_of_the_primary(tmp_path: Path) -> None:
    """Pre-7.4 failure recorded: ``seed.py`` appended the spouse to ``name_variants``."""
    snapshot = _snapshot(tmp_path)
    primary = next(person for person in snapshot.people if person.full_name == "Jane Doe")
    assert "John Doe" not in primary.name_variants


def test_deed_matching_attributes_spouse_activity_to_the_spouse_person(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    spouse = next(person for person in snapshot.people if person.full_name == "John Doe")
    assert matches_person("DOE, JOHN", snapshot.people) == spouse.person_id


def test_spouse_candidate_in_another_household_is_held_not_rehomed(tmp_path: Path) -> None:
    first = tmp_path / "existing-spouse.yaml"
    first.write_text(
        'person:\n  name: "John Doe"\n  municipality: "Brooklyn, NY"\n'
        '  age_band: "40s"\nkind: candidate\n'
    )
    second = tmp_path / "new-household.yaml"
    _seed(second)
    store = InMemoryStore()
    ManualSeedAdapter(paths=[first], vault=Vault(tmp_path / "vault")).seed_into(store)
    run = ManualSeedAdapter(paths=[second], vault=Vault(tmp_path / "vault")).seed_into(store)

    snapshot = store.snapshot(run.receipts[0].household)
    assert {person.full_name for person in snapshot.people} == {"Jane Doe", "John Doe"}
    assert store.open_identity_holds(), "the existing external John Doe remains separate"
