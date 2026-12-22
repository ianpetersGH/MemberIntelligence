"""Issue #295 slice 6 — the preview is read-only against a connection that cannot write.

The orchestrator tests prove *what* ``mip identity ... --dry-run`` says.  This proves the
one property they can only approximate: that the preview writes nothing, over a real
database, against a session that would raise if it tried.

Two controls make that non-vacuous, and both matter:

* the read-only session is shown to refuse a write the repair actually makes — an
  ``instantiate_profile`` through the same connection raises ``ReadOnlySqlTransaction``.
  Without that, "the preview did not error" would prove only that no write was attempted
  *and* that the session might have accepted one;
* the same preview then names ids that are compared for equality with the ids a real apply,
  on the ordinary writable store, goes on to produce.  A read-only preview that were
  merely silent would pass an "it wrote nothing" test perfectly.
"""

from __future__ import annotations

from datetime import UTC, datetime

import psycopg
import pytest
from psycopg.rows import dict_row

from mip_contracts.domain import Person
from mip_contracts.enums import IdentitySourceKind, PersonKind
from mip_contracts.identity import SourceRecordRef
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis
from mip_orchestrator.identity_dry_run import ReadOnlyRepairView, preview_merge, preview_split
from mip_store import PostgresStore

NOW = datetime(2026, 8, 15, 12, tzinfo=UTC)
DISPOSITION = "patron_crm:disposition-295-slice6"
# The fixture cohort binds five households, and ``HumanAcceptancePacket`` requires the
# denominator to name each once, so the two repaired households are two of those five
# rather than names of their own. The other three exist and hold no profile, which is
# what keeps the declaration equal to the live profile set at the SQL boundary.
HOUSEHOLDS = [HouseholdId(f"household-{index}") for index in range(5)]
HH_A, HH_B = HOUSEHOLDS[0], HOUSEHOLDS[1]
PERSON_A, PERSON_B = PersonId("person-295-s6-a"), PersonId("person-295-s6-b")

#: Every table a profile-aware repair writes to, plus the acceptance surfaces the preview
#: reads.  Counted rather than inspected: the claim is that *nothing anywhere* moved.
_WATCHED = (
    "person",
    "person_profile",
    "person_profile_supersession",
    "household",
    "household_projection_receipt",
    "household_projection_slot",
    "slot",
    "identity_slot_assignment",
    "identity_fact_assignment",
    "source_record",
    "source_record_assignment",
    "merge_decision",
    "identity_hold",
    "research_run",
)


def _role_store(dsn: str, role: str) -> PostgresStore:
    connection = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    connection.execute(f"SET SESSION AUTHORIZATION {role}")
    return PostgresStore(connection)


def _read_only_store(dsn: str) -> PostgresStore:
    """The same login, on a session that cannot write anything at all.

    ``default_transaction_read_only`` is the strongest available statement here short of a
    separate grant-less role, and it is stronger in the way that matters: the role keeps
    every privilege it had, so a preview that *tried* to write would be refused by the
    transaction rather than by a missing GRANT it might have been given by accident.
    """

    connection = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    connection.execute("SET TIME ZONE 'UTC'")
    connection.execute("SET default_transaction_read_only = on")
    return PostgresStore(connection)


def _counts(store: PostgresStore) -> dict[str, int]:
    return {
        table: store._fetchone(f"SELECT count(*) AS n FROM {table}")["n"]  # noqa: S608
        for table in _WATCHED
    }


def _seed(pg_store: PostgresStore) -> None:
    for household, person, label in ((HH_A, PERSON_A, "Adult A"), (HH_B, PERSON_B, "Adult B")):
        pg_store.create_household(
            household,
            label,
            people=[
                Person(
                    person_id=person,
                    household_id=household,
                    full_name=label,
                    kind=PersonKind.candidate,
                )
            ],
            municipality="Alderbrook, NY",
        )
        pg_store.instantiate_profile(
            PersonProfile(
                profile_id=ProfileId(f"profile-{person}"),
                household_id=household,
                person_id=person,
                display_name=label,
                instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
                instantiation_source_ref=f"patron_crm:{person}",
                instantiated_at=NOW,
            )
        )
    for index in range(2, 5):
        pg_store.create_household(
            HOUSEHOLDS[index], f"Cohort {index}", municipality="Alderbrook, NY"
        )
    for person, upstream in ((PERSON_A, "source-295-s6-a"), (PERSON_B, "source-295-s6-b")):
        pg_store.record_source_ref(
            person,
            SourceRecordRef(
                source_kind=IdentitySourceKind.manual_seed,
                upstream_id=upstream,
                observed_at=NOW,
                payload_fingerprint=(upstream.encode().hex() * 64)[:64],
            ),
        )


