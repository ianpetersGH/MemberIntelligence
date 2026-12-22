# ruff: noqa: F401, F403, F405, F811
"""Identity repository."""

from __future__ import annotations

from typing import TYPE_CHECKING

from mip_contracts.enums import PersonKind
from mip_contracts.ids import PersonId

from ._base import *  # noqa: F401,F403

if TYPE_CHECKING:
    from ._base import (
        _identity_hold_from_row,
        _merge_decision_from_row,
        _person_from_row,
        _PostgresBase,
        _source_ref_from_row,
    )
else:
    _PostgresBase = object


class IdentityRepo(_PostgresBase):
    """Mechanical IdentityRepo mixin; state and transaction ownership remain on the facade."""

    def create_household(
        self,
        household: HouseholdId,
        label: str,
        *,
        people: list[Person] | None = None,
        applicable: set[str] | None = None,
        municipality: str | None = None,
        geo_anchors: dict[str, Any] | None = None,
    ) -> HouseholdId:
        """Create a household, its people, and its slots.

        Every applicable slot is written UNKNOWN at creation. UNKNOWN rows exist from
        record creation; a slot is never implicitly empty and never implicitly zero (F2.6)
        — the rule whose lapse the spec calls "the most likely bug in the whole system".
        """
        with self._write("ingest"):
            self._conn.execute(
                """
                INSERT INTO household (household_id, label, municipality, geo_anchors)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (household_id) DO UPDATE
                    SET label = EXCLUDED.label,
                        municipality = COALESCE(EXCLUDED.municipality, household.municipality),
                        geo_anchors = CASE
                            WHEN EXCLUDED.geo_anchors = '{}'::jsonb THEN household.geo_anchors
                            ELSE EXCLUDED.geo_anchors
                        END,
                        updated_at = now()
                """,
                (household, label, municipality, Jsonb(geo_anchors or {})),
            )
            persisted_people = list(people or [])
            if not persisted_people:
                # The pre-profile identity API has always materialised UNKNOWN slots at
                # household creation.  Keep that compatibility surface person-owned using
                # an explicitly *unprofiled* placeholder; it is not an operator act and
                # cannot be researched until the #283 gate instantiates a real profile.
                persisted_people.append(
                    Person(
                        person_id=PersonId(f"unprofiled-origin-{household}"),
                        household_id=household,
                        full_name=label,
                        kind=PersonKind.candidate,
                    )
                )
            for person in persisted_people:
                self._insert_person(person)
            slot_owner = persisted_people[0].person_id
            self._initialize(
                household,
                [
                    Slot(
                        household_id=household,
                        person_id=slot_owner,
                        slot_name=spec.slot_name,
                        family=spec.family,
                        value_weight=spec.value_weight,
                        applicable=applicable is None or spec.slot_name in applicable,
                    )
                    for spec in self.inventory
                ],
            )
        return household

    def add_person(self, person: Person) -> PersonId:
        with self._write("ingest"):
            self._insert_person(person)
            self._adopt_unprofiled_origin_slots(person.household_id, person.person_id)
        return person.person_id

    @staticmethod
    def _unprofiled_origin_person_id(household: HouseholdId) -> PersonId:
        """Return the temporary owner used only by the legacy empty-household API.

        A pre-profile ``create_household(..., people=None)`` still has to expose the
        historic UNKNOWN slot inventory, while 0062 makes every durable slot
        person-addressed.  The placeholder is therefore an implementation bridge, not a
        member of the household: the first real person atomically adopts its rows and the
        bridge disappears before callers can observe a second adult.
        """

        return PersonId(f"unprofiled-origin-{household}")

    def _adopt_unprofiled_origin_slots(self, household: HouseholdId, person_id: PersonId) -> None:
        """Replace an empty-household compatibility owner with its first real person.

        This is deliberately narrower than identity repair: it moves only the initial
        all-UNKNOWN inventory, refuses to rewrite append-only repair overlays, and never
        crosses a profile boundary.  It keeps old ``create_household(); add_person()``
        callers and territorial ingest at one visible person without inventing profile
        transfer semantics.
        """

        placeholder = self._unprofiled_origin_person_id(household)
        if person_id == placeholder:
            return
        row = self._fetchone(
            "SELECT person_id FROM person WHERE person_id=%s AND household_id=%s FOR UPDATE",
            (placeholder, household),
        )
        if row is None:
            return
        real_people = self._fetchone(
            "SELECT count(*) AS n FROM person WHERE household_id=%s AND person_id<>%s",
            (household, placeholder),
        )
        if real_people is None or int(real_people["n"]) != 1:
            return
        if (
            self._fetchone(
                "SELECT 1 AS hit FROM person_profile WHERE household_id=%s LIMIT 1", (household,)
            )
            is not None
        ):
            return
        if (
            self._fetchone(
                """SELECT 1 AS hit FROM identity_slot_assignment
                 WHERE household_id=%s AND person_id=%s LIMIT 1""",
                (household, placeholder),
            )
            is not None
        ):
            # Assignment history is append-only; it cannot be silently rebased onto a
            # newly added person.  This state is not produced by the normal empty-household
            # compatibility path, so retain the bridge rather than laundering provenance.
            return
        self._conn.execute(
            "UPDATE slot SET person_id=%s WHERE household_id=%s AND person_id=%s",
            (person_id, household, placeholder),
        )
        self._conn.execute("DELETE FROM person WHERE person_id=%s", (placeholder,))

    def person_by_id(self, person_id: PersonId) -> Person | None:
        row = self._fetchone("SELECT * FROM person WHERE person_id = %s", (person_id,))
        return None if row is None else _person_from_row(row)

    def people_for_name_municipality(self, name: str, municipality: str) -> list[Person]:
        """Municipality-scoped proposals; ingest performs the explicit name comparison."""
        del name
        rows = self._fetchall(
            """
            SELECT person.*
             FROM person JOIN household USING (household_id)
             WHERE lower(btrim(regexp_replace(household.municipality, '[^[:alnum:]_]+', ' ', 'g')))
                   = lower(btrim(regexp_replace(%s, '[^[:alnum:]_]+', ' ', 'g')))
               AND person.identity_tombstone_for IS NULL
             ORDER BY person.person_id
            """,
            (municipality,),
        )
        return [_person_from_row(row) for row in rows]

    def update_person_from_source(self, person: Person) -> None:
        """A changed payload from the exact same upstream record is authoritative."""
        with self._write("ingest"):
            result = self._conn.execute(
                """
                UPDATE person
                   SET full_name = %s, name_variants = %s, kind = %s::person_kind,
                       tier = %s, join_date = %s, cohort = %s, crm_ref = %s,
                       status = %s::person_status, age_band = %s, spouse_name = %s,
                       updated_at = now()
                 WHERE person_id = %s
                """,
                (
                    person.full_name,
                    Jsonb(person.name_variants),
                    person.kind.value,
                    person.tier,
                    person.join_date,
                    person.cohort,
                    person.crm_ref,
                    person.status.value,
                    person.age_band,
                    person.spouse_name,
                    person.person_id,
                ),
            )
            if result.rowcount != 1:
                raise ValueError(f"unknown person for source update: {person.person_id}")

    def fill_person_identity_blanks(self, person: Person) -> None:
        """Name/municipality attachment may enrich blanks but can never overwrite identity."""
        with self._write("ingest"):
            result = self._conn.execute(
                """
                UPDATE person
                   SET age_band = CASE
                           WHEN (age_band IS NULL OR age_band = 'unknown')
                                AND %s::text IS NOT NULL AND %s::text <> 'unknown'
                           THEN %s::text
                           ELSE age_band END,
                       spouse_name = COALESCE(spouse_name, %s::text),
                       updated_at = CASE
                           WHEN (age_band IS NULL OR age_band = 'unknown')
                                AND %s::text IS NOT NULL AND %s::text <> 'unknown'
                             OR spouse_name IS NULL AND %s::text IS NOT NULL
                           THEN now() ELSE updated_at END
                 WHERE person_id = %s
                """,
                (
                    person.age_band,
                    person.age_band,
                    person.age_band,
                    person.spouse_name,
                    person.age_band,
                    person.age_band,
                    person.spouse_name,
                    person.person_id,
                ),
            )
            if result.rowcount != 1:
                raise ValueError(f"unknown person for blank-fill: {person.person_id}")

    def record_source_ref(self, person_id: PersonId, ref: SourceRecordRef) -> None:
        """Append an immutable source linkage; changed payloads must use resolver evidence."""
        with self._write("ingest"):
            inserted = self._conn.execute(
                """
                INSERT INTO source_record
                    (source_kind, upstream_id, person_id, observed_at, payload_fingerprint)
                VALUES (%s::identity_source_kind, %s, %s, %s, %s)
                ON CONFLICT (source_kind, upstream_id) DO NOTHING
                RETURNING person_id, payload_fingerprint
                """,
                (
                    ref.source_kind.value,
                    ref.upstream_id,
                    person_id,
                    ref.observed_at,
                    ref.payload_fingerprint,
                ),
            ).fetchone()
            if inserted is not None:
                return
            # A concurrent insert may have won after this transaction began.  Re-read the
            # immutable winner: identical linkage is idempotent; any other winner remains
            # a loud identity conflict rather than a raw unique-constraint leak.
            existing = self._fetchone(
                """SELECT COALESCE(assignment.person_id, source_record.person_id) AS person_id,
                          source_record.payload_fingerprint
                     FROM source_record
                LEFT JOIN LATERAL (
                    SELECT person_id FROM source_record_assignment
                     WHERE source_kind = source_record.source_kind
                       AND upstream_id = source_record.upstream_id
                     ORDER BY assignment_seq DESC LIMIT 1
                ) AS assignment ON TRUE
                    WHERE source_kind = %s::identity_source_kind AND upstream_id = %s""",
                (ref.source_kind.value, ref.upstream_id),
            )
            if (
                existing is not None
                and existing["person_id"] == person_id
                and existing["payload_fingerprint"] == ref.payload_fingerprint
            ):
                return
            raise SourceRecordImmutable(
                "source record already has immutable linkage or fingerprint; "
                "the resolver must record a changed-payload decision"
            )

    def source_refs_for(self, person_id: PersonId) -> list[SourceRecordRef]:
        return [
            _source_ref_from_row(row)
            for row in self._fetchall(
                """SELECT source_record.source_kind, source_record.upstream_id,
                          source_record.observed_at, source_record.payload_fingerprint
                     FROM source_record
                LEFT JOIN LATERAL (
                    SELECT person_id FROM source_record_assignment
                     WHERE source_kind = source_record.source_kind
                       AND upstream_id = source_record.upstream_id
                     ORDER BY assignment_seq DESC LIMIT 1
                ) AS assignment ON TRUE
                    WHERE COALESCE(assignment.person_id, source_record.person_id) = %s
                     ORDER BY source_kind, upstream_id""",
                (person_id,),
            )
        ]

    def person_for_source(
        self, source_kind: IdentitySourceKind, upstream_id: str
    ) -> PersonId | None:
        row = self._fetchone(
            """SELECT COALESCE(assignment.person_id, source_record.person_id) AS person_id
                 FROM source_record
            LEFT JOIN LATERAL (
                SELECT person_id FROM source_record_assignment
                 WHERE source_kind = source_record.source_kind AND upstream_id = source_record.upstream_id
                 ORDER BY assignment_seq DESC LIMIT 1
            ) AS assignment ON TRUE
                WHERE source_kind = %s::identity_source_kind AND upstream_id = %s""",
            (source_kind.value, upstream_id),
        )
        return None if row is None else PersonId(row["person_id"])

    def record_identity_hold(self, hold: IdentityHold) -> None:
        with self._write("ingest"):
            self._conn.execute(
                """
                INSERT INTO identity_hold
                    (hold_id, existing_person_id, incoming_person_id, conflicting_fields, created_at)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (hold_id) DO NOTHING
                """,
                (
                    hold.hold_id,
                    hold.existing_person_id,
                    hold.incoming_person_id,
                    Jsonb(hold.conflicting_fields),
                    hold.created_at,
                ),
            )

    def open_identity_holds(self) -> list[IdentityHold]:
        return [
            _identity_hold_from_row(row)
            for row in self._fetchall(
                """SELECT * FROM identity_hold WHERE status = 'open'
                     ORDER BY created_at, hold_id"""
            )
        ]

    def record_merge_decision(self, decision: MergeDecision) -> None:
        with self._write(decision.decided_by):
            self._conn.execute(
                """
                INSERT INTO merge_decision
                    (merge_decision_id, person_id, attached_source_kind, attached_upstream_id,
                     attached_observed_at, attached_payload_fingerprint, method,
                     compared_fields, decided_at, decided_by, reason)
                VALUES (%s, %s, %s::identity_source_kind, %s, %s, %s,
                        %s::merge_decision_method, %s, %s, %s, %s)
                """,
                (
                    str(uuid4()),
                    decision.person_id,
                    decision.attached_source.source_kind.value,
                    decision.attached_source.upstream_id,
                    decision.attached_source.observed_at,
                    decision.attached_source.payload_fingerprint,
                    decision.method.value,
                    Jsonb(decision.compared_fields),
                    decision.decided_at,
                    decision.decided_by,
                    decision.reason,
                ),
            )

    def merge_decisions_for(self, person_id: PersonId) -> list[MergeDecision]:
        return [
            _merge_decision_from_row(row)
            for row in self._fetchall(
                "SELECT * FROM merge_decision WHERE person_id = %s ORDER BY decision_seq",
                (person_id,),
            )
        ]

    def research_flags(self, household: HouseholdId) -> ResearchFlags:
        row = self._fetchone(
            "SELECT research_blocked_ambiguous, research_exhausted, last_research_run_id "
            "FROM household WHERE household_id = %s",
            (household,),
        )
        if row is None:
            return ResearchFlags()
        return ResearchFlags(
            research_blocked_ambiguous=row["research_blocked_ambiguous"],
            research_exhausted=row["research_exhausted"],
            last_run_id=RunId(row["last_research_run_id"]) if row["last_research_run_id"] else None,
        )

    def household(self, household: HouseholdId) -> Household | None:
        row = self._fetchone("SELECT * FROM household WHERE household_id = %s", (household,))
        if row is None:
            return None
        return Household(
            household_id=HouseholdId(row["household_id"]),
            label=row["label"],
            primary_residence_parcel=row["primary_residence_parcel"],
            geo_anchors=row["geo_anchors"],
            municipality=row["municipality"],
        )

    def list_households(self) -> list[HouseholdId]:
        rows = self._fetchall("SELECT household_id FROM household ORDER BY household_id")
        return [HouseholdId(row["household_id"]) for row in rows]

    def person_label(self, person_id: PersonId) -> str:
        row = self._fetchone("SELECT full_name FROM person WHERE person_id = %s", (person_id,))
        return str(person_id) if row is None else row["full_name"]
