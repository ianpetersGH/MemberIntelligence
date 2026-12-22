# ruff: noqa: F401, F403, F405, F811
"""Identity repository."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .. import memory_store as _facade
from ._base import *  # noqa: F401,F403

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


def _now() -> datetime:
    return _facade._now()


class IdentityRepo(_InMemoryBase):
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
        """Create a household and its slots.

        Every applicable slot is written UNKNOWN at creation. UNKNOWN rows exist from record
        creation; a slot is never implicitly empty and never implicitly zero (F2.6) — the
        rule whose lapse the spec calls "the most likely bug in the whole system".
        """
        self.households[household] = Household(
            household_id=household,
            label=label,
            municipality=municipality,
            geo_anchors=dict(geo_anchors or {}),
        )
        for person in people or []:
            self.people[person.person_id] = person
        self.initialize(
            household,
            [
                Slot(
                    household_id=household,
                    slot_name=spec.slot_name,
                    family=spec.family,
                    value_weight=spec.value_weight,
                    applicable=applicable is None or spec.slot_name in applicable,
                )
                for spec in self.inventory
            ],
        )
        self._record_audit("store", "create", "household", household)
        return household

    def add_person(self, person: Person) -> PersonId:
        """Insert only; source resolution is the sole authority for identity updates."""
        if person.person_id in self.people:
            return person.person_id
        self.people[person.person_id] = person
        self._record_audit("ingest", "create", "person", person.person_id)
        return person.person_id

    def person_by_id(self, person_id: PersonId) -> Person | None:
        return self.people.get(person_id)

    def people_for_name_municipality(self, name: str, municipality: str) -> list[Person]:
        """Return municipality candidates; ingest owns the explicit name comparison."""
        normalized = _municipality_identity(municipality)
        return [
            person
            for person in self.people.values()
            if (household := self.households.get(person.household_id)) is not None
            and _municipality_identity(household.municipality or "") == normalized
        ]

    def update_person_from_source(self, person: Person) -> None:
        if person.person_id not in self.people:
            raise ValueError(f"unknown person for source update: {person.person_id}")
        self.people[person.person_id] = person
        self._record_audit("ingest", "update", "person", person.person_id)

    def fill_person_identity_blanks(self, person: Person) -> None:
        existing = self.people.get(person.person_id)
        if existing is None:
            raise ValueError(f"unknown person for blank-fill: {person.person_id}")
        update: dict[str, object] = {}
        if not existing.age_band or existing.age_band == "unknown":
            if person.age_band and person.age_band != "unknown":
                update["age_band"] = person.age_band
        if not existing.spouse_name and person.spouse_name:
            update["spouse_name"] = person.spouse_name
        if update:
            update["updated_at"] = _now()
            self.people[person.person_id] = existing.model_copy(update=update)
            self._record_audit("ingest", "fill_identity_blanks", "person", person.person_id)

    def record_source_ref(self, person_id: PersonId, ref: SourceRecordRef) -> None:
        if person_id not in self.people:
            raise ValueError(f"source record references unknown person: {person_id}")
        key = (ref.source_kind, ref.upstream_id)
        current = self.source_refs.get(key)
        if current is None:
            self.source_refs[key] = (person_id, ref)
            self._record_audit(
                "ingest", "create", "source_record", f"{ref.source_kind}:{ref.upstream_id}"
            )
            return
        if (
            self._effective_source_person(*key) != person_id
            or current[1].payload_fingerprint != ref.payload_fingerprint
        ):
            raise SourceRecordImmutable(
                "source record already exists with different person or fingerprint; "
                "resolve the changed upstream payload explicitly"
            )

    def source_refs_for(self, person_id: PersonId) -> list[SourceRecordRef]:
        return [
            ref
            for (kind, upstream_id), (_linked_person, ref) in self.source_refs.items()
            if self._effective_source_person(kind, upstream_id) == person_id
        ]

    def person_for_source(
        self, source_kind: IdentitySourceKind, upstream_id: str
    ) -> PersonId | None:
        current = self.source_refs.get((source_kind, upstream_id))
        return None if current is None else self._effective_source_person(source_kind, upstream_id)

    def record_identity_hold(self, hold: IdentityHold) -> None:
        if hold.existing_person_id not in self.people or hold.incoming_person_id not in self.people:
            raise ValueError("identity holds must link persisted people")
        self.identity_holds.setdefault(hold.hold_id, hold)
        self._record_audit("ingest", "create", "identity_hold", hold.hold_id)

    def open_identity_holds(self) -> list[IdentityHold]:
        return sorted(
            (hold for hold in self.identity_holds.values() if hold.status == "open"),
            key=lambda hold: (hold.created_at, hold.hold_id),
        )

    def record_merge_decision(self, decision: MergeDecision) -> None:
        if decision.person_id not in self.people:
            raise ValueError("merge decision must reference a persisted person")
        self.merge_decisions.append(decision)
        self._record_audit(
            decision.decided_by,
            "create",
            "merge_decision",
            f"{decision.person_id}:{decision.attached_source.source_kind}:{decision.attached_source.upstream_id}",
        )

    def merge_decisions_for(self, person_id: PersonId) -> list[MergeDecision]:
        # List insertion order mirrors Postgres ``merge_decision.decision_seq``.
        return [item for item in self.merge_decisions if item.person_id == person_id]

    def list_households(self) -> list[HouseholdId]:
        return sorted(self.households.keys())

    def set_entry_context(self, household: HouseholdId, context: EntryContext) -> None:
        self.entry_context[household] = context
