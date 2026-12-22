"""The manual seed inlet, end to end (MVP step 3).

Each test names the rail it guards. The AC is the last four: a seeded fixture person yields
a snapshot with correct facts, UNKNOWN-by-default slots, an audit trail and a queue row, and
a re-seed updates via supersession rather than overwriting.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from seed_fixtures import MEMBER_YAML, SEED_YAML, make_adapter

from mip_contracts.birth_date import BirthDatePrecision
from mip_contracts.config import ManualSeedFile
from mip_contracts.enums import (
    EntryKind,
    PersonKind,
    ResolvedBy,
    SeedKind,
    SlotState,
    SourceKind,
)
from mip_contracts.errors import NotInMVP
from mip_contracts.ingest import DateRange
from mip_contracts.testing import GOLDEN_MANUAL_SEED, InMemoryStore
from mip_contracts.testing.conformance import check_ingest_source_conformance
from mip_ingest import (
    ADAPTER_REGISTRY,
    IDENTITY_FACT_PREFIX,
    OPERATOR_PROVENANCE_SOURCE,
    ManualSeedAdapter,
    Vault,
    age_band_for_dob,
    household_id_for,
    load_seed_file,
    minimize_person,
    run_nightly,
)
from mip_ingest.identity import source_fingerprint
from mip_ingest.seed import CandidateSeed

# --------------------------------------------------------------------------------------
# The adapter seam
# --------------------------------------------------------------------------------------


def test_manual_seed_adapter_passes_the_ingest_conformance_suite(adapter) -> None:
    check_ingest_source_conformance(adapter)


def test_an_empty_adapter_is_still_conformant() -> None:
    """The registry holds the class; the conformance suite constructs it with no files."""
    check_ingest_source_conformance(ManualSeedAdapter())


def test_the_registry_holds_each_working_adapter() -> None:
    assert set(ADAPTER_REGISTRY) == {"manual_seed", "county_deeds_area", "nys_parcel_area"}


def test_the_other_adapters_are_absent_not_silently_empty() -> None:
    with pytest.raises(NotInMVP):
        run_nightly()


def test_operator_silence_is_never_absence() -> None:
    """An operator who did not mention a fact has not declared it absent (Functional §4)."""
    assert ManualSeedAdapter.completeness == "unestablished"


# --------------------------------------------------------------------------------------
# 1 — the vault
# --------------------------------------------------------------------------------------


def test_raw_lands_in_the_vault_before_it_is_parsed(seed_file: Path, vault_root: Path) -> None:
    adapter = make_adapter(seed_file, vault_root=vault_root)
    batch = adapter.pull(DateRange(start=date(2026, 1, 1), end=date(2026, 1, 31)))
    vaulted = Path(batch.payload[0]["vault_path"])
    assert vaulted.exists()
    assert Vault(vault_root).read(vaulted).decode("utf-8") == SEED_YAML


def test_the_vault_is_immutable_and_idempotent(tmp_path: Path, vault_root: Path) -> None:
    vault = Vault(vault_root)
    first = vault.store(b"payload", source_id="manual_seed", filename="person.yaml")
    second = vault.store(b"payload", source_id="manual_seed", filename="person.yaml")
    changed = vault.store(b"other", source_id="manual_seed", filename="person.yaml")
    assert first == second, "the same bytes vault once"
    assert changed != first, "changed bytes land beside the original, never over it"
    assert vault.read(first) == b"payload"


def test_notes_are_vaulted_and_never_become_a_fact(store: InMemoryStore, adapter) -> None:
    """`notes` is free text: vaulted, never rendered, never in a prompt (MVP §5.1)."""
    run = adapter.seed_into(store)
    blob = repr([fact.model_dump() for fact in store.facts.values()])
    assert "never leaves the box" not in blob
    assert "never leaves the box" in adapter.vault.read(run.receipts[0].vault_path).decode(), (
        "the vault keeps everything the canonical store deliberately drops"
    )


def test_seed_without_typed_additions_keeps_the_legacy_canonical_body(adapter) -> None:
    batch = adapter.pull(DateRange(start=date(2026, 1, 1), end=date(2026, 1, 31)))
    person_row = adapter.parse(batch)[0]

    assert person_row.body == {
        "name": "Jane Doe",
        "spouse_name": "John Doe",
        "municipality": "Brooklyn, NY",
        "occupation_hint": "fintech founder",
        "disambiguators": ["has_children", "frequent_visitor"],
        "kind": "candidate",
    }
    assert "birth_date_precision" not in GOLDEN_MANUAL_SEED.person.model_dump()


# --------------------------------------------------------------------------------------
# 2 — typed DOB plus derived age band at write (F2.5)
# --------------------------------------------------------------------------------------


def test_a_dob_is_retained_at_exact_precision_and_buckets_before_validation() -> None:
    minimized = minimize_person({"name": "Jane Doe", "dob": "1979-04-02"}, today=date(2026, 7, 30))
    assert minimized == {
        "name": "Jane Doe",
        "age_band": "40s",
        "birth_date": date(1979, 4, 2),
        "birth_date_precision": "exact",
    }
    assert "dob" not in minimized


@pytest.mark.parametrize(
    ("dob", "band"),
    [
        ("2010-01-01", "under_20"),
        ("1996-01-01", "30s"),
        ("1979-04-02", "40s"),
        ("1930-01-01", "80_plus"),
    ],
)
def test_age_bands_bucket_at_write(dob: str, band: str) -> None:
    assert age_band_for_dob(dob, today=date(2026, 7, 30)) == band


def test_a_seed_file_carrying_a_dob_stores_a_band_and_verified_birth_date_fact(
    tmp_path: Path, vault_root: Path, store: InMemoryStore
) -> None:
    path = tmp_path / "dob.yaml"
    path.write_text(
        'person:\n  name: "Dee Oh Bee"\n  municipality: "Alderbrook, NY"\n'
        '  dob: "1979-04-02"\nkind: candidate\n'
    )
    adapter = make_adapter(path, vault_root=vault_root)
    run = adapter.seed_into(store)
    person = next(iter(store.people.values()))
    assert person.age_band == age_band_for_dob("1979-04-02")
    assert not hasattr(person, "dob")
    birth_facts = [fact for fact in store.facts.values() if fact.category == "identity.birth_date"]
    assert len(birth_facts) == 1
    assert birth_facts[0].body["value"] == "1979-04-02"
    assert birth_facts[0].body["precision"] == "exact"
    assert birth_facts[0].body["verified_by"] == "operator"
    assert birth_facts[0].person_id == person.person_id
    assert Vault(vault_root).read(run.receipts[0].vault_path).decode().count("1979-04-02") == 1


@pytest.mark.parametrize(
    ("raw_birth_date", "precision", "band"),
    [
        ("1980", BirthDatePrecision.year, "40s"),
        ("1980-04", BirthDatePrecision.month, "40s"),
        ("1980-04-02", BirthDatePrecision.exact, "40s"),
        ("1986", BirthDatePrecision.year, "unknown"),
        ("1986-07", BirthDatePrecision.month, "unknown"),
    ],
)
def test_partial_birth_dates_keep_precision_and_never_guess_a_straddling_band(
    raw_birth_date: str,
    precision: BirthDatePrecision,
    band: str,
) -> None:
    parsed = load_seed_file(
        (
            'person:\n  name: "Jane Doe"\n  municipality: "Alderbrook, NY"\n'
            f'  birth_date: "{raw_birth_date}"\n'
        ).encode(),
        today=date(2026, 7, 30),
    )
    assert parsed.person.birth_date_precision is precision
    assert parsed.person.age_band == band
    assert ManualSeedFile.model_validate_json(parsed.model_dump_json()) == parsed


def test_birth_date_does_not_enter_the_person_identity_hash() -> None:
    with_dob = load_seed_file(
        b'person:\n  name: "Jane Doe"\n  municipality: "Alderbrook, NY"\n  birth_date: "1980-05-03"\n',
        today=date(2026, 7, 30),
    )
    without_dob = load_seed_file(
        b'person:\n  name: "Jane Doe"\n  municipality: "Alderbrook, NY"\n  age_band: "40s"\n',
        today=date(2026, 7, 30),
    )
    assert with_dob.person.age_band == without_dob.person.age_band == "40s"
    identity_hash = source_fingerprint(
        name=with_dob.person.name,
        municipality=with_dob.person.municipality,
        age_band=with_dob.person.age_band,
        spouse_name=with_dob.person.spouse_name,
    )
    assert identity_hash == ("4a32461a19fafc0befbce2d59ec8e7a94bf049f094ceed75e2be037ac110ebfe")


def test_birth_date_shape_and_explicit_precision_cannot_contradict() -> None:
    with pytest.raises(ValueError, match="YYYY, YYYY-MM, or YYYY-MM-DD"):
        load_seed_file(
            b'person:\n  name: "Jane Doe"\n  municipality: "Alderbrook, NY"\n  birth_date: "1980-4"\n'
        )
    with pytest.raises(ValueError, match="precision contradicts"):
        ManualSeedFile.model_validate(
            {
                "person": {
                    "name": "Jane Doe",
                    "municipality": "Alderbrook, NY",
                    "age_band": "40s",
                    "birth_date": "1980",
                    "birth_date_precision": "exact",
                }
            }
        )


def test_seed_without_permission_state_writes_identity(
    seed_file: Path, vault_root: Path, store: InMemoryStore
) -> None:
    """A direct adapter call admits a roster seed without a separate permission record."""
    adapter = ManualSeedAdapter(paths=[seed_file], vault=Vault(vault_root))

    adapter.seed_into(store)

    assert store.households and store.people and store.source_refs and store.facts


# --------------------------------------------------------------------------------------
# 3/4 — canonical spine and UNKNOWN-by-default slots (F2.6)
# --------------------------------------------------------------------------------------


def test_every_applicable_slot_is_initialised_unknown(store: InMemoryStore, adapter) -> None:
    """F2.6 calls the lapse of this rule the most likely bug in the whole system."""
    run = adapter.seed_into(store)
    household = run.receipts[0].household
    snapshot = store.snapshot(household)
    resolved = {slot.slot_name for slot in snapshot.slots if slot.state is not SlotState.UNKNOWN}
    assert len(snapshot.slots) == run.receipts[0].slots_initialized
    assert resolved == {"second_home_owner"}, "only what the operator asserted is resolved"
    assert all(
        slot.state is SlotState.UNKNOWN
        for slot in snapshot.slots
        if slot.slot_name != "second_home_owner"
    )


def test_the_household_id_is_deterministic_from_name_and_municipality() -> None:
    assert household_id_for("Jane Doe", "Brooklyn, NY") == household_id_for(
        "  jane   DOE, Jr. ", "brooklyn ny"
    )


def test_a_candidate_seeds_a_candidate_and_a_member_seeds_a_member(
    tmp_path: Path, vault_root: Path, store: InMemoryStore
) -> None:
    member = tmp_path / "member.yaml"
    member.write_text(MEMBER_YAML)
    make_adapter(member, vault_root=vault_root).seed_into(store)
    assert next(iter(store.people.values())).kind is PersonKind.member


# --------------------------------------------------------------------------------------
# 5/6 — operator facts and the resolutions that cite them
# --------------------------------------------------------------------------------------


def test_operator_facts_carry_operator_seed_provenance(store: InMemoryStore, adapter) -> None:
    run = adapter.seed_into(store)
    facts = store.facts_for(run.receipts[0].household)
    assert facts
    for fact in facts:
        assert fact.source_kind is SourceKind.operator_seed
        provenance = fact.body["provenance"]
        assert provenance["source"] == OPERATOR_PROVENANCE_SOURCE
        assert provenance["as_of"] is not None
        assert 0.0 <= provenance["confidence"] <= 1.0
        assert provenance["value"] == fact.body["value"]


def test_the_identity_anchors_the_research_seed_narrows_from_are_facts(
    store: InMemoryStore, adapter
) -> None:
    """The inlet collects more than a ResearchSeed carries; the anchors it *does* carry
    land as facts, so ``research`` can read them without ``ingest`` and ``research`` ever
    meeting (MVP §3.6)."""
    run = adapter.seed_into(store)
    categories = {fact.category for fact in store.facts_for(run.receipts[0].household)}
    for anchor in ("name", "municipality", "age_band", "spouse_name", "occupation_hint"):
        assert f"{IDENTITY_FACT_PREFIX}{anchor}" in categories


def test_an_operator_assertion_resolves_its_slot_and_cites_its_fact(
    store: InMemoryStore, adapter
) -> None:
    """`second_home_owner: true` resolves CONFIRMED with the operator fact as fact_ref."""
    run = adapter.seed_into(store)
    household = run.receipts[0].household
    slot = store.snapshot(household).slot("second_home_owner")
    assert slot is not None
    assert slot.state is SlotState.CONFIRMED
    assert slot.fact_ref is not None
    cited = store.facts[slot.fact_ref]
    assert cited.category == "second_home_owner"
    assert cited.source_kind is SourceKind.operator_seed


def test_operator_evidence_is_deterministic_tier_not_research(
    store: InMemoryStore, adapter
) -> None:
    """`research_contributed` staying False is what keeps the research-free variant honest."""
    run = adapter.seed_into(store)
    slot = store.snapshot(run.receipts[0].household).slot("second_home_owner")
    assert slot is not None
    assert slot.resolved_by is ResolvedBy.deterministic
    assert slot.research_contributed is False


def test_seeding_writes_an_audit_trail(store: InMemoryStore, adapter) -> None:
    adapter.seed_into(store)
    actions = {(row.action, row.object_kind) for row in store.audit}
    assert ("create", "household") in actions
    assert ("append", "fact") in actions
    assert ("resolve", "slot") in actions
    assert ("fire", "candidate_queue") not in actions, (
        "ingest does not write the queue; entry does (Architecture C.2)"
    )
    assert any(row.actor == "ingest:manual_seed" for row in store.audit)


# --------------------------------------------------------------------------------------
# 7 — the candidate handoff
# --------------------------------------------------------------------------------------


def test_a_candidate_owes_a_queue_event_and_a_member_owes_none(
    tmp_path: Path, vault_root: Path, store: InMemoryStore, seed_file: Path
) -> None:
    member = tmp_path / "member.yaml"
    member.write_text(MEMBER_YAML)
    fired: list[CandidateSeed] = []
    make_adapter(seed_file, member, vault_root=vault_root).seed_into(
        store, on_candidate=fired.append
    )
    assert len(fired) == 1, "an exemplar member is seeded the same way with no queue event"
    assert fired[0].household.startswith("hh-source-")


def test_the_kind_flag_overrides_the_file(
    seed_file: Path, vault_root: Path, store: InMemoryStore
) -> None:
    """`mip seed <file> --kind member` seeds an exemplar from a candidate file."""
    fired: list[CandidateSeed] = []
    adapter = make_adapter(seed_file, vault_root=vault_root, kind=SeedKind.member)
    run = adapter.seed_into(store, on_candidate=fired.append)
    assert run.receipts[0].kind is SeedKind.member
    assert fired == []
    assert next(iter(store.people.values())).kind is PersonKind.member


def test_ingest_never_writes_the_queue_itself(store: InMemoryStore, adapter) -> None:
    adapter.seed_into(store)  # no hook supplied
    assert store.queue == [], (
        "candidate_queue has exactly one writer and it is `entry` (Architecture C.2)"
    )


def test_seed_without_consent_or_suppression_rows_reaches_the_queue(
    store: InMemoryStore, adapter
) -> None:
    """The queue row is real, and its reason rides to the dossier (Functional §2)."""
    from mip_contracts.entry import MANUAL_SEED_SURFACED_BY, CandidateEvent

    def fire(candidate: CandidateSeed) -> None:
        store.fire(
            CandidateEvent(
                household=candidate.household,
                person=candidate.person,
                kind=EntryKind.manual_seed,
                strength=candidate.strength,
                fired_at=candidate.fired_at,
                surfaced_by=candidate.surfaced_by,
            )
        )

    adapter.seed_into(store, on_candidate=fire)
    assert len(store.queue) == 1
    row = store.queue[0]
    assert row.entry is EntryKind.manual_seed
    assert row.surfaced_by == MANUAL_SEED_SURFACED_BY
    assert store._canonical_revisions == {}


# --------------------------------------------------------------------------------------
# The AC: re-seeding supersedes, never overwrites
# --------------------------------------------------------------------------------------


def test_re_seeding_the_same_person_updates_via_supersession(
    seed_file: Path, vault_root: Path, store: InMemoryStore
) -> None:
    adapter = make_adapter(seed_file, vault_root=vault_root)
    first = adapter.seed_into(store).receipts[0]
    second = adapter.seed_into(store).receipts[0]

    assert first.household == second.household
    assert first.created is True
    assert second.created is False and second.reseeded is True
    assert len(store.households) == 1, "one household, not two"

    rows = [f for f in store.facts.values() if f.category == "second_home_owner"]
    assert len(rows) == 2, "facts accrete; the second is a new row, not an edit"
    closed = [f for f in rows if f.valid_to is not None]
    live = [f for f in rows if f.valid_to is None]
    assert len(closed) == 1 and len(live) == 1, "the superseded row is closed, never deleted"
    live_now = [f.category for f in store.facts_for(first.household)]
    assert live_now.count("second_home_owner") == 1, "a read sees one live row per category"


def test_re_seeding_never_resets_a_resolved_slot_to_unknown(
    seed_file: Path, vault_root: Path, store: InMemoryStore
) -> None:
    """Re-initialising would be a total evidence loss dressed as an idempotent write."""
    adapter = make_adapter(seed_file, vault_root=vault_root)
    run = adapter.seed_into(store)
    household = run.receipts[0].household
    store.resolve(household, "capacity_band", SlotState.CONFIRMED, None, ResolvedBy.research)

    adapter.seed_into(store)

    snapshot = store.snapshot(household)
    assert snapshot.slot("capacity_band").state is SlotState.CONFIRMED
    assert snapshot.slot("capacity_band").research_contributed is True
    assert snapshot.slot("second_home_owner").state is SlotState.CONFIRMED


def test_the_golden_seed_fixture_loads_and_narrows_the_same_way() -> None:
    """The MVP §5.1 example and the frozen golden fixture are the same document."""
    parsed = load_seed_file(SEED_YAML.encode("utf-8"))
    assert parsed.person.name == GOLDEN_MANUAL_SEED.person.name
    assert parsed.person.disambiguators == GOLDEN_MANUAL_SEED.person.disambiguators
    assert parsed.facts[0].slot == GOLDEN_MANUAL_SEED.facts[0].slot


def test_a_street_address_in_the_municipality_field_is_refused() -> None:
    """A field-shape check: a municipality is a town or region, and an address typed there
    is the wrong kind of value for the field. The address belongs in ``street_address``."""
    with pytest.raises(ValueError, match="municipality is town/region only"):
        load_seed_file(
            b'person:\n  name: "Jane Doe"\n  municipality: "12 Elm Street, Alderbrook NY"\n'
            b'  age_band: "40s"\n'
        )


def test_a_street_address_in_its_own_field_becomes_an_identity_operator_fact(
    tmp_path: Path, vault_root: Path, store: InMemoryStore
) -> None:
    """ADR-0029 (issue #589): the seed file may carry the household's street address, and
    it lands as an ``identity.street_address`` operator fact beside the other anchors."""
    seed_path = tmp_path / "with-address.yaml"
    seed_path.write_text(
        'person:\n  name: "Jane Doe"\n  municipality: "Alderbrook, NY"\n  age_band: "40s"\n'
        '  street_address: "638 Juniper Meadow Road"\nkind: candidate\n',
        encoding="utf-8",
    )
    parsed = load_seed_file(seed_path.read_bytes())
    assert parsed.person.street_address == "638 Juniper Meadow Road"

    run = ManualSeedAdapter(paths=[seed_path], vault=Vault(vault_root)).seed_into(store)

    facts = store.facts_for(run.receipts[0].household)
    address_facts = [f for f in facts if f.category == f"{IDENTITY_FACT_PREFIX}street_address"]
    assert [fact.body["value"] for fact in address_facts] == ["638 Juniper Meadow Road"]
    assert address_facts[0].source_kind is SourceKind.operator_seed


def test_typed_seed_identity_fields_reach_four_source_grounded_identity_facts(
    tmp_path: Path, vault_root: Path, store: InMemoryStore
) -> None:
    seed_path = tmp_path / "typed-identity.yaml"
    seed_path.write_text(
        'person:\n  name: "Jane Doe"\n  municipality: "Alderbrook, NY"\n'
        '  age_band: "30s"\n  phone: "202-555-0142"\n'
        '  email: "Jane@Example.com"\n  birth_date: "1980-05"\n'
        '  aliases: ["Janie"]\nkind: candidate\n',
        encoding="utf-8",
    )
    parsed = ManualSeedFile.model_validate(
        {
            "person": {
                "name": "Jane Doe",
                "municipality": "Alderbrook, NY",
                "age_band": "40s",
                "phone": "202-555-0142",
                "email": "jane@example.com",
                "birth_date": "1980-05-03",
                "aliases": ["Janie Doe"],
            }
        }
    )
    assert parsed.person.phone == "202-555-0142"
    assert parsed.person.email == "jane@example.com"
    assert parsed.person.birth_date == date(1980, 5, 3)
    assert parsed.person.birth_date_precision is BirthDatePrecision.exact
    assert parsed.person.aliases == ["Janie Doe"]

    run = ManualSeedAdapter(paths=[seed_path], vault=Vault(vault_root)).seed_into(store)
    facts = {
        fact.category: fact
        for fact in store.facts_for(run.receipts[0].household)
        if fact.category
        in {
            "identity.phone",
            "identity.email",
            "identity.birth_date",
            "identity.aliases",
        }
    }
    assert set(facts) == {
        "identity.phone",
        "identity.email",
        "identity.birth_date",
        "identity.aliases",
    }
    assert facts["identity.phone"].body["value"] == "202-555-0142"
    assert facts["identity.email"].body["value"] == "Jane@Example.com"
    assert facts["identity.birth_date"].body == {
        "value": "1980-05-01",
        "note": None,
        "precision": "month",
        "verified_by": "operator",
        "provenance": facts["identity.birth_date"].body["provenance"],
    }
    assert facts["identity.aliases"].body["value"] == ["Janie"]
    assert all(fact.source_kind is SourceKind.operator_seed for fact in facts.values())
    assert all(fact.source_ref == "manual_seed" for fact in facts.values())
    persisted = store.person_by_id(run.receipts[0].person)
    assert persisted is not None
    assert persisted.age_band == "40s", "verified DOB overrides the stale operator band cache"
    assert persisted.name_variants == ["Janie"]


@pytest.mark.parametrize("field,value", [("phone", "555"), ("email", "jane at example dot com")])
def test_malformed_contact_is_refused_at_the_seed_inlet(field: str, value: str) -> None:
    with pytest.raises(ValueError, match=f"recognized {field}"):
        load_seed_file(
            (
                'person:\n  name: "Jane Doe"\n  municipality: "Alderbrook, NY"\n'
                f'  age_band: "40s"\n  {field}: "{value}"\n'
            ).encode()
        )


def test_the_fill_rate_report_tells_the_operator_how_thin_the_seed_is(
    store: InMemoryStore, adapter
) -> None:
    """Completeness will be low everywhere in the MVP; logging it makes low legible."""
    run = adapter.seed_into(store)
    assert run.report.rows == 1
    assert 0.0 < run.report.fill_rates["slots_resolved"] < 0.2
