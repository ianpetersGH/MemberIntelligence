"""ADR-0024 slice 2's lineage surface, asserted past the API rather than at it.

The conformance suite in ``mip_contracts.testing.conformance.profiles`` proves that the
in-memory store and Postgres answer the same way through the public API.  What it cannot
prove is the thing the slice actually claims: that the surface is append-only *in the
database*, so a write that never went through the store is refused too.  That is the same
standard #252/#253/#254 set for their rails and #297 set for the overlay guard.

Nothing here performs a repair.  Identity repair remains fail-closed for profiled
households until slice 3; these tests build lineage rows directly, which is exactly what
slice 3's guarded move will do from inside the serializable repair transaction.
"""

from __future__ import annotations

from datetime import UTC, datetime

import psycopg
import pytest

from mip_contracts.domain import Person
from mip_contracts.enums import PersonKind
from mip_contracts.errors import ProfileImmutable
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileRepairKind,
    ProfileSupersession,
)

NOW = datetime(2026, 8, 15, 12, tzinfo=UTC)
HH = HouseholdId("hh-295-lineage-raw")
HH_OTHER = HouseholdId("hh-295-lineage-raw-other")


def _profile(household: HouseholdId, person: str) -> PersonProfile:
    return PersonProfile(
        profile_id=ProfileId(f"profile-295-raw-{person}"),
        household_id=household,
        person_id=PersonId(f"person-295-raw-{person}"),
        display_name=person.title(),
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref=f"patron_crm:{person}",
        instantiated_at=NOW,
    )


def _link(
    superseded: PersonProfile,
    successor: PersonProfile,
    *,
    kind: ProfileRepairKind = ProfileRepairKind.MERGE,
) -> ProfileSupersession:
    return ProfileSupersession(
        superseded_profile_id=superseded.profile_id,
        successor_profile_id=successor.profile_id,
        repair_kind=kind,
        operator="reviewer",
        reason="filed as two people, is one",
        disposition_ref="operator-disposition:295",
        repaired_at=NOW,
    )


def _seed(pg_store) -> tuple[PersonProfile, PersonProfile, PersonProfile]:
    pg_store.create_household(
        HH,
        "Raw lineage boundary",
        people=[
            Person(
                person_id=PersonId("person-295-raw-anne"),
                household_id=HH,
                full_name="Anne",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=PersonId("person-295-raw-brett"),
                household_id=HH,
                full_name="Brett",
                kind=PersonKind.household_member,
            ),
        ],
    )
    pg_store.create_household(
        HH_OTHER,
        "Raw lineage destination",
        people=[
            Person(
                person_id=PersonId("person-295-raw-carol"),
                household_id=HH_OTHER,
                full_name="Carol",
                kind=PersonKind.candidate,
            )
        ],
    )
    return (
        pg_store.instantiate_profile(_profile(HH, "anne")),
        pg_store.instantiate_profile(_profile(HH, "brett")),
        pg_store.instantiate_profile(_profile(HH_OTHER, "carol")),
    )


def test_a_lineage_row_cannot_be_updated_or_deleted_by_raw_sql(pg_store, raw_conn) -> None:
    """The append-only claim, driven past the API in both verdict directions.

    ``raw_conn`` is the migration owner — the strongest principal the schema has short of
    superuser, and the one the guarded function itself runs as.  If the trigger held only
    for the runtime role it would not be an append-only surface; it would be a grant.
    """

    anne, brett, _carol = _seed(pg_store)
    stored = pg_store.supersede_profile(_link(anne, brett))

    with pytest.raises(psycopg.Error), raw_conn.transaction():
        raw_conn.execute(
            "UPDATE person_profile_supersession SET reason='forged' WHERE superseded_profile_id=%s",
            (anne.profile_id,),
        )
    with pytest.raises(psycopg.Error), raw_conn.transaction():
        raw_conn.execute(
            "UPDATE person_profile_supersession SET successor_profile_id=%s "
            "WHERE superseded_profile_id=%s",
            (str(anne.profile_id), str(anne.profile_id)),
        )
    with pytest.raises(psycopg.Error), raw_conn.transaction():
        raw_conn.execute(
            "DELETE FROM person_profile_supersession WHERE superseded_profile_id=%s",
            (anne.profile_id,),
        )
    # The verdict in the other direction: the row is still exactly what was appended.
    assert pg_store.supersession_for(anne.profile_id) == stored
    assert pg_store.profile_lineage(anne.profile_id) == (anne.profile_id, brett.profile_id)


