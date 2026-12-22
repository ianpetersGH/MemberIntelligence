"""Entry events and detectors (Architecture C.11)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .enums import EntryKind
from .ids import DeedId, EventId, FactId, HouseholdId, PersonId, ProfileId


class CandidateEvent(BaseModel):
    """Fired into ``store.QueueWriter``. ``surfaced_by`` is human-readable and rides all the
    way to the dossier header (Functional §2)."""

    model_config = ConfigDict(extra="forbid")

    household: HouseholdId
    person: PersonId | None = None
    #: Optional at producers that run before the gate. Queue persistence fills this from
    #: the unique household/person profile when available, so ``surfaced_by`` remains
    #: attached to the adult who triggered it rather than becoming anonymous household
    #: context.
    triggering_profile_id: ProfileId | None = None
    kind: EntryKind
    strength: float = Field(ge=0.0, le=1.0)
    evidence_ref: FactId | EventId | DeedId | None = None
    fired_at: datetime
    #: Computed by ``entry`` from config; ``None`` keeps manual seeds uncooldowned.
    cooldown_until: datetime | None = None
    #: A club-owned trigger attributable to this exact person.  Household cooldowns remain
    #: household-level, but a second profiled adult's own first-party trigger is allowed
    #: to re-enter during another adult's cooldown (ADR-0023 final ruling).
    first_party_trigger: bool = False
    surfaced_by: str

    @model_validator(mode="after")
    def _profile_trigger_has_a_person(self) -> CandidateEvent:
        if self.triggering_profile_id is not None and self.person is None:
            raise ValueError("a triggering profile requires its triggering person")
        return self


@runtime_checkable
class EntryDetector(Protocol):
    """Detectors are pure functions over store reads."""

    kind: EntryKind

    def detect(self, since: datetime) -> Iterable[CandidateEvent]: ...


#: The MVP's only entry: the seed CLI fires exactly this through the real QueueWriter path
#: (MVP §2 / step 3), so the queue plumbing is exercised while the detector registry waits.
MANUAL_SEED_SURFACED_BY = "Manually seeded by operator"

__all__ = ["MANUAL_SEED_SURFACED_BY", "CandidateEvent", "EntryDetector"]
