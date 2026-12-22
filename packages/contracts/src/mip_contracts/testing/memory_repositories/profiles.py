"""In-memory profile and projection repository (ADR-0023).

The shared memory store already owns a re-entrant lock for repository mutation.  This
mixin deliberately reuses it instead of adding a lock: a second lock would break nested
``transaction()`` calls and make the fake less faithful than Postgres.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import TYPE_CHECKING

from mip_contracts.domain import Slot
from mip_contracts.enums import ResolvedBy, SlotState
from mip_contracts.errors import (
    MonotonicSlotViolation,
    ProfileImmutable,
    ResearchAbsentForbidden,
    SlotNotApplicable,
)
from mip_contracts.ids import FactId, HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import (
    HouseholdProjection,
    HouseholdProjectionReceipt,
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileProjectionInput,
    ProfileRepairMove,
    ProfileResearchPosture,
    ProfileSupersession,
    SlotRef,
    live_projection_slots,
)
from mip_contracts.profile_projection import project_household, projected_slots_to_legacy_rows
from mip_contracts.research_anchor import ResearchAnchor, effective_anchors
from mip_contracts.source_chassis import canonical_json

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


#: Mirrors ``PostgresStore._LINEAGE_MAX_DISTANCE``.  A lineage is operator-authored and a
#: handful of hops deep at most; the bound is what makes a lineage read terminate on its own
#: rather than by an argument about which shapes the write guard has excluded.
#:
#: Reaching it raises in both stores (issue #295 slice 5) rather than returning the prefix:
#: a truncated lineage answered as if it were whole is exactly what makes cadence read a live
#: successor as never-researched.  See ``PostgresStore._LINEAGE_MAX_DISTANCE`` for the ruling.
_LINEAGE_MAX_DISTANCE = 64

_TRUNCATED_LINEAGE = (
    "person profile lineage is deeper than the walk bound; "
    "refusing to answer from a truncated chain"
)


def _now() -> datetime:
    from .. import memory_store as facade

    return facade._now()


class ProfilesRepo(_InMemoryBase):
    """Profile origin, person-scoped slots, and projection receipts."""

    def _profile_state(self) -> None:
        if hasattr(self, "person_profiles"):
            return
        # Reuse SourceChassisRepo's RLock.  Every InMemoryStore composes it before this
        # mixin; keeping one lock preserves re-entrancy under `transaction()`.
        self._source_state()
        self.person_profiles: dict[str, PersonProfile] = {}
        self._profile_by_person: dict[tuple[HouseholdId, PersonId], str] = {}
        self.profile_slots: dict[SlotRef, Slot] = {}
        self._household_projection_receipts: dict[
            HouseholdId, list[HouseholdProjectionReceipt]
        ] = {}
        # Keyed by the superseded profile: the primary key of ``person_profile_supersession``
        # is what makes "a profile is superseded at most once" structural rather than
        # conventional, so the fake keys the same way (ADR-0024 §1, issue #295 slice 2).
        self.profile_supersessions: dict[str, ProfileSupersession] = {}
        self.profile_research_anchors: dict[str, ResearchAnchor] = {}

    def _preprofile_repair_history_crosses_a_person(
        self, household: HouseholdId, person: PersonId
    ) -> bool:
        """Does this household hold repair history addressed to somebody else? (issue #298)

        The adoption trigger originally re-addressed the pre-profile slot surface to a
        household's first origin profile by ``UPDATE``-ing ``identity_slot_assignment``,
        which the baseline refuses outright -- the overlay rows are append-only evidence of a
        repair an operator already performed.  The baseline makes the adoption decline
        instead, in exactly the cases that ``UPDATE`` would have matched a row, because the
        base rows cannot be moved out from under overlay history addressed to someone else
        without orphaning it.  This is the same condition, so the fake declines where
        Postgres declines rather than laundering one person's repaired slot onto another's
        first profile.

        The one modelling difference is deliberate: this store's overlay map is
        household-keyed and its base slots are ownerless, the pre-#283 shape, so a row that
        identity repair did not stamp with a person is attributed to the household's
        pre-profile slot owner -- which is exactly the person ``create_household`` addresses
        the inventory to in Postgres (``persisted_people[0]``).
        """

        preprofile_owner = next(
            (
                candidate.person_id
                for candidate in self.people.values()
                if candidate.household_id == household
            ),
            None,
        )
        return any(
            (assignment.person_id or preprofile_owner) != person
            for (assignment_household, _), assignment in self.slot_assignments.items()
            if assignment_household == household
        )

    def instantiate_profile(self, profile: PersonProfile) -> PersonProfile:
        self._profile_state()
        if not profile.is_runtime_instantiated:
            raise ProfileImmutable("legacy_single_subject exists only for migration backfill")
        person = self.people.get(profile.person_id)
        if person is None or person.household_id != profile.household_id:
            raise ValueError("a profile must reference a persisted person in its household")
        with self._source_chassis_lock:
            existing_by_id = self.person_profiles.get(str(profile.profile_id))
            existing_profile_id = self._profile_by_person.get(
                (profile.household_id, profile.person_id)
            )
            if existing_by_id is not None:
                if not _same_profile_origin(existing_by_id, profile):
                    raise ProfileImmutable(
                        "a profile id cannot be rebound to different instantiation facts"
                    )
                return existing_by_id
            if existing_profile_id is not None:
                raise ProfileImmutable(
                    "a person cannot be reinstantiated under another profile basis"
                )
            # A new household has no historical subject to designate.  The store, which
            # can see whether this is the first profile, records the structural origin bit
            # for the first valid gate result.  The gate itself deliberately cannot make
            # that decision: it has no I/O and therefore cannot confuse a second adult's
            # declaration with a new household's first profile.
            first_profile = not any(
                row.household_id == profile.household_id for row in self.person_profiles.values()
            )
            # The real migration transfers the pre-profile household slot surface to the
            # first admissible profile. Mirror that here before registering the profile so
            # a legacy household does not appear to lose its resolved values when it gains
            # the explicit person key -- and mirror, too, the case where it declines.
            adopts = first_profile and not self._preprofile_repair_history_crosses_a_person(
                profile.household_id, profile.person_id
            )
            legacy_slots = (
                {
                    slot.slot_name: slot
                    for slot in super()._effective_slots_for(profile.household_id)
                }
                if adopts
                else {}
            )
            if first_profile:
                profile = profile.model_copy(update={"is_origin_profile": True})
            if profile.is_origin_profile and any(
                row.household_id == profile.household_id and row.is_origin_profile
                for row in self.person_profiles.values()
            ):
                raise ProfileImmutable("a household has exactly one origin profile")
            self.person_profiles[str(profile.profile_id)] = profile
            self._profile_by_person[(profile.household_id, profile.person_id)] = str(
                profile.profile_id
            )
            for spec in self.inventory:
                ref = SlotRef(
                    household_id=profile.household_id,
                    person_id=profile.person_id,
                    slot_name=spec.slot_name,
                )
                legacy = legacy_slots.get(spec.slot_name)
                self.profile_slots[ref] = (
                    legacy.model_copy(update={"person_id": profile.person_id})
                    if legacy is not None
                    else Slot(
                        household_id=profile.household_id,
                        person_id=profile.person_id,
                        slot_name=spec.slot_name,
                        family=spec.family,
                        value_weight=spec.value_weight,
                    )
                )
            self._record_audit("store", "instantiate", "person_profile", str(profile.profile_id))
            return profile

    def profiles_for_household(self, household: HouseholdId) -> tuple[PersonProfile, ...]:
        self._profile_state()
        return tuple(
            sorted(
                (
                    profile
                    for profile in self.person_profiles.values()
                    if profile.household_id == household
                ),
                key=lambda profile: (not profile.is_origin_profile, str(profile.person_id)),
            )
        )

    def profile(self, profile_id: ProfileId) -> PersonProfile | None:
        self._profile_state()
        return self.person_profiles.get(ProfileId(str(profile_id)))

    def profile_for_person(self, household: HouseholdId, person: PersonId) -> PersonProfile | None:
        self._profile_state()
        profile_id = self._profile_by_person.get((household, person))
        return self.person_profiles.get(profile_id) if profile_id is not None else None

    def record_profile_research_posture(
        self,
        profile_id: str,
        posture: ProfileResearchPosture,
        *,
        attempted_at: datetime | None = None,
        next_refresh_due_at: datetime | None = None,
    ) -> PersonProfile:
        self._profile_state()
        with self._source_chassis_lock:
            existing = self.person_profiles.get(str(profile_id))
            if existing is None:
                raise ValueError("unknown person profile")
            updated = existing.model_copy(
                update={
                    "research_posture": posture,
                    "last_research_attempt_at": (
                        attempted_at
                        if attempted_at is not None
                        else existing.last_research_attempt_at
                    ),
                    "next_refresh_due_at": (
                        # ``None`` is an intentional clear for a now-confirmed profile,
                        # not a request to retain an old thin/AMBIGUOUS refresh date.
                        next_refresh_due_at
                    ),
                }
            )
            self.person_profiles[str(profile_id)] = updated
            self._record_audit("research", "record_posture", "person_profile", str(profile_id))
            return updated

    # -- append-only profile lineage (ADR-0024 §1, issue #295 slice 2) --------------------

    def supersede_profile(self, record: ProfileSupersession) -> ProfileSupersession:
        """Append one lineage link, refusing what ``person_profile_supersede()`` refuses.

        The in-memory store diverging silently from Postgres on a profile rail is a recorded
        failure mode of this very issue (#298: the fake copied a repaired slot surface onto a
        newcomer where Postgres raised), so this refuses the same set of writes for the same
        reasons.  It is not a transliteration: this path checks replay first because it can,
        where the baseline proves both profiles exist before it reads the row, and the wording of
        each message is the Python vocabulary rather than the SQL one.  What the conformance
        suite holds the two stores to is agreeing with *each other*.
        """

        self._profile_state()
        with self._source_chassis_lock:
            existing = self.profile_supersessions.get(str(record.superseded_profile_id))
            if existing is not None:
                # Replay is idempotence, not compensation (ADR-0024 §4).
                if existing != record:
                    raise ProfileImmutable("a person profile can be superseded only once")
                return existing
            for profile_id in (record.superseded_profile_id, record.successor_profile_id):
                if str(profile_id) not in self.person_profiles:
                    raise ValueError("a profile supersession must reference instantiated profiles")
            if record.superseded_profile_id in self._forward_chain(record.successor_profile_id):
                raise ValueError("person profile lineage cannot form a cycle")
            self.profile_supersessions[str(record.superseded_profile_id)] = record
            self._record_audit(
                "store",
                f"supersede:{record.repair_kind.value}",
                "person_profile_supersession",
                f"{record.superseded_profile_id}:{record.successor_profile_id}",
            )
            return record

    def supersession_for(self, profile_id: ProfileId) -> ProfileSupersession | None:
        self._profile_state()
        return self.profile_supersessions.get(str(profile_id))

    def supersessions_for_household(
        self, household: HouseholdId
    ) -> tuple[ProfileSupersession, ...]:
        """Every lineage row retiring a profile of this household (issue #295 slice 5).

        Mirrors ``PostgresStore.supersessions_for_household`` including its ordering: the
        cadence and bench population reads this to decide which of a household's profiles are
        still live research subjects, and the two stores diverging on that would be the #298
        shape again.
        """

        self._profile_state()
        return tuple(
            sorted(
                (
                    row
                    for superseded, row in self.profile_supersessions.items()
                    if (profile := self.person_profiles.get(superseded)) is not None
                    and profile.household_id == household
                ),
                key=lambda row: str(row.superseded_profile_id),
            )
        )

    def _forward_chain(self, profile_id: ProfileId) -> tuple[ProfileId, ...]:
        """Every profile reachable going forward from this one, including itself.

        **Truncates rather than raising, deliberately** — mirroring
        ``PostgresStore._forward_chain``, and for the reason recorded there: this is the write
        path's cycle pre-check, and the authority behind it is the baseline's
        ``person_profile_supersede()``, whose own check is a ``WITH RECURSIVE ... UNION`` with
        no bound at all.  Raising here would make this fake refuse a repair Postgres accepts,
        because ``identity_repair_profile_move()`` reaches the lineage writer from inside SQL
        and never passes through the Python method — the #298 shape, from the other side.

        Slice 5's refuse-at-the-bound ruling applies to ``profile_lineage``, which is a read.
        """

        chain = [profile_id]
        seen = {profile_id}
        while len(chain) <= _LINEAGE_MAX_DISTANCE:
            row = self.profile_supersessions.get(str(chain[-1]))
            if row is None or row.successor_profile_id in seen:
                break
            chain.append(row.successor_profile_id)
            seen.add(row.successor_profile_id)
        return tuple(chain)

    def _forward_positions(self, profile_id: ProfileId) -> tuple[dict[ProfileId, int], bool]:
        """First-visit forward distances, plus whether the walk stopped at the bound.

        Separate from :meth:`_forward_chain` because the two answer different questions.  This
        one mirrors the descent CTE in ``PostgresStore.profile_lineage``, which deduplicates on
        ``(profile_id, distance)`` — so a loop keeps producing deeper rows until the bound
        rather than stopping at the first repeat, and reaching the bound is the signal that the
        walk ran out of room rather than out of graph.
        """

        positions: dict[ProfileId, int] = {profile_id: 0}
        node = profile_id
        for hop in range(_LINEAGE_MAX_DISTANCE):
            row = self.profile_supersessions.get(str(node))
            if row is None:
                return positions, False
            node = row.successor_profile_id
            positions.setdefault(node, hop + 1)
        return positions, True

    def profile_lineage(self, profile_id: ProfileId) -> tuple[ProfileId, ...]:
        """The ancestors reachable from this profile, plus its forward chain, oldest first.

        The converging-graph contract, mirrored from ``PostgresStore.profile_lineage``: the
        backward walk is a tree because several profiles may name one successor, the forward
        walk is linear because a profile is superseded at most once, siblings are absent, and
        the ordering is signed distance from the queried profile with profile id as the
        tie-break.  Both halves are bounded so a cycle terminates rather than looping — and
        then raises, because a lineage answered from a truncated walk is what makes a live
        successor read as never-researched (issue #295 slice 5).
        """

        self._profile_state()
        if str(profile_id) not in self.person_profiles:
            return ()
        predecessors: dict[ProfileId, list[ProfileId]] = {}
        for superseded, row in self.profile_supersessions.items():
            predecessors.setdefault(row.successor_profile_id, []).append(ProfileId(superseded))
        position: dict[ProfileId, int] = {profile_id: 0}
        frontier = [profile_id]
        distance = 0
        while frontier and distance < _LINEAGE_MAX_DISTANCE:
            distance += 1
            frontier = [
                earlier
                for node in frontier
                for earlier in predecessors.get(node, ())
                if position.setdefault(earlier, -distance) == -distance
            ]
        # Postgres bounds the ancestry CTE at ``distance < MAX``, so a node *at* the bound is
        # the signal that the walk stopped before it ran out of graph.  Same signal here.
        #
        # These are first-visit distances where Postgres takes each profile's *deepest* row.
        # In every shape the write guard permits the two are the same number: the backward
        # walk is a tree, because the primary key gives each profile at most one successor,
        # and the forward walk is linear — so every profile is reached by exactly one path.
        # They differ only inside a cycle, which cannot be written, and the forward walk below
        # reaches the bound there in both stores.  That agreement is asserted rather than
        # argued, in
        # ``test_a_cycle_forced_past_the_write_guard_raises_identically_in_both_stores``.
        forward, truncated = self._forward_positions(profile_id)
        if truncated or any(abs(step) >= _LINEAGE_MAX_DISTANCE for step in position.values()):
            raise ValueError(_TRUNCATED_LINEAGE)
        for node, step in forward.items():
            position.setdefault(node, step)
        return tuple(
            sorted(
                (node for node in position if str(node) in self.person_profiles),
                key=lambda node: (position[node], str(node)),
            )
        )

    # -- the guarded profile move (ADR-0024 slice 3, in the baseline) ---------------------

    def _apply_profile_repair_move(self, move: ProfileRepairMove) -> PersonProfile:
        """Refuse and write exactly what ``identity_repair_profile_move()`` refuses and writes.

        The in-memory store diverging silently from Postgres on a profile rail is a recorded
        failure mode of this issue (#298), so the order of refusals here mirrors the baseline's:
        a successor is never rebound, the cadence is written only for a profile this call
        created, and a replay compares the *claim* rather than the operator, reason or
        timestamp — a retry after a lost connection legitimately carries a later clock.
        """

        self._profile_state()
        with self._source_chassis_lock:
            existing = self.profile_for_person(move.destination_household_id, move.person_id)
            instantiated = False
            if existing is not None:
                if existing.profile_id != move.successor_profile_id:
                    raise ValueError(
                        "identity repair successor must be the profile the destination "
                        "person already holds"
                    )
                successor = existing
            else:
                successor = self.instantiate_profile(
                    PersonProfile(
                        profile_id=move.successor_profile_id,
                        household_id=move.destination_household_id,
                        person_id=move.person_id,
                        display_name=move.display_name,
                        instantiation_basis=ProfileInstantiationBasis.operator,
                        instantiation_source_ref=move.disposition_ref,
                        instantiated_by_human=move.operator,
                        instantiated_at=move.repaired_at,
                    )
                )
                instantiated = True
            if instantiated and move.research_posture is not None:
                successor = self.record_profile_research_posture(
                    str(successor.profile_id),
                    move.research_posture,
                    attempted_at=move.last_research_attempt_at,
                    next_refresh_due_at=move.next_refresh_due_at,
                )
            if move.superseded_profile_id is not None:
                if str(move.superseded_profile_id) not in self.person_profiles:
                    raise ValueError("unknown superseded person profile")
                link = self.supersession_for(move.superseded_profile_id)
                if link is not None:
                    if link.successor_profile_id != move.successor_profile_id:
                        raise ProfileImmutable("a person profile can be superseded only once")
                else:
                    self.supersede_profile(
                        ProfileSupersession(
                            superseded_profile_id=move.superseded_profile_id,
                            successor_profile_id=move.successor_profile_id,
                            repair_kind=move.repair_kind,
                            operator=move.operator,
                            reason=move.reason,
                            disposition_ref=move.disposition_ref,
                            repaired_at=move.repaired_at,
                        )
                    )
            return successor

    def _restore_successor_slots(
        self,
        source_slots: tuple[Slot, ...] | list[Slot],
        *,
        household: HouseholdId,
        person: PersonId,
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Re-resolve moved facts through the ordinary guarded profile-slot path."""

        targets = {
            slot.slot_name: slot for slot in self.effective_slots_for_profile(household, person)
        }
        restored: list[str] = []
        conflicts: list[str] = []
        for source in sorted(source_slots, key=lambda slot: slot.slot_name):
            if source.fact_ref is None or source.resolved_by is None:
                continue
            target = targets.get(source.slot_name)
            if target is not None and target.state is not SlotState.UNKNOWN:
                if target.state is source.state and target.fact_ref == source.fact_ref:
                    continue
                conflicts.append(source.slot_name)
                continue
            if source.resolved_by is ResolvedBy.research and source.state is SlotState.ABSENT:
                conflicts.append(source.slot_name)
                continue
            try:
                self.resolve_profile_slot(
                    SlotRef(
                        household_id=household,
                        person_id=person,
                        slot_name=source.slot_name,
                    ),
                    source.state,
                    source.fact_ref,
                    source.resolved_by,
                )
            except MonotonicSlotViolation:
                conflicts.append(source.slot_name)
            else:
                restored.append(source.slot_name)
        return tuple(restored), tuple(conflicts)

    def _reproject_repaired_household(
        self, household: HouseholdId, *, computed_at: datetime
    ) -> bool:
        """Append this household's next projection version, or say it has no profiles.

        A superseded profile contributes nothing: its frozen rows are untouched, but the
        evidence that resolved them has left and a receipt describes the household now. See
        ``PostgresStore._reproject_repaired_household`` for the full argument.
        """

        profiles = self.profiles_for_household(household)
        if not profiles:
            return False
        inputs = tuple(
            ProfileProjectionInput(
                profile=profile,
                slots=tuple(self.effective_slots_for_profile(household, profile.person_id)),
            )
            for profile in profiles
        )
        self.append_household_projection(
            project_household(household, inputs), computed_at=computed_at
        )
        return True

    def _reproject_repaired_households(
        self, *households: HouseholdId, computed_at: datetime
    ) -> tuple[str, ...]:
        return tuple(
            household
            for household in sorted({str(item) for item in households})
            if self._reproject_repaired_household(HouseholdId(household), computed_at=computed_at)
        )

    def _refuse_resolution_against_a_superseded_profile(
        self, household: HouseholdId, person: PersonId
    ) -> None:
        """ADR-0024 §2: a superseded profile's slots are frozen as of supersession."""

        profile = self.profile_for_person(household, person)
        if profile is None:
            return
        if self.supersession_for(profile.profile_id) is not None:
            raise SlotNotApplicable("a superseded person profile admits no new slot resolution")

    def slots_for_profile(self, household: HouseholdId, person: PersonId) -> list[Slot]:
        """Return frozen base rows; current-state readers use the effective read below."""

        self._profile_state()
        if self.profile_for_person(household, person) is None:
            return []
        return [
            self.profile_slots[ref]
            for ref in sorted(
                self.profile_slots,
                key=lambda value: value.slot_name,
            )
            if ref.household_id == household and ref.person_id == person
        ]

    def effective_slots_for_profile(self, household: HouseholdId, person: PersonId) -> list[Slot]:
        """Return base profile slots overlaid by their latest identity repair assignment."""

        self._profile_state()
        profile = self.profile_for_person(household, person)
        if profile is None:
            return []
        rows = [
            self.profile_slot_assignments.get(ref, self.profile_slots[ref])
            for ref in sorted(self.profile_slots, key=lambda value: value.slot_name)
            if ref.household_id == household and ref.person_id == person
        ]
        return list(
            live_projection_slots(
                rows,
                superseded=self.supersession_for(profile.profile_id) is not None,
            )
        )

    def _effective_slots_for(self, household: HouseholdId) -> list[Slot]:
        """Keep the legacy household reader as the identity/projection surface.

        Existing callers still ask a household for slots. Once profiles exist, returning
        the old unowned fixture map would hide their real state and let a second person
        overwrite the first merely by insertion order. Project explicit profile slots
        instead; before a profile is admitted, defer exactly to the pre-#283 reader.
        """

        profiles = self.profiles_for_household(household)
        if not profiles:
            return super()._effective_slots_for(household)
        inputs = tuple(
            ProfileProjectionInput(
                profile=profile,
                slots=tuple(self.effective_slots_for_profile(household, profile.person_id)),
            )
            for profile in profiles
        )
        projection = project_household(household, inputs)
        projected = {
            slot.slot_name: slot for slot in projected_slots_to_legacy_rows(projection, inputs)
        }
        # The old memory reader preserved inventory insertion order. Keep that one-profile
        # byte shape while still appending any non-inventory legacy/test slot deterministically.
        ordered_names = [spec.slot_name for spec in self.inventory]
        ordered_names.extend(sorted(set(projected) - set(ordered_names)))
        return [projected[name] for name in ordered_names if name in projected]

    def resolve_profile_slot(
        self,
        ref: SlotRef,
        state: SlotState,
        fact_ref: FactId | None,
        resolved_by: ResolvedBy,
    ) -> None:
        self._profile_state()
        if resolved_by is ResolvedBy.research and state is SlotState.ABSENT:
            raise ResearchAbsentForbidden("research can never establish absence")
        self._refuse_resolution_against_a_superseded_profile(ref.household_id, ref.person_id)
        with self._source_chassis_lock:
            base = self.profile_slots.get(ref)
            if base is None or self.profile_for_person(ref.household_id, ref.person_id) is None:
                raise SlotNotApplicable("person-addressed slot does not exist")
            current = self.profile_slot_assignments.get(ref, base)
            if not base.applicable:
                raise SlotNotApplicable("person-addressed slot is not applicable")
            _assert_fact_belongs_to_profile(self, ref, fact_ref)
            if current.state is not SlotState.UNKNOWN and current.state is not state:
                raise MonotonicSlotViolation("person-addressed slot transitions are monotone")
            resolving = current.state is SlotState.UNKNOWN
            resolved = base.model_copy(
                update={
                    "state": state,
                    "fact_ref": fact_ref if resolving else current.fact_ref,
                    "resolved_by": resolved_by if resolving else current.resolved_by,
                    "research_contributed": current.research_contributed
                    or resolved_by is ResolvedBy.research,
                    "as_of": _now(),
                }
            )
            self.profile_slots[ref] = resolved
            if ref in self.profile_slot_assignments:
                # Repair assignments are append-only in Postgres. The memory mirror keeps
                # only their latest value, so a later valid resolution replaces the repair
                # clear here while the base slot remains available through ``slots_for_profile``.
                self.profile_slot_assignments[ref] = resolved
            self._record_audit(
                resolved_by.value,
                "resolve",
                "person_slot",
                f"{ref.household_id}:{ref.person_id}:{ref.slot_name}",
            )

    def correct_profile_slot(self, ref: SlotRef, *, reason: str) -> None:
        self._profile_state()
        if not reason.strip():
            raise ValueError("person-addressed slot correction requires a reason")
        self._refuse_resolution_against_a_superseded_profile(ref.household_id, ref.person_id)
        with self._source_chassis_lock:
            base = self.profile_slots.get(ref)
            if base is None:
                raise SlotNotApplicable("person-addressed slot does not exist")
            current = self.profile_slot_assignments.get(ref, base)
            if current.fact_ref is not None and current.fact_ref in self.facts:
                fact = self.facts[current.fact_ref]
                effective_owner = getattr(self, "fact_assignments", {}).get(
                    current.fact_ref, (fact.person_id, fact.household_id)
                )
                if effective_owner == (ref.person_id, ref.household_id) and fact.valid_to is None:
                    self.facts[current.fact_ref] = fact.model_copy(update={"valid_to": _now()})
            corrected = base.model_copy(
                update={
                    "state": SlotState.UNKNOWN,
                    "fact_ref": None,
                    "resolved_by": None,
                    "as_of": _now(),
                }
            )
            self.profile_slots[ref] = corrected
            if ref in self.profile_slot_assignments:
                self.profile_slot_assignments[ref] = corrected
            self._record_audit(
                "store",
                f"correct:{reason.strip()}",
                "person_slot",
                f"{ref.household_id}:{ref.person_id}:{ref.slot_name}",
            )

    def append_household_projection(
        self, projection: HouseholdProjection, *, computed_at: datetime
    ) -> HouseholdProjectionReceipt:
        self._profile_state()
        profiles = self.profiles_for_household(projection.household_id)
        profile_people = {profile.person_id for profile in profiles}
        if {item.person_id for item in projection.profiles} != profile_people:
            raise ValueError("a projection must account for exactly the household's profiles")
        if any(
            slot.contributing_person_id not in profile_people for slot in projection.projected_slots
        ):
            raise ValueError("a projected slot must name a profile in its household")
        with self._source_chassis_lock:
            rows = self._household_projection_receipts.setdefault(projection.household_id, [])
            version = len(rows) + 1
            checksum = hashlib.sha256(
                canonical_json(projection.model_dump(mode="json")).encode("utf-8")
            ).hexdigest()
            receipt = HouseholdProjectionReceipt(
                household_id=projection.household_id,
                projection_version=version,
                computed_at=computed_at,
                checksum=checksum,
                projection=projection,
            )
            rows.append(receipt)
            self._record_audit(
                "scoring", "append", "household_projection", f"{projection.household_id}:{version}"
            )
            return receipt

    def latest_household_projection(
        self, household: HouseholdId
    ) -> HouseholdProjectionReceipt | None:
        self._profile_state()
        rows = self._household_projection_receipts.get(household, [])
        return rows[-1] if rows else None

    def household_projection(
        self, household: HouseholdId, projection_version: int
    ) -> HouseholdProjectionReceipt | None:
        self._profile_state()
        rows = self._household_projection_receipts.get(household, [])
        return next((row for row in rows if row.projection_version == projection_version), None)

    def append_research_anchor(self, anchor: ResearchAnchor) -> ResearchAnchor:
        self._profile_state()
        with self._source_chassis_lock:
            profile = self.person_profiles.get(str(anchor.profile_id))
            if profile is None:
                raise ValueError(f"profile {anchor.profile_id} does not exist")
            if str(profile.household_id) != str(anchor.household_id) or str(
                profile.person_id
            ) != str(anchor.person_id):
                raise ValueError(
                    f"anchor owner triple ({anchor.profile_id}, {anchor.household_id}, {anchor.person_id}) "
                    f"does not match profile owner triple ({anchor.profile_id}, {profile.household_id}, {profile.person_id})"
                )
            if anchor.supersedes_anchor_id is not None:
                superseded = self.profile_research_anchors.get(anchor.supersedes_anchor_id)
                if superseded is None:
                    raise ValueError(
                        f"superseded anchor {anchor.supersedes_anchor_id} does not exist"
                    )
                if (
                    superseded.profile_id != anchor.profile_id
                    or superseded.anchor_class != anchor.anchor_class
                ):
                    raise ValueError(
                        "a research anchor may supersede only an anchor of the same profile and class"
                    )

            for existing in self.profile_research_anchors.values():
                if (
                    existing.profile_id == anchor.profile_id
                    and existing.anchor_class == anchor.anchor_class
                    and existing.anchor_value_norm == anchor.anchor_value_norm
                    and existing.origin_ref == anchor.origin_ref
                ):
                    if existing.model_dump(exclude={"recorded_at"}) != anchor.model_dump(
                        exclude={"recorded_at"}
                    ):
                        raise ValueError(
                            "an idempotent research anchor retry must match the stored content"
                        )
                    return existing

            if anchor.supersedes_anchor_id is not None and any(
                existing.supersedes_anchor_id == anchor.supersedes_anchor_id
                for existing in self.profile_research_anchors.values()
            ):
                raise ValueError(
                    f"research anchor {anchor.supersedes_anchor_id} already has a successor"
                )

            self.profile_research_anchors[anchor.anchor_id] = anchor
            self._record_audit("store", "append", "profile_research_anchor", anchor.anchor_id)
            return anchor

    def research_anchors_for_profile(self, profile_id: ProfileId) -> tuple[ResearchAnchor, ...]:
        self._profile_state()
        with self._source_chassis_lock:
            matching = [
                a
                for a in self.profile_research_anchors.values()
                if str(a.profile_id) == str(profile_id)
            ]
            matching.sort(key=lambda a: (a.recorded_at, a.anchor_id))
            return tuple(matching)

    def parked_profiles(
        self,
        *,
        posture: ProfileResearchPosture,
        with_new_anchor_since_last_attempt: bool = False,
    ) -> tuple[PersonProfile, ...]:
        self._profile_state()
        with self._source_chassis_lock:
            superseded_ids = set(self.profile_supersessions.keys())
            candidates = [
                p
                for p in self.person_profiles.values()
                if p.research_posture == posture and str(p.profile_id) not in superseded_ids
            ]
            candidates.sort(key=lambda p: str(p.profile_id))
            if not with_new_anchor_since_last_attempt:
                return tuple(candidates)

            matching: list[PersonProfile] = []
            for profile in candidates:
                anchors = self.research_anchors_for_profile(profile.profile_id)
                effective = effective_anchors(anchors)
                if not effective:
                    continue
                if profile.last_research_attempt_at is None or any(
                    a.recorded_at > profile.last_research_attempt_at for a in effective.values()
                ):
                    matching.append(profile)
            return tuple(matching)


def _immutable_profile_fields(profile: PersonProfile) -> tuple[object, ...]:
    return (
        profile.profile_id,
        profile.household_id,
        profile.person_id,
        profile.display_name,
        profile.instantiation_basis,
        profile.instantiation_source_ref,
        profile.instantiated_by_human,
        profile.instantiated_at,
        profile.is_origin_profile,
    )


def _same_profile_origin(existing: PersonProfile, incoming: PersonProfile) -> bool:
    """Idempotently accept a first-gate retry after store-owned origin promotion.

    ``is_origin_profile`` is not an operator assertion; it is the deterministic marker
    assigned when the first admitted profile is persisted.  All provenance-bearing fields
    remain byte-for-byte immutable.
    """

    if incoming.is_origin_profile and not existing.is_origin_profile:
        return False
    return _immutable_profile_fields(existing) == _immutable_profile_fields(
        incoming.model_copy(update={"is_origin_profile": existing.is_origin_profile})
    )


def _assert_fact_belongs_to_profile(
    store: ProfilesRepo, ref: SlotRef, fact_ref: FactId | None
) -> None:
    if fact_ref is None:
        return
    fact = store.facts.get(fact_ref)
    if fact is None:
        raise ValueError("slot fact reference must exist")
    fact_person, fact_household = getattr(store, "fact_assignments", {}).get(
        fact_ref, (fact.person_id, fact.household_id)
    )
    if fact_household != ref.household_id:
        raise ValueError("a fact from another household cannot resolve this profile slot")
    if fact_person == ref.person_id:
        return
    named = fact.body.get("joint_instrument_person_ids")
    if (
        (fact_person is None or str(fact_person).startswith("unprofiled-origin-"))
        and isinstance(named, list)
        and str(ref.person_id) in named
    ):
        return
    raise ValueError("one profile's evidence cannot resolve another profile's slot")


__all__ = ["ProfilesRepo"]