def test_the_runtime_role_still_has_no_lineage_write_authority(dsn: str, pg_store) -> None:
    """The baseline withholds this — a question reviewed twice and kept withheld.

    Both halves are deliberate. The table is SELECT-only, so a direct INSERT would be a
    lineage that lies rather than one that is wrong. And the runtime has **no** EXECUTE on
    `person_profile_supersede` either — slice 3 supplies a caller for
    `identity_repair_profile_move()`, which reaches this function from inside itself as the
    definer, so no runtime grant is involved. Granting it would open a door around a rail
    the baseline installs: it refuses a disposition reference naming only web research,
    and this function, written before that rail existed, does not. The row is irreversible
    *and* at-most-once, so one bogus lineage row permanently blocks the real repair of that
    profile with no remedy short of deleting a household.

    The second assertion is the Phase 8.10 closed list, whose one repair-path admission is
    `identity_repair_profile_move`; if a later slice grants this function it has to
    change this test, which is the point of writing it down.
    """

    from psycopg.rows import dict_row

    anne, brett, _carol = _seed(pg_store)
    runtime = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    try:
        runtime.execute("SET SESSION AUTHORIZATION operator")
        with pytest.raises(psycopg.errors.InsufficientPrivilege), runtime.transaction():
            runtime.execute(
                """INSERT INTO person_profile_supersession(
                       superseded_profile_id, successor_profile_id, repair_kind, operator,
                       reason, disposition_ref, repaired_at)
                   VALUES (%s,%s,'merge','forger','no repair happened','x',now())""",
                (str(anne.profile_id), str(brett.profile_id)),
            )
        with pytest.raises(psycopg.errors.InsufficientPrivilege), runtime.transaction():
            runtime.execute(
                "SELECT person_profile_supersede(%s,%s,'merge','forger','r','d',now())",
                (str(anne.profile_id), str(brett.profile_id)),
            )
        # SELECT is granted: the runtime reads lineage today and writes none of it.
        rows = runtime.execute(
            "SELECT count(*) AS rows FROM person_profile_supersession"
        ).fetchone()
        assert rows is not None and rows["rows"] == 0
    finally:
        runtime.close()

    retired = pg_store._conn.execute(
        "SELECT to_regprocedure("
        "'public.human_acceptance_append_verification(text,text,text,name)') AS function"
    ).fetchone()
    assert retired == {"function": None}


def test_the_guarded_function_refuses_what_the_store_refuses(pg_store, raw_conn) -> None:
    """Every refusal the Python pre-check makes, made again by SQL that skipped it."""

    anne, brett, carol = _seed(pg_store)
    pg_store.supersede_profile(_link(anne, brett))

    def refuse(*args: object) -> None:
        with pytest.raises(psycopg.Error), raw_conn.transaction():
            raw_conn.execute(
                "SELECT person_profile_supersede(%s,%s,%s,%s,%s,%s,%s)",
                args,
            )

    # A second, differing claim about an already-superseded profile.
    refuse(str(anne.profile_id), str(carol.profile_id), "merge", "reviewer", "other", "d", NOW)
    # A profile cannot supersede itself.
    refuse(str(carol.profile_id), str(carol.profile_id), "merge", "reviewer", "r", "d", NOW)
    # Neither end may name a profile nobody instantiated.
    refuse(str(anne.profile_id), "profile-295-raw-ghost", "merge", "reviewer", "r", "d", NOW)
    refuse("profile-295-raw-ghost", str(carol.profile_id), "merge", "reviewer", "r", "d", NOW)
    # A repair kind outside the vocabulary, and a blank authority.
    refuse(str(carol.profile_id), str(anne.profile_id), "move", "reviewer", "r", "d", NOW)
    refuse(str(carol.profile_id), str(anne.profile_id), "merge", "   ", "r", "d", NOW)
    refuse(str(carol.profile_id), str(anne.profile_id), "merge", "reviewer", "  ", "d", NOW)
    refuse(str(carol.profile_id), str(anne.profile_id), "merge", "reviewer", "r", " ", NOW)

    assert pg_store.profile_lineage(anne.profile_id) == (anne.profile_id, brett.profile_id)


def test_the_guarded_function_refuses_a_cycle_the_primary_key_admits(pg_store, raw_conn) -> None:
    """A->B, B->C, C->A satisfies the primary key and is permanent once written.

    The append-only trigger refuses DELETE even to the migration owner and `operator` has no
    DELETE grant, so a stored cycle can only be escaped by deleting a household — while
    `supersession_for` keeps returning rows and `profile_lineage` reports a truncated walk.
    Two reads of one surface disagreeing, discovered late, is the failure shape #297's
    overlay hole had.
    """

    anne, brett, carol = _seed(pg_store)
    pg_store.supersede_profile(_link(anne, brett))
    pg_store.supersede_profile(_link(brett, carol))
    with pytest.raises(psycopg.Error), raw_conn.transaction():
        raw_conn.execute(
            "SELECT person_profile_supersede(%s,%s,'merge','reviewer','r','d',%s)",
            (str(carol.profile_id), str(anne.profile_id), NOW),
        )
    assert pg_store.profile_lineage(carol.profile_id) == (
        anne.profile_id,
        brett.profile_id,
        carol.profile_id,
    )


