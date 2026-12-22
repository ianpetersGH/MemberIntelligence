# ruff: noqa: F401, F403, F405, F811
"""Facts and slot repository."""

from __future__ import annotations

from typing import TYPE_CHECKING

from mip_contracts.confidence import undated_confidence_cap

from .. import memory_store as _facade
from ._base import *  # noqa: F401,F403

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


def _now() -> datetime:
    return _facade._now()


class FactsRepo(_InMemoryBase):
    """Mechanical FactsRepo mixin; state and transaction ownership remain on the facade."""

    def _live_facts_for(self, fact: NewFact) -> list[Fact]:
        """Find supersession candidates by effective identity ownership."""

        assignments = getattr(self, "fact_assignments", {})
        return [
            existing
            for existing in self.facts.values()
            if existing.valid_to is None
            and existing.category == fact.category
            and assignments.get(existing.fact_id, (existing.person_id, existing.household_id))
            == (fact.person_id, fact.household_id)
        ]

    def append(self, fact: NewFact) -> FactId:
        """Facts accrete. A superseding write closes the prior row's ``valid_to``; nothing
        is ever overwritten."""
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

        for existing in self._live_facts_for(fact):
            if existing.valid_to is not None:
                raise SupersessionRequired(
                    "attempted to supersede an already-closed fact row; facts accrete"
                )
            self.facts[existing.fact_id] = existing.model_copy(update={"valid_to": now})

        fact_id = FactId(self._next("fact"))
        stored = Fact(
            **fact.model_dump(),
            fact_id=fact_id,
            valid_from=valid_from,
            retrieved_at=now,
        )
        stored = stored.model_copy(update={"confidence": confidence})
        self.facts[fact_id] = stored
        self._record_audit(fact.created_by, "append", "fact", fact_id)
        return fact_id

    def corroborate(self, fact_id: FactId, run_id: RunId) -> None:
        """A counter, not a new row. Corroboration is counted, not merged (Tech §2)."""
        fact = self.facts[fact_id]
        self.facts[fact_id] = fact.model_copy(
            update={"corroborating_runs": fact.corroborating_runs + 1}
        )
        self._record_audit(str(run_id), "corroborate", "fact", fact_id)

    def facts_for(self, household: HouseholdId, as_of: datetime | None = None) -> list[Fact]:
        out: list[Fact] = []
        for fact in self.facts.values():
            effective = self._effective_fact(fact)
            if effective.household_id != household:
                continue
            if as_of is not None:
                if fact.valid_from > as_of:
                    continue
                if fact.valid_to is not None and fact.valid_to <= as_of:
                    continue
            elif fact.valid_to is not None:
                continue
            out.append(effective)
        return out

    def facts_for_person(self, person: PersonId) -> list[Fact]:
        return [
            self._effective_fact(fact)
            for fact in self.facts.values()
            if self._effective_fact(fact).person_id == person and fact.valid_to is None
        ]

    def fact_history(self, household: HouseholdId) -> list[Fact]:
        return [
            self._effective_fact(fact)
            for fact in self.facts.values()
            if self._effective_fact(fact).household_id == household
        ]

    def initialize(self, household: HouseholdId, slots: list[Slot]) -> None:
        for slot in slots:
            if slot.state is not SlotState.UNKNOWN:
                raise MonotonicSlotViolation(
                    "slots are initialised UNKNOWN; a resolved slot is the resolver's job"
                )
            self.slots[(household, slot.slot_name)] = slot

    def resolve(
        self,
        household: HouseholdId,
        slot: str,
        state: SlotState,
        fact_ref: FactId | None,
        resolved_by: ResolvedBy,
    ) -> None:
        if resolved_by is ResolvedBy.research and state is SlotState.ABSENT:
            raise ResearchAbsentForbidden(
                "research can never establish absence (FR8 / Core rail 1). A pass that finds "
                "nothing lowers completeness; it does not write a negative."
            )
        key = (household, slot)
        current = self.slots.get(key)
        if current is None:
            raise SlotNotApplicable(f"slot {slot!r} does not exist for household {household!r}")
        if not current.applicable:
            raise SlotNotApplicable(f"slot {slot!r} is not applicable to household {household!r}")
        if current.state is not SlotState.UNKNOWN and current.state is not state:
            raise MonotonicSlotViolation(
                f"slot {slot!r} is already resolved {current.state}; transitions are monotone "
                "(UNKNOWN -> resolved)"
            )
        # `fact_ref` and `resolved_by` describe ONE event and move together: a resolve from
        # UNKNOWN is the resolution and sets both, a resolve onto the state the slot already
        # holds is corroboration and changes neither (see PostgresStore.resolve).
        is_resolution = current.state is SlotState.UNKNOWN
        self.slots[key] = current.model_copy(
            update={
                "state": state,
                "fact_ref": fact_ref if is_resolution else current.fact_ref,
                "resolved_by": resolved_by if is_resolution else current.resolved_by,
                # Sticky-TRUE on any research touch, in any order (Tech §2). The
                # research-free variant excludes on THIS, not on resolved_by.
                "research_contributed": current.research_contributed
                or resolved_by is ResolvedBy.research,
                "as_of": _now(),
            }
        )
        self._record_audit(resolved_by.value, "resolve", "slot", f"{household}:{slot}")

    def correct(self, household: HouseholdId, slot: str, *, reason: str) -> None:
        """Legally vacate a bad slot resolution while retaining its history."""
        key = (household, slot)
        current = self.slots.get(key)
        if current is None:
            raise SlotNotApplicable(f"slot {slot!r} does not exist for household {household!r}")
        if not reason.strip():
            raise ValueError("slot correction requires a non-empty audit reason")

        now = _now()
        if current.fact_ref is not None:
            fact = self.facts.get(current.fact_ref)
            if fact is not None and fact.valid_to is None:
                self.facts[current.fact_ref] = fact.model_copy(update={"valid_to": now})
        self.slots[key] = current.model_copy(
            update={
                "state": SlotState.UNKNOWN,
                "fact_ref": None,
                "resolved_by": None,
                "as_of": now,
                # Sticky by design: correction must not launder research contribution.
                "research_contributed": current.research_contributed,
            }
        )
        # ASSUMPTION(Phase 4.0): AuditRow has no detail field, so the required correction
        # reason is encoded in its action, matching the Postgres audit row.
        self._record_audit("store", f"correct:{reason.strip()}", "slot", f"{household}:{slot}")

    def household_facts_for_release(
        self, household: HouseholdId | None = None
    ) -> list[HouseholdFacts]:
        """Read model of household facts for release cohort selection (#597 S2)."""
        from mip_contracts.enums import IdentityStatus
        from mip_contracts.store import HouseholdFacts

        all_hhs: set[HouseholdId] = set(self.households.keys())
        profiles_dict = getattr(self, "profiles", {})
        for p in profiles_dict.values():
            if getattr(p, "household_id", None):
                all_hhs.add(p.household_id)
        for hh, _slot in getattr(self, "slots", {}):
            all_hhs.add(hh)
        for f in getattr(self, "facts", {}).values():
            if getattr(f, "household_id", None):
                all_hhs.add(f.household_id)
        for deed in getattr(self, "territorial_deeds", {}).values():
            if getattr(deed, "household_id", None):
                all_hhs.add(deed.household_id)
        for run in getattr(self, "research_runs", {}).values():
            if getattr(run, "household_id", None):
                all_hhs.add(run.household_id)
        evidence_dict = getattr(self, "_evidence_records", {})
        for ev in evidence_dict.values():
            if getattr(ev, "household_id", None):
                all_hhs.add(ev.household_id)

        if household is not None:
            if household not in all_hhs:
                return []
            target_households = [household]
        else:
            target_households = sorted(all_hhs)

        results: list[HouseholdFacts] = []
        research_runs_dict = getattr(self, "research_runs", {})
        deeds_dict = getattr(self, "territorial_deeds", {})
        audit_list = getattr(self, "audit", [])
        slots_dict = getattr(self, "slots", {})

        for hh in target_households:
            # 1. Profile count
            matching_profiles = [
                p for p in profiles_dict.values() if getattr(p, "household_id", None) == hh
            ]
            person_ids = {p.person_id for p in matching_profiles}
            profile_count = len(matching_profiles)
            if profile_count == 0 and hh in self.households:
                profile_count = 1

            # 2. Research runs and identity_status
            runs = [
                r for r in research_runs_dict.values() if getattr(r, "household_id", None) == hh
            ]
            runs_count = len(runs)
            identity_status: IdentityStatus | str | None = None
            if any(getattr(r, "identity_status", None) == IdentityStatus.AMBIGUOUS for r in runs):
                identity_status = IdentityStatus.AMBIGUOUS
            elif runs:
                identity_status = getattr(runs[-1], "identity_status", None)

            # 3. Evidence count
            evidence_records = [
                e for e in evidence_dict.values() if getattr(e, "household_id", None) == hh
            ]
            evidence_count = len(evidence_records)

            # 4. Undated count
            undated_evidence = sum(
                1
                for e in evidence_records
                if getattr(e, "date_status", None) is DateStatus.undated
                or getattr(e, "date_status", None) == "undated"
            )
            hh_facts = [
                f
                for f in getattr(self, "facts", {}).values()
                if getattr(f, "household_id", None) == hh
            ]
            undated_facts = sum(
                1
                for f in hh_facts
                if getattr(f, "date_status", None) is DateStatus.undated
                or getattr(f, "date_status", None) == "undated"
            )
            undated_count = undated_evidence + undated_facts

            # 5. Property address presence
            has_property_addr = any(
                getattr(deed, "household_id", None) == hh
                and bool(getattr(deed, "property_address", None))
                for deed in deeds_dict.values()
            )
            if not has_property_addr:
                has_property_addr = any(
                    k[0] == hh
                    and k[1] in ("regional_property_tie", "second_home_owner")
                    and s.state == SlotState.CONFIRMED
                    for k, s in slots_dict.items()
                )
            if not has_property_addr:
                has_property_addr = any(
                    getattr(f, "household_id", None) == hh
                    and (
                        getattr(f, "category", "") in ("regional", "regional_property_tie")
                        or bool(getattr(f, "body", {}).get("property_address"))
                    )
                    for f in hh_facts
                )

            # 6. Typed contact fields
            contacts = [
                getattr(e, "claim", "contact")
                for e in evidence_records
                if str(getattr(e, "category", "")).lower() == "contact"
            ]
            if hasattr(self, "research_anchors_for_profile"):
                for prof in matching_profiles:
                    for anchor in self.research_anchors_for_profile(prof.profile_id):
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
            rel_records = []
            if hasattr(self, "research_relationships_for"):
                rel_records = self.research_relationships_for(hh)
            rel_count = len(rel_records)
            edu_count = sum(
                1
                for e in evidence_records
                if str(getattr(e, "category", "")).lower() == "education"
                or (getattr(e, "detail", None) and "study" in str(getattr(e.detail, "subtype", "")))
            )

            # 8. Conflict projection
            open_holds = []
            if hasattr(self, "open_identity_holds"):
                open_holds = [
                    h
                    for h in self.open_identity_holds()
                    if h.existing_person_id in person_ids or h.incoming_person_id in person_ids
                ]
            conflicting_slots = sum(
                1
                for k, s in slots_dict.items()
                if k[0] == hh
                and (s.state == SlotState.CONTRADICTED or str(s.state).upper() == "CONFLICTING")
            )
            conflict_count = len(open_holds) + conflicting_slots

            # 9. Correction history
            corrections = [
                row
                for row in audit_list
                if (row.object_id == str(hh) or row.object_id.startswith(f"{hh}:"))
                and (
                    row.object_kind in ("slot_correction", "correction")
                    or row.action.startswith("correct:")
                )
            ]
            correction_count = len(corrections)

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
