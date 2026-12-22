"""Phase 4 entry detectors.

Detectors read landed source records and return events; they never write the queue. The
caller sends those events through ``QueueWriter.fire``, keeping C.11's pure-read seam.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from mip_contracts.config import AppConfig, EntryConfig
from mip_contracts.entity_resolution import DeedInstrument
from mip_contracts.entry import CandidateEvent
from mip_contracts.enums import EntityTier, EntryKind


class TerritorialDeedDetector:
    """Turn already-qualified territorial deed rows into candidate events."""

    kind = EntryKind.territorial

    def __init__(
        self,
        *,
        store: Any,
        config: AppConfig | None = None,
        resolver: Any | None = None,
    ) -> None:
        self.store = store
        self.entry = config.entry if config is not None else EntryConfig()
        self.resolver = resolver

    def detect(self, since) -> list[CandidateEvent]:
        rows = self.store.read_territorial_deeds(since=since)
        events: list[CandidateEvent] = []
        for deed in rows:
            household = deed.household_id
            person = deed.person_id
            if deed.grantee_kind == "entity":
                # ASSUMPTION(Phase 4.2): the detector remains constructible from a store
                # alone for pure-read/person-deed use. Entity rows require composition to
                # inject the contracts-level resolver; without one they remain deferred.
                if self.resolver is None:
                    continue
                resolution = self.resolver.resolve(
                    deed.grantee_name,
                    DeedInstrument(
                        deed_id=deed.deed_id,
                        instrument_id=deed.instrument_ref,
                        grantee_name=deed.grantee_name,
                        parcel_id=deed.parcel_ref,
                        recorded_on=deed.recorded_on,
                    ),
                )
                if resolution.tier is not EntityTier.confirmed:
                    continue
                household = resolution.household
                person = None
            if household is None:
                continue
            fired_at = deed.ingested_at
            days = self.entry.cooldown_days.get(self.kind, 90)
            month = (deed.recorded_on or fired_at.date()).strftime("%B %Y")
            # The street as the deed states it (ADR-0029). Read leniently: rows ingested
            # before migration 0011 and not yet backfilled carry none, and older duck-typed
            # store doubles predate the field — both fall back to the municipality form.
            address = getattr(deed, "property_address", None)
            where = f"at {address}, {deed.municipality}" if address else f"in {deed.municipality}"
            events.append(
                CandidateEvent(
                    household=household,
                    person=person,
                    kind=self.kind,
                    strength=self.entry.territorial_strength,
                    evidence_ref=deed.deed_id,
                    fired_at=fired_at,
                    cooldown_until=fired_at + timedelta(days=days),
                    surfaced_by=f"Territorial: high-value property purchase {where}, {month}",
                )
            )
        return events


__all__ = ["TerritorialDeedDetector"]