def test_an_identical_replay_appends_no_second_row(pg_store, raw_conn) -> None:
    """ADR-0024 §4's replay property, at the SQL boundary rather than the Python one."""

    anne, brett, _carol = _seed(pg_store)
    link = _link(anne, brett)
    assert pg_store.supersede_profile(link) == link
    raw_conn.execute(
        "SELECT person_profile_supersede(%s,%s,'merge','reviewer',%s,%s,%s)",
        (
            str(anne.profile_id),
            str(brett.profile_id),
            link.reason,
            link.disposition_ref,
            NOW,
        ),
    )
    rows = raw_conn.execute("SELECT count(*) AS rows FROM person_profile_supersession").fetchone()
    assert rows is not None and rows["rows"] == 1
    with pytest.raises(ProfileImmutable):
        pg_store.supersede_profile(
            _link(anne, brett, kind=ProfileRepairKind.SPLIT),
        )


def test_lineage_never_edits_a_profile_row(pg_store, raw_conn) -> None:
    """ADR-0024 §1's whole point: supersession, not transfer.

    ``person_profile_immutable()`` protects the provenance row including ``household_id``
    and ``person_id``.  Slice 2 must leave every one of those rows byte-identical, and the
    trigger that says so must still be the only thing standing there.
    """

    anne, brett, _carol = _seed(pg_store)
    before = raw_conn.execute("SELECT * FROM person_profile ORDER BY profile_id").fetchall()
    pg_store.supersede_profile(_link(anne, brett))
    assert raw_conn.execute("SELECT * FROM person_profile ORDER BY profile_id").fetchall() == before
    with pytest.raises(psycopg.Error), raw_conn.transaction():
        raw_conn.execute(
            "UPDATE person_profile SET household_id=%s WHERE profile_id=%s",
            (str(HH_OTHER), str(anne.profile_id)),
        )


def test_a_household_deletion_still_cascades_through_the_lineage_row(pg_store, raw_conn) -> None:
    """An append-only row must not defeat a household deletion the schema declares.

    The baseline makes the same concession elsewhere for the same reason, and always
    narrowly: a cascade runs after its parent is gone, which a direct DELETE cannot
    emulate without deleting that parent — as
    ``test_a_lineage_row_cannot_be_updated_or_deleted_by_raw_sql`` proves.
    """

    anne, brett, _carol = _seed(pg_store)
    pg_store.supersede_profile(_link(anne, brett))
    raw_conn.execute("DELETE FROM household WHERE household_id=%s", (str(HH),))
    remaining = raw_conn.execute(
        "SELECT count(*) AS rows FROM person_profile_supersession"
    ).fetchone()
    assert remaining is not None and remaining["rows"] == 0


def test_two_concurrent_writers_cannot_close_a_cycle_between_them(dsn: str, pg_store) -> None:
    """The cycle guard reads rows it did not write, so it needs a lock every writer shares.

    With ``A->B`` and ``C->D`` stored, one transaction writing ``B->C`` and another writing
    ``D->A`` touch four disjoint profiles.  Under per-pair advisory locks they share no key,
    neither recursive walk sees the other's uncommitted edge, and both commit into a cycle
    that can never be deleted.  The baseline therefore takes one table-scoped advisory lock
    before it reads anything.

    Proved in two steps rather than by racing: the second writer blocks (a ``lock_timeout``
    turns that into a deterministic error instead of a hang), and once the first commits the
    second sees the edge and refuses.  Without the shared lock the first step does not block
    and the second step commits the cycle.
    """

    from psycopg.rows import dict_row

    names = ("anne", "brett", "carol", "dana")
    pg_store.create_household(
        HH,
        "Concurrent lineage boundary",
        people=[
            Person(
                person_id=PersonId(f"person-295-raw-{name}"),
                household_id=HH,
                full_name=name.title(),
                kind=PersonKind.candidate if index == 0 else PersonKind.household_member,
            )
            for index, name in enumerate(names)
        ],
    )
    profiles = {name: pg_store.instantiate_profile(_profile(HH, name)) for name in names}
    pg_store.supersede_profile(_link(profiles["anne"], profiles["brett"]))
    pg_store.supersede_profile(_link(profiles["carol"], profiles["dana"]))

    first = psycopg.connect(dsn, row_factory=dict_row)
    second = psycopg.connect(dsn, row_factory=dict_row)
    try:
        first.execute(
            "SELECT person_profile_supersede(%s,%s,'merge','reviewer','join','d',%s)",
            (str(profiles["brett"].profile_id), str(profiles["carol"].profile_id), NOW),
        )
        second.execute("SET lock_timeout='2s'")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            second.execute(
                "SELECT person_profile_supersede(%s,%s,'merge','reviewer','close','d',%s)",
                (str(profiles["dana"].profile_id), str(profiles["anne"].profile_id), NOW),
            )
        second.rollback()
        first.commit()
        with pytest.raises(psycopg.Error):
            second.execute(
                "SELECT person_profile_supersede(%s,%s,'merge','reviewer','close','d',%s)",
                (str(profiles["dana"].profile_id), str(profiles["anne"].profile_id), NOW),
            )
        second.rollback()
    finally:
        first.close()
        second.close()

    assert pg_store.supersession_for(profiles["dana"].profile_id) is None
    assert pg_store.profile_lineage(profiles["anne"].profile_id) == (
        profiles["anne"].profile_id,
        profiles["brett"].profile_id,
        profiles["carol"].profile_id,
        profiles["dana"].profile_id,
    )
