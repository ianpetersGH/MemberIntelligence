# ruff: noqa: F401, F403, F405, F811
"""Queue repository."""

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


class QueueRepo(_InMemoryBase):
    """Mechanical QueueRepo mixin; state and transaction ownership remain on the facade."""

    def fire(self, event: CandidateEvent) -> None:
        if event.person is not None and self.effective_household_for_person(event.person) is None:
            return
        if event.evidence_ref is not None and any(
            row.evidence_ref == str(event.evidence_ref) for row in self.queue
        ):
            return
        triggering_profile_id = event.triggering_profile_id
        if event.person is not None:
            profile = self.profile_for_person(event.household, event.person)
            if triggering_profile_id is None and profile is not None:
                triggering_profile_id = profile.profile_id
            if triggering_profile_id is not None and (
                profile is None or profile.profile_id != triggering_profile_id
            ):
                raise ValueError("an entry trigger must name its person's profile")
        # A no-cooldown event is the operator's manual escape hatch (MVP §7), so an active
        # detector cooldown must never suppress it.
        active = (
            []
            if event.cooldown_until is None
            else [
                row
                for row in self.queue
                if row.household_id == event.household
                and row.cooldown_until is not None
                and row.cooldown_until > event.fired_at
            ]
        )
        latest = max(active, key=lambda row: row.fired_at, default=None)
        if latest is not None:
            distinct_profile_first_party_reentry = (
                event.first_party_trigger
                and event.person is not None
                and event.person != latest.person_id
            )
            same_entry = latest.entry is event.kind
            stronger_override = (
                event.kind is not latest.entry and event.strength > latest.entry_strength
            )
            if not distinct_profile_first_party_reentry and (same_entry or not stronger_override):
                return
        self.queue.append(
            CandidateQueueRow(
                household_id=event.household,
                person_id=event.person,
                triggering_profile_id=triggering_profile_id,
                entry=event.kind,
                entry_strength=event.strength,
                surfaced_by=event.surfaced_by,
                fired_at=event.fired_at,
                cooldown_until=event.cooldown_until,
                evidence_ref=str(event.evidence_ref) if event.evidence_ref is not None else None,
                first_party_trigger=event.first_party_trigger,
            )
        )
        self.entry_context[event.household] = EntryContext(
            kind=event.kind,
            strength=event.strength,
            surfaced_by=event.surfaced_by,
            fired_at=event.fired_at,
            triggering_profile_id=triggering_profile_id,
            territorial_ceiling_armed=event.kind is EntryKind.territorial,
            crossed_into_behavioral=event.kind
            not in {EntryKind.territorial, EntryKind.manual_seed},
        )
        self._record_audit("entry", "fire", "candidate_queue", event.household)

    def queued_candidates(self) -> list[CandidateQueueRow]:
        return list(self.queue)
