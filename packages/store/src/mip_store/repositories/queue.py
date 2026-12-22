# ruff: noqa: F401, F403, F405, F811
"""Queue repository."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from mip_contracts.ids import ProfileId

from ._base import *  # noqa: F401,F403

if TYPE_CHECKING:
    from ..postgres import PostgresStore
    from ._base import _PostgresBase
else:
    _PostgresBase = object


class QueueRepo(_PostgresBase):
    """Mechanical QueueRepo mixin; state and transaction ownership remain on the facade."""

    def fire(self, event: CandidateEvent) -> None:
        """Persist the entry. ``surfaced_by`` is human-readable and rides all the way to
        the dossier header (Functional §2).

        Cooldown and stronger-entry-override *scheduling* is the ``entry`` component's
        rule and arrives with the detectors (MVP §2: entry is STUB+); the column exists
        and is written as-is.
        """
        store = cast("PostgresStore", self)
        if event.person is not None and store.effective_household_for_person(event.person) is None:
            return
        if event.evidence_ref is not None and self._fetchone(
            "SELECT 1 AS found FROM candidate_queue WHERE evidence_ref = %s",
            (str(event.evidence_ref),),
        ):
            return
        triggering_profile_id = event.triggering_profile_id
        if event.person is not None:
            profile = store.profile_for_person(event.household, event.person)
            if triggering_profile_id is None and profile is not None:
                triggering_profile_id = profile.profile_id
            if triggering_profile_id is not None and (
                profile is None or profile.profile_id != triggering_profile_id
            ):
                raise ValueError("an entry trigger must name its person's profile")
        # A no-cooldown event is the operator's manual escape hatch (MVP §7), so an active
        # detector cooldown must never suppress it.
        latest = (
            None
            if event.cooldown_until is None
            else self._fetchone(
                """
            SELECT entry, entry_strength, person_id
              FROM candidate_queue
             WHERE household_id = %s AND cooldown_until > %s
             ORDER BY fired_at DESC, queue_seq DESC LIMIT 1
            """,
                (event.household, event.fired_at),
            )
        )
        if latest is not None:
            distinct_profile_first_party_reentry = (
                event.first_party_trigger
                and event.person is not None
                and event.person != (PersonId(latest["person_id"]) if latest["person_id"] else None)
            )
            same_entry = latest["entry"] == event.kind.value
            stronger_override = (
                latest["entry"] != event.kind.value and event.strength > latest["entry_strength"]
            )
            if not distinct_profile_first_party_reentry and (same_entry or not stronger_override):
                return
        with self._write("entry"):
            self._conn.execute(
                """
                INSERT INTO candidate_queue (household_id, person_id, entry, entry_strength,
                                             surfaced_by, fired_at, cooldown_until, evidence_ref,
                                             first_party_trigger, triggering_profile_id)
                VALUES (%s,%s,%s::entry_kind,%s,%s,%s,%s,%s,%s,%s)
                """,
                (
                    event.household,
                    event.person,
                    event.kind.value,
                    event.strength,
                    event.surfaced_by,
                    event.fired_at,
                    event.cooldown_until,
                    str(event.evidence_ref) if event.evidence_ref is not None else None,
                    event.first_party_trigger,
                    triggering_profile_id,
                ),
            )

    @property
    def queue(self) -> list[CandidateQueueRow]:
        return [
            CandidateQueueRow(
                household_id=HouseholdId(row["household_id"]),
                person_id=PersonId(row["person_id"]) if row["person_id"] else None,
                triggering_profile_id=(
                    ProfileId(row["triggering_profile_id"])
                    if row.get("triggering_profile_id")
                    else None
                ),
                entry=row["entry"],
                entry_strength=row["entry_strength"],
                surfaced_by=row["surfaced_by"],
                fired_at=row["fired_at"],
                cooldown_until=row["cooldown_until"],
                evidence_ref=row["evidence_ref"],
                first_party_trigger=row.get("first_party_trigger", False),
                status=row["status"],
            )
            for row in self._fetchall("SELECT * FROM candidate_queue ORDER BY queue_seq")
        ]

    def queued_candidates(self) -> list[CandidateQueueRow]:
        return self.queue
