"""Regression tests for conflict-guarded source-record identity matching."""

from __future__ import annotations

import io
from datetime import UTC, datetime
from pathlib import Path

from mip_contracts.testing import InMemoryStore
from mip_ingest import ManualSeedAdapter, Vault
from mip_orchestrator.cli import _print_identity_holds


def _write_seed(
    path: Path,
    *,
    name: str,
    age_band: str | None = None,
    spouse_name: str | None = None,
) -> None:
    lines = ["person:", f'  name: "{name}"', '  municipality: "Alderbrook, NY"']
    lines.append(f'  age_band: "{age_band or "unknown"}"')
    if spouse_name:
        lines.append(f'  spouse_name: "{spouse_name}"')
    lines.append("kind: candidate")
    path.write_text("\n".join(lines) + "\n")


def _seed(
    store: InMemoryStore,
    path: Path,
    vault_root: Path,
    *,
    observed_at: datetime | None = None,
):
    if observed_at is None:
        adapter = ManualSeedAdapter(paths=[path], vault=Vault(vault_root))
    else:
        adapter = ManualSeedAdapter(paths=[path], vault=Vault(vault_root), now=lambda: observed_at)
    return adapter.seed_into(store).receipts[0]


def test_same_name_same_municipality_different_middle_initial_holds_not_merges(
    tmp_path: Path,
) -> None:
    store = InMemoryStore()
    first, second = tmp_path / "first.yaml", tmp_path / "second.yaml"
    _write_seed(first, name="Casey A. Morgan", age_band="40s")
    _write_seed(second, name="Casey B. Morgan", age_band="40s")
    initial = _seed(store, first, tmp_path / "vault")
    incoming = _seed(store, second, tmp_path / "vault")

    assert incoming.person != initial.person
    assert incoming.household != initial.household
    [hold] = store.open_identity_holds()
    assert hold.existing_person_id == initial.person
    assert hold.incoming_person_id == incoming.person
    assert hold.conflicting_fields == {"middle_name_or_initial": ("a", "b")}


def test_same_name_same_municipality_no_conflicts_attaches_and_records_evidence(
    tmp_path: Path,
) -> None:
    store = InMemoryStore()
    first, second = tmp_path / "first.yaml", tmp_path / "second.yaml"
    _write_seed(first, name="Jordan Morgan", age_band="40s")
    _write_seed(second, name="Jordan Morgan", age_band="40s")
    initial = _seed(store, first, tmp_path / "vault")
    incoming = _seed(store, second, tmp_path / "vault")

    assert incoming.person == initial.person
    [decision] = store.merge_decisions_for(initial.person)
    assert decision.method.value == "name_municipality"
    assert set(decision.compared_fields) == {
        "middle_name_or_initial",
        "suffix",
        "age_band",
        "spouse_name",
    }


def test_every_attach_records_a_merge_decision_with_compared_fields(tmp_path: Path) -> None:
    store = InMemoryStore()
    path = tmp_path / "same-source.yaml"
    _write_seed(path, name="Morgan Exact", age_band="40s")
    receipt = _seed(store, path, tmp_path / "vault")
    # Same manual source-file identity, changed payload: this is the only automatic
    # identity-field update authority, and it must retain the exact-source evidence.
    _write_seed(path, name="Morgan Exact", age_band="50s")
    refreshed = _seed(store, path, tmp_path / "vault")
    repeated = _seed(store, path, tmp_path / "vault")

    assert refreshed.person == receipt.person
    assert repeated.person == receipt.person
    [decision] = store.merge_decisions_for(receipt.person)
    assert decision.method.value == "exact_source_id"
    assert set(decision.compared_fields) == {
        "middle_name_or_initial",
        "suffix",
        "age_band",
        "spouse_name",
    }
    assert len(store.merge_decisions_for(receipt.person)) == 1