def test_the_read_only_session_really_would_refuse_the_writes_a_repair_makes(
    pg_store: PostgresStore, dsn: str
) -> None:
    """The control.  Without it every other assertion in this file could be vacuous."""

    _seed(pg_store)
    readonly = _read_only_store(dsn)
    try:
        # It can read what the preview reads.
        assert readonly.profiles_for_household(HH_A)
        assert readonly.person_by_id(PERSON_A) is not None

        # A write the repair itself makes, refused through the ordinary store API.
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            readonly.record_source_ref(
                PERSON_A,
                SourceRecordRef(
                    source_kind=IdentitySourceKind.manual_seed,
                    upstream_id="source-295-s6-forbidden",
                    observed_at=NOW,
                    payload_fingerprint="f" * 64,
                ),
            )
        # And the three raw shapes, so this is a property of the session rather than of one
        # code path: no UPDATE, no DELETE, no INSERT, on the tables a repair touches.
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            readonly._conn.execute("UPDATE household SET label = 'rewritten'")
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            readonly._conn.execute("DELETE FROM person_profile WHERE false")
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            readonly._conn.execute(
                "INSERT INTO person_profile_supersession (superseded_profile_id, "
                "successor_profile_id, repair_kind, operator, reason, disposition_ref) "
                "VALUES ('a', 'b', 'merge', 'c', 'd', 'e')"
            )
    finally:
        readonly.close()


def test_the_merge_preview_is_read_only_and_names_the_ids_the_apply_creates(
    pg_store: PostgresStore, dsn: str
) -> None:
    _seed(pg_store)
    before = _counts(pg_store)

    readonly = _read_only_store(dsn)
    try:
        view = ReadOnlyRepairView.of(readonly)
        assert view is not None
        preview = preview_merge(
            view,
            PERSON_A,
            PERSON_B,
            reason="filed as two members, is one",
            operator="Test Operator",
            disposition_ref=DISPOSITION,
        )
    finally:
        readonly.close()

    assert _counts(pg_store) == before

    assert preview.profile_move_planned
    assert preview.supersession_rows == 1
    assert preview.successor_already_exists

    applied = pg_store.repair_merge(
        PERSON_A,
        PERSON_B,
        reason="filed as two members, is one",
        operator="Test Operator",
        apply=True,
        disposition_ref=DISPOSITION,
    )

    assert applied.applied
    assert preview.successor_profile_id == applied.successor_profile_id
    assert preview.superseded_profile_id == applied.superseded_profile_id
    assert preview.reprojected_household_ids == applied.reprojected_household_ids


def test_the_split_preview_is_read_only_and_promises_no_lineage_row(
    pg_store: PostgresStore, dsn: str
) -> None:
    """The dated ADR-0024 §1 correction, asserted against the schema rather than the plan.

    ``repair_kind='split'`` has no producer, so the preview must promise no lineage row —
    and after a real applied split the source profile still carries none.
    """

    _seed(pg_store)
    before = _counts(pg_store)
    new_person = PersonId("person-295-s6-extracted")
    new_household = HouseholdId("hh-295-s6-extracted")

    readonly = _read_only_store(dsn)
    try:
        view = ReadOnlyRepairView.of(readonly)
        assert view is not None
        preview = preview_split(
            view,
            PERSON_A,
            new_person_id=new_person,
            new_household_id=new_household,
            selected_source_refs=("manual_seed:source-295-s6-a",),
            reason="two people in one source record",
            operator="Test Operator",
            disposition_ref=DISPOSITION,
        )
    finally:
        readonly.close()

    assert _counts(pg_store) == before
    assert preview.superseded_profile_id is None
    assert preview.supersession_rows == 0
    assert not preview.successor_already_exists

    applied = pg_store.repair_split(
        PERSON_A,
        [
            SourceRecordRef(
                source_kind=IdentitySourceKind.manual_seed,
                upstream_id="source-295-s6-a",
                observed_at=NOW,
                payload_fingerprint=("source-295-s6-a".encode().hex() * 64)[:64],
            )
        ],
        reason="two people in one source record",
        operator="Test Operator",
        new_person_id=new_person,
        new_household_id=new_household,
        apply=True,
        disposition_ref=DISPOSITION,
    )

    assert applied.applied
    assert applied.superseded_profile_id is None
    assert preview.successor_profile_id == applied.successor_profile_id
    assert preview.reprojected_household_ids == applied.reprojected_household_ids
    assert pg_store.supersession_for(ProfileId(f"profile-{PERSON_A}")) is None
    assert pg_store._fetchone("SELECT count(*) AS n FROM person_profile_supersession")["n"] == 0
