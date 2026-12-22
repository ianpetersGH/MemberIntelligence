# ruff: noqa: F401, F403, F405, F811
"""Facts and slot repository."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from mip_contracts.confidence import undated_confidence_cap
from mip_contracts.enums import DateStatus, IdentityStatus, SlotState
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.person_profile import SlotRef
from mip_contracts.store import HouseholdFacts

from ._base import *  # noqa: F401,F403

if TYPE_CHECKING:
    from ..postgres import PostgresStore
    from ._base import _effective_fact_from_row, _fact_from_row, _PostgresBase, _slot_from_row
else:
    _PostgresBase = object


class FactsRepo(_PostgresBase):
    """Mechanical FactsRepo mixin; state and transaction ownership remain on the facade."""

    def append(self, fact: NewFact) -> FactId:
        """Facts accrete. A superseding write closes the prior row's ``valid_to``; nothing
        is ever overwritten (Tech §2).

        ``NewFact`` has already rejected bare ``llm_research`` provenance at construction;
        the CHECK constraint catches the same thing for anyone who writes SQL instead.
        """
        confidence = fact.confidence
        if fact.date_status is DateStatus.undated:
            confidence = min(confidence, undated_confidence_cap(fact.category))

        now = _now()
        # valid_from := source_date when present (F3.18); the source's date governs.
        valid_from = (
            datetime.combine(fact.source_date, datetime.min.time(), tzinfo=UTC)
            if fact.source_date
            else now
        )

        with self._write(fact.created_by):
            superseded = self._fetchall(
                """
                SELECT f.fact_id, f.valid_to FROM fact AS f
            LEFT JOIN LATERAL (
                    SELECT person_id, household_id
                      FROM identity_fact_assignment AS source_assignment
                     WHERE source_assignment.fact_id = f.fact_id
                     ORDER BY source_assignment.assignment_seq DESC LIMIT 1
                ) AS assignment ON TRUE
                 WHERE f.category = %s
                   AND COALESCE(assignment.household_id, f.household_id) IS NOT DISTINCT FROM %s
                   AND COALESCE(assignment.person_id, f.person_id) IS NOT DISTINCT FROM %s
                   AND f.valid_to IS NULL
                """,
                (fact.category, fact.household_id, fact.person_id),
            )
            for row in superseded:
                if row["valid_to"] is not None:  # pragma: no cover - belt and braces
                    raise SupersessionRequired(
                        "attempted to supersede an already-closed fact row; facts accrete"
                    )
                self._conn.execute(
                    "UPDATE fact SET valid_to = %s WHERE fact_id = %s", (now, row["fact_id"])
                )

            fact_id = FactId(self._next_id("fact_id_seq", "fact"))
            self._conn.execute(
                """
                INSERT INTO fact (fact_id, person_id, household_id, half, category,
                                  sensitivity, body, source_kind, source_url, source_ref,
                                  confidence, source_date, date_status, valid_from,
                                  research_run_id, retrieved_at, created_by)
                VALUES (%s,%s,%s,%s::fact_half,%s,%s::sensitivity,%s,%s::source_kind,%s,%s,
                        %s,%s,%s::date_status,%s,%s,%s,%s)
                """,
                (
                    fact_id,
                    fact.person_id,
                    fact.household_id,
                    fact.half.value,
                    fact.category,
                    fact.sensitivity.value,
                    Jsonb(fact.body),
                    fact.source_kind.value,
                    fact.source_url,
                    fact.source_ref,
                    Decimal(str(round(confidence, 2))),
                    fact.source_date,
                    fact.date_status.value,
                    valid_from,
                    fact.research_run_id,
                    now,
                    fact.created_by,
                ),
            )
        return fact_id

    def corroborate(self, fact_id: FactId, run_id: RunId) -> None:
        """A counter, not a new row. Corroboration is counted, not merged (Tech §2)."""
        with self._write(str(run_id)):
            self._conn.execute(
                "UPDATE fact SET corroborating_runs = corroborating_runs + 1 WHERE fact_id = %s",
                (fact_id,),
            )

    def facts_for(self, household: HouseholdId, as_of: datetime | None = None) -> list[Fact]:
        """Live facts, or the facts that were live ``as_of`` — point-in-time
        reconstruction is a query over supersession history (Tech §7)."""
        store = cast("PostgresStore", self)
        if as_of is None:
            rows = store._effective_fact_rows(
                "COALESCE(assignment.household_id, f.household_id) = %s AND f.valid_to IS NULL ORDER BY f.fact_id",
                (household,),
            )
        else:
            rows = store._effective_fact_rows(
                """COALESCE(assignment.household_id, f.household_id) = %s
                       AND f.valid_from <= %s AND (f.valid_to IS NULL OR f.valid_to > %s)
                     ORDER BY f.fact_id""",
                (household, as_of, as_of),
            )
        return [_effective_fact_from_row(row) for row in rows]

    def facts_for_person(self, person: PersonId) -> list[Fact]:
        store = cast("PostgresStore", self)
        return [
            _effective_fact_from_row(row)
            for row in store._effective_fact_rows(
                "COALESCE(assignment.person_id, f.person_id) = %s AND f.valid_to IS NULL ORDER BY f.fact_id",
                (person,),
            )
        ]

    def fact_history(self, household: HouseholdId) -> list[Fact]:
        """Every row ever written for the household, closed ones included."""
        store = cast("PostgresStore", self)
        return [
            _effective_fact_from_row(row)
            for row in store._effective_fact_rows(
                "COALESCE(assignment.household_id, f.household_id) = %s ORDER BY f.fact_id",
                (household,),
            )
        ]

    def initialize(self, household: HouseholdId, slots: list[Slot]) -> None:
        store = cast("PostgresStore", self)
        origin = store._origin_profile_for(household)
        owner = origin.person_id if origin is not None else None
        if owner is None:
            first_person = self._fetchone(
                "SELECT person_id FROM person WHERE household_id=%s ORDER BY created_at,person_id LIMIT 1",
                (household,),
            )
            owner = PersonId(first_person["person_id"]) if first_person is not None else None
        if owner is None:
            raise SlotNotApplicable("slots require a persisted person owner")
        with self._write("ingest"):
            self._initialize(
                household,
                [slot.model_copy(update={"person_id": slot.person_id or owner}) for slot in slots],
            )

    def resolve(
        self,
        household: HouseholdId,
        slot: str,
        state: SlotState,
        fact_ref: FactId | None,
        resolved_by: ResolvedBy,
    ) -> None:
        """Monotone per run; research can never write ABSENT; ``research_contributed`` is
        sticky-TRUE on any research touch, in any order (Tech §2)."""
        if resolved_by is ResolvedBy.research and state is SlotState.ABSENT:
            raise ResearchAbsentForbidden(
                "research can never establish absence (FR8 / Core rail 1). A pass that finds "
                "nothing lowers completeness; it does not write a negative."
            )
        store = cast("PostgresStore", self)
        origin = store._origin_profile_for(household)
        if origin is not None:
            store.resolve_profile_slot(
                SlotRef(
                    household_id=household,
                    person_id=origin.person_id,
                    slot_name=slot,
                ),
                state,
                fact_ref,
                resolved_by,
            )
            return
        # A household that has not passed the profile gate still owns exactly one legacy
        # slot surface.  After 0062 that row is nevertheless person-addressed, so retain
        # its concrete owner from the read through the write.  Omitting this predicate
        # let the SQL fact-owner trigger see a different slot row in an evaluation
        # fixture and turned an otherwise valid one-profile resolve into a failed worker.
        current = self._fetchone(
            "SELECT * FROM slot WHERE household_id = %s AND slot_name = %s", (household, slot)
        )
        if current is None:
            raise SlotNotApplicable(f"slot {slot!r} does not exist for household {household!r}")
        if not current["applicable"]:
            raise SlotNotApplicable(f"slot {slot!r} is not applicable to household {household!r}")
        existing_state = SlotState(current["state"])
        if existing_state is not SlotState.UNKNOWN and existing_state is not state:
            raise MonotonicSlotViolation(
                f"slot {slot!r} is already resolved {existing_state}; transitions are monotone "
                "(UNKNOWN -> resolved)"
            )
        #: True when this call is the one that takes the slot out of UNKNOWN.
        is_resolution = existing_state is SlotState.UNKNOWN
        with self._write(resolved_by.value):
            if is_resolution:
                self._conn.execute(
                    """
                    UPDATE slot
                       SET state = %s::slot_state,
                           fact_ref = %s,
                           resolved_by = %s::resolved_by,
                           research_contributed = research_contributed OR %s,
                           as_of = %s
                     WHERE household_id = %s AND person_id = %s AND slot_name = %s
                    """,
                    (
                        state.value,
                        fact_ref,
                        resolved_by.value,
                        resolved_by is ResolvedBy.research,
                        _now(),
                        household,
                        current["person_id"],
                        slot,
                    ),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE slot
                       SET research_contributed = research_contributed OR %s,
                           as_of = %s
                     WHERE household_id = %s AND person_id = %s AND slot_name = %s
                    """,
                    (
                        resolved_by is ResolvedBy.research,
                        _now(),
                        household,
                        current["person_id"],
                        slot,
                    ),
                )

    def correct(self, household: HouseholdId, slot: str, *, reason: str) -> None:
        """Supersede a bad resolution back to UNKNOWN, preserving F4.9 history."""
        store = cast("PostgresStore", self)
        origin = store._origin_profile_for(household)
        if origin is not None:
            store.correct_profile_slot(
                SlotRef(
                    household_id=household,
                    person_id=origin.person_id,
                    slot_name=slot,
                ),
                reason=reason,
            )
            return
        current = self._fetchone(
            "SELECT * FROM slot WHERE household_id = %s AND slot_name = %s", (household, slot)
        )
        if current is None:
            raise SlotNotApplicable(f"slot {slot!r} does not exist for household {household!r}")
        cleaned_reason = reason.strip()
        if not cleaned_reason:
            raise ValueError("slot correction requires a non-empty audit reason")

        now = _now()
        with self._write("store:correction"):
            if current["fact_ref"] is not None:
                self._conn.execute(
                    "UPDATE fact SET valid_to = %s WHERE fact_id = %s AND valid_to IS NULL",
                    (now, current["fact_ref"]),
                )
            # ASSUMPTION(Phase 4.0): the migration's transaction-local flag is the narrowest
            # way to distinguish the flagged correction API from an illegal raw overwrite.
            self._conn.execute("SELECT set_config('mip.allow_slot_correction', 'on', true)")
            self._conn.execute(
                """
                UPDATE slot
                   SET state = 'UNKNOWN', fact_ref = NULL, resolved_by = NULL, as_of = %s
                 WHERE household_id = %s AND person_id = %s AND slot_name = %s
                """,
                (now, household, current["person_id"], slot),
            )
            self._conn.execute(
                """
                INSERT INTO audit (actor, action, object_kind, object_id)
                VALUES ('store', %s, 'slot_correction', %s)
                """,
                # ASSUMPTION(Phase 4.0): audit has no detail column, so the required
                # correction reason travels in action rather than a schema-only sidecar.
                (f"correct:{cleaned_reason}", f"{household}:{slot}"),
            )

    def slots_for(self, household: HouseholdId) -> list[Slot]:
        return cast("PostgresStore", self)._effective_slots_for(household)

    def household_facts_for_release(
        self, household: HouseholdId | None = None
    ) -> list[HouseholdFacts]:
        """Read model of household facts for release cohort selection (#597 S2)."""
        store = cast("PostgresStore", self)
        if household is not None:
            found = self._fetchone(
                """
                SELECT 1 FROM (
                    SELECT household_id FROM household WHERE household_id = %s
                    UNION ALL
                    SELECT household_id FROM person_profile WHERE household_id = %s
                    UNION ALL
                    SELECT household_id FROM slot WHERE household_id = %s
                    UNION ALL
                    SELECT household_id FROM fact WHERE household_id = %s
                    UNION ALL
                    SELECT household_id FROM research_run WHERE household_id = %s
                    UNION ALL
                    SELECT household_id FROM research_evidence_record WHERE household_id = %s
                    UNION ALL
                    SELECT household_id FROM territorial_deed WHERE household_id = %s
                ) AS q LIMIT 1
                """,
                (household, household, household, household, household, household, household),
            )
            if not found:
                return []
            target_households = [household]
        else:
            rows = self._fetchall(
                """
                SELECT DISTINCT household_id FROM (
                    SELECT household_id FROM household
                    UNION ALL
                    SELECT household_id FROM person_profile WHERE household_id IS NOT NULL
                    UNION ALL
                    SELECT household_id FROM slot
                    UNION ALL
                    SELECT household_id FROM fact WHERE household_id IS NOT NULL
                    UNION ALL
                    SELECT household_id FROM research_run WHERE household_id IS NOT NULL
                    UNION ALL
                    SELECT household_id FROM research_evidence_record WHERE household_id IS NOT NULL
                    UNION ALL
                    SELECT household_id FROM territorial_deed WHERE household_id IS NOT NULL
                ) AS q ORDER BY household_id
                """
            )
            target_households = [HouseholdId(row["household_id"]) for row in rows]

        results: list[HouseholdFacts] = []
        for hh in target_households:
            # 1. Profiles
            profiles = (
                store.profiles_for_household(hh) if hasattr(store, "profiles_for_household") else ()
            )
            matching_person_ids = {p.person_id for p in profiles}
            profile_count = len(profiles)
            if profile_count == 0:
                people_rows = self._fetchall(
                    "SELECT person_id FROM person WHERE household_id = %s", (hh,)
                )
                if people_rows:
                    matching_person_ids.update(PersonId(r["person_id"]) for r in people_rows)
                    profile_count = len(people_rows)
                else:
                    hh_exists = self._fetchone(
                        "SELECT 1 FROM household WHERE household_id = %s", (hh,)
                    )
                    if hh_exists:
                        profile_count = 1

            # 2. Research runs and identity status
            runs = (
                store.research_runs_for_household(hh)
                if hasattr(store, "research_runs_for_household")
                else ()
            )
            runs_count = len(runs)
            identity_status: IdentityStatus | str | None = None
            if any(getattr(r, "identity_status", None) == IdentityStatus.AMBIGUOUS for r in runs):
                identity_status = IdentityStatus.AMBIGUOUS
            elif runs:
                identity_status = getattr(runs[-1], "identity_status", None)

            # 3. Evidence records & 4. Undated count
            evidence_records = (
                store.evidence_records_for(hh) if hasattr(store, "evidence_records_for") else ()
            )
            evidence_count = len(evidence_records)
            undated_evidence = sum(
                1
                for e in evidence_records
                if getattr(e, "date_status", None) is DateStatus.undated
                or getattr(e, "date_status", None) == "undated"
            )
            hh_facts = store.facts_for(hh)
            undated_facts = sum(
                1
                for f in hh_facts
                if getattr(f, "date_status", None) is DateStatus.undated
                or getattr(f, "date_status", None) == "undated"
            )
            undated_count = undated_evidence + undated_facts

            # 5. Property address presence
            deeds = (
                store.read_territorial_deeds() if hasattr(store, "read_territorial_deeds") else []
            )
            has_property_addr = any(
                d.household_id == hh and bool(d.property_address) for d in deeds
            )
            slots = store.slots_for(hh)
            if not has_property_addr:
                has_property_addr = any(
                    s.slot_name in ("regional_property_tie", "second_home_owner")
                    and s.state == SlotState.CONFIRMED
                    for s in slots
                )
            if not has_property_addr:
                has_property_addr = any(
                    getattr(f, "category", "") in ("regional", "regional_property_tie")
                    or bool(getattr(f, "body", {}).get("property_address"))
                    for f in hh_facts
                )

            # 6. Typed contact fields
            contacts = [
                getattr(e, "claim", "contact")
                for e in evidence_records
                if str(getattr(e, "category", "")).lower() == "contact"
            ]
            if hasattr(store, "research_anchors_for_profile"):
                for prof in profiles:
                    for anchor in store.research_anchors_for_profile(prof.profile_id):
                        cls = getattr(anchor, "anchor_class", getattr(anchor, "kind", ""))
                        val = getattr(anchor, "anchor_value", getattr(anchor, "value", ""))
                        if str(cls).lower() in (
                            "email",
                            "phone",
                            "anchorclass.email",
                            "anchorclass.phone",
                        ):
                            contacts.append(f"{cls}:{val}")

            # 7. Relationship and education records
            rel_records: Sequence[Any] = ()
            if hasattr(store, "research_relationships_for"):
                rel_records = store.research_relationships_for(hh)
            rel_count = len(rel_records)
            edu_count = sum(
                1
                for e in evidence_records
                if str(getattr(e, "category", "")).lower() == "education"
                or (getattr(e, "detail", None) and "study" in str(getattr(e.detail, "subtype", "")))
            )

            # 8. Conflict projection
            open_holds = []
            if hasattr(store, "open_identity_holds"):
                open_holds = [
                    h
                    for h in store.open_identity_holds()
                    if h.existing_person_id in matching_person_ids
                    or h.incoming_person_id in matching_person_ids
                ]
            conflicting_slots = sum(
                1
                for s in slots
                if s.state == SlotState.CONTRADICTED or str(s.state).upper() == "CONFLICTING"
            )
            conflict_count = len(open_holds) + conflicting_slots

            # 9. Correction history
            audit_rows = self._fetchall(
                """
                SELECT 1 FROM audit
                WHERE (object_id = %s OR object_id LIKE %s)
                  AND (object_kind IN ('slot_correction', 'correction', 'slot') OR action LIKE %s)
                """,
                (str(hh), f"{hh}:%", "correct:%"),
            )
            correction_count = len(audit_rows)

            results.append(
                HouseholdFacts(
                    household_id=hh,
                    profile_count=profile_count,
                    research_runs_count=runs_count,
                    identity_status=identity_status,
                    evidence_count=evidence_count,
                    undated_count=undated_count,
                    property_address_present=has_property_addr,
                    typed_contact_fields=tuple(contacts),
                    relationship_records_count=rel_count,
                    education_records_count=edu_count,
                    conflict_count=conflict_count,
                    correction_count=correction_count,
                )
            )

        return results