def test_equal_time_exact_source_corrections_keep_insertion_order_and_are_idempotent(
    tmp_path: Path,
) -> None:
    store = InMemoryStore()
    path = tmp_path / "same-source.yaml"
    observed_at = datetime(2026, 8, 4, tzinfo=UTC)
    _write_seed(path, name="Morgan Exact", age_band="40s")
    receipt = _seed(store, path, tmp_path / "vault", observed_at=observed_at)
    _write_seed(path, name="Morgan Exact", age_band="50s")
    _seed(store, path, tmp_path / "vault", observed_at=observed_at)
    _write_seed(path, name="Morgan Exact", age_band="60s")
    _seed(store, path, tmp_path / "vault", observed_at=observed_at)
    repeated = _seed(store, path, tmp_path / "vault", observed_at=observed_at)

    person = store.person_by_id(receipt.person)
    assert person is not None and person.age_band == "60s"
    assert repeated.person == receipt.person
    decisions = store.merge_decisions_for(receipt.person)
    assert len(decisions) == 2
    assert [decision.decided_at for decision in decisions] == [observed_at, observed_at]
    assert [decision.compared_fields["age_band"] for decision in decisions] == [
        ("40s", "50s"),
        ("50s", "60s"),
    ]


def test_exact_source_refresh_survives_name_and_municipality_correction(tmp_path: Path) -> None:
    store = InMemoryStore()
    path = tmp_path / "same-source.yaml"
    _write_seed(path, name="Morgan Exact", age_band="40s")
    receipt = _seed(store, path, tmp_path / "vault")
    _write_seed(path, name="Morgan Corrected", age_band="40s")
    path.write_text(path.read_text().replace("Alderbrook, NY", "Harrowgate, NY"))

    refreshed = _seed(store, path, tmp_path / "vault")

    assert refreshed.person == receipt.person
    person = store.person_by_id(receipt.person)
    assert person is not None
    assert person.full_name == "Morgan Corrected"
    assert store.households[receipt.household].municipality == "Harrowgate, NY"

    candidate = tmp_path / "candidate.yaml"
    _write_seed(candidate, name="Morgan Corrected", age_band="40s")
    candidate.write_text(candidate.read_text().replace("Alderbrook, NY", "Harrowgate, NY"))
    assert _seed(store, candidate, tmp_path / "vault").person == receipt.person


def test_attach_fills_blanks_but_never_overwrites_existing_identity_fields(tmp_path: Path) -> None:
    """Pre-7.4 failure recorded: the key-derived person upsert overwrote the first row."""
    store = InMemoryStore()
    first, second = tmp_path / "first.yaml", tmp_path / "second.yaml"
    _write_seed(first, name="Jordan A. Morgan")
    _write_seed(second, name="Jordan Morgan", age_band="40s")
    initial = _seed(store, first, tmp_path / "vault")
    incoming = _seed(store, second, tmp_path / "vault")

    assert incoming.person == initial.person
    person = store.person_by_id(initial.person)
    assert person is not None
    assert person.full_name == "Jordan A. Morgan"
    assert person.age_band == "40s"


def test_conflicting_age_band_holds(tmp_path: Path) -> None:
    store = InMemoryStore()
    first, second = tmp_path / "first.yaml", tmp_path / "second.yaml"
    _write_seed(first, name="Taylor Morgan", age_band="40s")
    _write_seed(second, name="Taylor Morgan", age_band="50s")
    _seed(store, first, tmp_path / "vault")
    _seed(store, second, tmp_path / "vault")

    [hold] = store.open_identity_holds()
    assert hold.conflicting_fields == {"age_band": ("40s", "50s")}


def test_hold_appears_in_status_output(tmp_path: Path) -> None:
    store = InMemoryStore()
    first, second = tmp_path / "first.yaml", tmp_path / "second.yaml"
    _write_seed(first, name="Casey A. Morgan", age_band="40s")
    _write_seed(second, name="Casey B. Morgan", age_band="40s")
    _seed(store, first, tmp_path / "vault")
    _seed(store, second, tmp_path / "vault")

    output = io.StringIO()
    _print_identity_holds(store, output)
    assert "identity holds  1 open" in output.getvalue()
    assert "person-source-" in output.getvalue()
