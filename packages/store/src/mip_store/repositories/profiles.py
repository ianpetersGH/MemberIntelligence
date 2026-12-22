"""Person-profile and household-projection repository (ADR-0023)."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from typing import TYPE_CHECKING, cast

from psycopg.types.json import Jsonb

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
    ProfileResearchPosture,
    ProfileSupersession,
    SlotRef,
    live_projection_slots,
)
from mip_contracts.research_anchor import (
    AnchorClass,
    AnchorOrigin,
    ResearchAnchor,
    effective_anchors,
)
from mip_contracts.source_chassis import canonical_json

from ._base import _effective_slot_from_row, _slot_from_row

if TYPE_CHECKING:
    from ._base import _PostgresBase
else:
    _PostgresBase = object


def _profile_from_row(row: dict[str, object]) -> PersonProfile:
    return PersonProfile(
        profile_id=ProfileId(str(row["profile_id"])),
        household_id=HouseholdId(str(row["household_id"])),
        person_id=PersonId(str(row["person_id"])),
        display_name=str(row["display_name"]),
        instantiation_basis=ProfileInstantiationBasis(str(row["instantiation_basis"])),
        instantiation_source_ref=(
            str(row["instantiation_source_ref"])
            if row.get("instantiation_source_ref") is not None
            else None
        ),
        instantiated_by_human=(
            str(row["instantiated_by_human"])
            if row.get("instantiated_by_human") is not None
            else None
        ),
        instantiated_at=cast(datetime, row["instantiated_at"]),
        research_posture=ProfileResearchPosture(str(row["research_posture"])),
        last_research_attempt_at=cast(datetime | None, row.get("last_research_attempt_at")),
        next_refresh_due_at=cast(datetime | None, row.get("next_refresh_due_at")),
        is_origin_profile=bool(row["is_origin_profile"]),
    )


def _assert_fact_belongs_to_profile(
    repo: _PostgresBase, ref: SlotRef, fact_ref: FactId | None
) -> None:
    """Fail before SQL when a person-scoped slot cites another profile's fact.

    The database trigger remains the authoritative raw-SQL boundary.  This mirrors the
    in-memory repository's public API behavior, though, so callers receive the same
    ordinary ``ValueError`` regardless of backing store and do not need to translate a
    database exception for a locally decidable contract violation.
    """

    if fact_ref is None:
        return
    fact = repo._fetchone(
        """SELECT COALESCE(assignment.household_id, f.household_id) AS household_id,
                   COALESCE(assignment.person_id, f.person_id) AS person_id,
                   f.body
              FROM fact AS f
         LEFT JOIN LATERAL (
             SELECT person_id, household_id
               FROM identity_fact_assignment AS source_assignment
              WHERE source_assignment.fact_id = f.fact_id
              ORDER BY source_assignment.assignment_seq DESC LIMIT 1
         ) AS assignment ON TRUE
             WHERE f.fact_id=%s""",
        (fact_ref,),
    )
    if fact is None:
        raise ValueError("slot fact reference must exist")
    if str(fact["household_id"]) != str(ref.household_id):
        raise ValueError("a fact from another household cannot resolve this profile slot")
    if str(fact["person_id"]) == str(ref.person_id):
        return
    body = fact["body"]
    named_people = body.get("joint_instrument_person_ids") if isinstance(body, Mapping) else None
    if (
        (fact["person_id"] is None or str(fact["person_id"]).startswith("unprofiled-origin-"))
        and isinstance(named_people, list)
        and str(ref.person_id) in {str(person) for person in named_people}
    ):
        return
    raise ValueError("one profile's evidence cannot resolve another profile's slot")


class ProfilesRepo(_PostgresBase):
    """The narrow SQL-backed implementation of the profile store protocols."""

    def instantiate_profile(self, profile: PersonProfile) -> PersonProfile:
        if not profile.is_runtime_instantiated:
            raise ProfileImmutable("legacy_single_subject exists only for migration backfill")
        existing = self._fetchone(
            "SELECT * FROM person_profile WHERE profile_id=%s", (profile.profile_id,)
        )
        if existing is not None:
            loaded = _profile_from_row(existing)
            # The guarded function assigns the first gate-admitted profile as the
            # household's structural origin.  A retry carries the pure gate's ``False``
            # default, so compare every provenance field while accepting that one
            # store-owned promotion.
            if (profile.is_origin_profile and not loaded.is_origin_profile) or loaded.model_copy(
                update={"is_origin_profile": profile.is_origin_profile}
            ) != profile:
                raise ProfileImmutable(
                    "a profile id cannot be rebound to different instantiation facts"
                )
            return loaded
        with self._write("profile:instantiate"):
            row = self._fetchone(
                """SELECT person_profile_instantiate(%s,%s,%s,%s,%s,%s,%s,%s,%s) AS profile""",
                (
                    profile.profile_id,
                    profile.household_id,
                    profile.person_id,
                    profile.display_name,
                    profile.instantiation_basis.value,
                    profile.instantiation_source_ref,
                    profile.instantiated_by_human,
                    profile.instantiated_at,
                    profile.is_origin_profile,
                ),
            )
        assert row is not None
        return PersonProfile.model_validate(row["profile"])

    def profiles_for_household(self, household: HouseholdId) -> tuple[PersonProfile, ...]:
        rows = self._fetchall(
            """SELECT * FROM person_profile WHERE household_id=%s
               ORDER BY is_origin_profile DESC, person_id""",
            (household,),
        )
        return tuple(_profile_from_row(row) for row in rows)

    def profile(self, profile_id: ProfileId) -> PersonProfile | None:
        row = self._fetchone("SELECT * FROM person_profile WHERE profile_id=%s", (str(profile_id),))
        return _profile_from_row(row) if row is not None else None

    def profile_for_person(self, household: HouseholdId, person: PersonId) -> PersonProfile | None:
        row = self._fetchone(
            "SELECT * FROM person_profile WHERE household_id=%s AND person_id=%s",
            (household, person),
        )
        return _profile_from_row(row) if row is not None else None

    def _origin_profile_for(self, household: HouseholdId) -> PersonProfile | None:
        row = self._fetchone(
            "SELECT * FROM person_profile WHERE household_id=%s AND is_origin_profile ORDER BY person_id",
            (household,),
        )
        return _profile_from_row(row) if row is not None else None

    def record_profile_research_posture(
        self,
        profile_id: str,
        posture: ProfileResearchPosture,
        *,
        attempted_at: datetime | None = None,
        next_refresh_due_at: datetime | None = None,
    ) -> PersonProfile:
        with self._write("research:profile-posture"):
            row = self._fetchone(
                "SELECT person_profile_record_posture(%s,%s,%s,%s) AS profile",
                (profile_id, posture.value, attempted_at, next_refresh_due_at),
            )
        if row is None:
            raise ValueError("unknown person profile")
        return PersonProfile.model_validate(row["profile"])

    # -- append-only profile lineage (ADR-0024 §1, issue #295 slice 2) --------------------

    def supersede_profile(self, record: ProfileSupersession) -> ProfileSupersession:
        """Append one lineage link through the guarded function, or replay it.

        The pre-checks below are the ``instantiate_profile`` idiom: the SQL function is the
        authoritative boundary and refuses each of them again for raw SQL, but a caller gets
        the same typed error whichever store backs them rather than an untranslated
        ``psycopg`` exception for a locally decidable contract violation.

        **This method runs as the schema owner only, and deliberately so.** The runtime
        principal has no ``EXECUTE`` on ``person_profile_supersede`` — the baseline withholds
        it, a question that was reviewed twice and kept withheld — so calling this as
        ``operator`` raises ``InsufficientPrivilege``. Identity repair does not need it:
        ``identity_repair_profile_move()`` reaches the lineage writer from inside itself, as
        the definer. A grant would be a door around the web-only disposition rail the baseline
        installs, which this older function predates and does not carry, and a lineage
        row is permanent and at-most-once. **A future production caller needs the grant, the
        Phase 8.10 allow-list admission, and an answer to the rail it skips — all three.**
        """

        existing = self.supersession_for(record.superseded_profile_id)
        if existing is not None:
            # Replay is idempotence, not compensation (ADR-0024 §4).
            if existing != record:
                raise ProfileImmutable("a person profile can be superseded only once")
            return existing
        for profile_id in (record.superseded_profile_id, record.successor_profile_id):
            if (
                self._fetchone(
                    "SELECT profile_id FROM person_profile WHERE profile_id=%s", (profile_id,)
                )
                is None
            ):
                raise ValueError("a profile supersession must reference instantiated profiles")
        if record.superseded_profile_id in self._forward_chain(record.successor_profile_id):
            raise ValueError("person profile lineage cannot form a cycle")
        with self._write("profile:supersede"):
            row = self._fetchone(
                "SELECT person_profile_supersede(%s,%s,%s,%s,%s,%s,%s) AS supersession",
                (
                    record.superseded_profile_id,
                    record.successor_profile_id,
                    record.repair_kind.value,
                    record.operator,
                    record.reason,
                    record.disposition_ref,
                    record.repaired_at,
                ),
            )
        assert row is not None
        return ProfileSupersession.model_validate(row["supersession"])

    def supersession_for(self, profile_id: ProfileId) -> ProfileSupersession | None:
        row = self._fetchone(
            "SELECT * FROM person_profile_supersession WHERE superseded_profile_id=%s",
            (profile_id,),
        )
        return ProfileSupersession.model_validate(row) if row is not None else None

    def supersessions_for_household(
        self, household: HouseholdId
    ) -> tuple[ProfileSupersession, ...]:
        """Every lineage row retiring a profile of this household (issue #295 slice 5).

        One join instead of one ``supersession_for`` per profile, because every consumer of
        this — due-selection, the bench ladder, the per-profile history read — already holds
        the household's profile set and needs the answer for all of it at once.

        Deliberately not recursive.  "Is this profile still a live research subject" is a
        question about the single edge leaving it, so this read has no bound to hit and no
        truncation to hide; the whole-chain walk is :meth:`profile_lineage`.
        """

        rows = self._fetchall(
            """
            SELECT lineage.*
              FROM person_profile_supersession AS lineage
              JOIN person_profile AS superseded
                ON superseded.profile_id = lineage.superseded_profile_id
             WHERE superseded.household_id = %s
             ORDER BY lineage.superseded_profile_id
            """,
            (household,),
        )
        return tuple(ProfileSupersession.model_validate(row) for row in rows)

    #: A lineage is operator-authored and a handful of hops deep at most.  The bound is not
    #: a business rule; it is the thing that makes a lineage *read* terminate on its own,
    #: without depending on an argument about which shapes the write guard has excluded.
    #:
    #: **Reaching it makes the** ``profile_lineage`` **read raise** (issue #295 slice 5).
    #: The lineage reviewer measured a 90-hop chain returning 65 of 91 with no signal and named
    #: the downstream cost as slice 5's: cadence reading a truncated walk sees a live
    #: successor as never-researched, which is the exact bug the slice exists to prevent.
    #: Sixty-four chained supersessions of one lineage is unreachable in an operator-attended
    #: lifetime — each hop is one `mip identity` run with a named operator and a written
    #: disposition — so the branch that fires is far likelier to be a cycle or a runaway than
    #: a long history, and this repository's posture for "I cannot see the whole answer" is to
    #: refuse it.
    #:
    #: **The write path is deliberately untouched.**  ``person_profile_supersede()``'s own
    #: cycle check is unbounded and is the authority; see ``_forward_chain``.
    _LINEAGE_MAX_DISTANCE = 64

    def _refuse_a_truncated_walk(self, depths: Iterable[object]) -> None:
        """Refuse when the walk stopped at the bound rather than at the end of the graph.

        The signal has to be the **deepest** row each profile produced, not its nearest.  The
        recursive CTEs deduplicate on ``(profile_id, distance)``, so a node reached by a
        loop keeps reappearing at ever greater distances while its *minimum* stays small: a
        nearest-distance test would read a runaway as a three-hop chain.  In every shape the
        write guard permits the two are identical — the backward walk is a tree and the
        forward walk is linear, so each profile has exactly one distance — which is what
        keeps this identical to the in-memory walk's first-visit distances.
        """

        if any(abs(cast(int, depth)) >= self._LINEAGE_MAX_DISTANCE for depth in depths):
            raise ValueError(
                "person profile lineage is deeper than the walk bound; "
                "refusing to answer from a truncated chain"
            )

    def _forward_chain(self, profile_id: ProfileId) -> tuple[ProfileId, ...]:
        """Every profile reachable going forward from this one, including itself.

        **Truncates rather than raising, deliberately, unlike :meth:`profile_lineage`.**
        This is the write path: ``supersede_profile`` calls it to refuse a cycle before
        handing the write to ``person_profile_supersede()``, and that SQL function — which
        the baseline installs and a merged migration cannot be edited — is the authority.  Its
        own cycle check is a ``WITH RECURSIVE ... UNION`` with **no bound at all**: it walks
        the whole forward chain however deep and terminates on a cycle by deduplication.

        So there is no "the walk proved nothing" problem to fix here, and raising at a bound
        the authority does not have would refuse writes the authority accepts.  Worse, it
        would refuse them *asymmetrically*: ``identity_repair_profile_move()`` reaches the
        lineage writer from inside SQL as the definer and never passes through this method,
        while the in-memory store's repair does call it — so a deep repair would be refused by
        the fake and accepted by Postgres.  That is the #298 shape exactly, and the conformance
        suite would not see it, because it drives ``supersede_profile`` rather than a repair.

        Issue #295 slice 5's refuse-at-the-bound ruling is therefore scoped to the *read*.
        """

        rows = self._fetchall(
            """
            WITH RECURSIVE forward(profile_id, distance) AS (
                SELECT %s::TEXT, 0
                UNION
                SELECT lineage.successor_profile_id, forward.distance + 1
                  FROM person_profile_supersession AS lineage
                  JOIN forward ON forward.profile_id = lineage.superseded_profile_id
                 WHERE forward.distance < %s
            )
            SELECT DISTINCT forward.profile_id FROM forward
            """,
            (profile_id, self._LINEAGE_MAX_DISTANCE),
        )
        return tuple(ProfileId(str(row["profile_id"])) for row in rows)

    def profile_lineage(self, profile_id: ProfileId) -> tuple[ProfileId, ...]:
        """The ancestors reachable from this profile, plus its forward chain, oldest first.

        Not a flat chain: `successor_profile_id` is deliberately not unique, because
        `person_profile_person_once` makes "the successor is the surviving profile" the only
        shape a merge into an already-profiled member can take, and a second duplicate merged
        into the same member converges on it.  So a profile may have several predecessors and
        the backward half of this read is a tree.  The forward half stays linear: the primary
        key gives every profile at most one successor.

        Siblings are deliberately absent.  Walking from ``A`` in ``A -> C <- B`` returns
        ``(A, C)``, not ``B``: ``B`` is neither an ancestor of ``A`` nor reachable from it,
        and claiming otherwise would make "this person's history" mean "everyone who ever
        converged on the same member".  Walking from ``C`` returns ``(A, B, C)``.

        Ordering is by signed distance from the queried profile — ancestors first, deepest
        first, ties broken by profile id — so the one-predecessor case reads exactly as the
        old oldest-to-newest chain did.  Both walks are `UNION`-deduplicated and explicitly
        bounded, so a cycle that somehow reached the table terminates rather than hanging —
        and then *raises*, because a partial lineage answered as if it were whole is what
        makes a live successor read as never-researched (see ``_LINEAGE_MAX_DISTANCE``).
        """

        rows = self._fetchall(
            """
            WITH RECURSIVE ancestry(profile_id, distance) AS (
                SELECT %s::TEXT, 0
                UNION
                SELECT lineage.superseded_profile_id, ancestry.distance + 1
                  FROM person_profile_supersession AS lineage
                  JOIN ancestry ON ancestry.profile_id = lineage.successor_profile_id
                 WHERE ancestry.distance < %s
            ), descent(profile_id, distance) AS (
                SELECT %s::TEXT, 0
                UNION
                SELECT lineage.successor_profile_id, descent.distance + 1
                  FROM person_profile_supersession AS lineage
                  JOIN descent ON descent.profile_id = lineage.superseded_profile_id
                 WHERE descent.distance < %s
            ), walked(profile_id, position) AS (
                SELECT ancestry.profile_id, -ancestry.distance FROM ancestry
                UNION ALL
                SELECT descent.profile_id, descent.distance FROM descent
            )
            SELECT walked.profile_id,
                   min(walked.position) AS position,
                   max(abs(walked.position)) AS deepest
              FROM walked
              JOIN person_profile AS profile ON profile.profile_id = walked.profile_id
             GROUP BY walked.profile_id
             ORDER BY position, walked.profile_id
            """,
            (
                profile_id,
                self._LINEAGE_MAX_DISTANCE,
                profile_id,
                self._LINEAGE_MAX_DISTANCE,
            ),
        )
        self._refuse_a_truncated_walk(row["deepest"] for row in rows)
        return tuple(ProfileId(str(row["profile_id"])) for row in rows)

    def _refuse_resolution_against_a_superseded_profile(
        self, household: HouseholdId, person: PersonId
    ) -> None:
        """ADR-0024 §2: a superseded profile's slots are frozen as of supersession.

        The baseline's ``slot_superseded_profile_frozen()`` trigger is the authoritative
        boundary and refuses the same write for raw SQL.  This is the same rule at the API,
        so a caller gets a locally decidable contract error rather than a translated
        database exception — the ``instantiate_profile`` idiom.
        """

        profile = self.profile_for_person(household, person)
        if profile is None:
            return
        if self.supersession_for(profile.profile_id) is not None:
            raise SlotNotApplicable("a superseded person profile admits no new slot resolution")

    def slots_for_profile(self, household: HouseholdId, person: PersonId) -> list[Slot]:
        """Return frozen base rows; current-state readers use the effective read below."""

        if self.profile_for_person(household, person) is None:
            return []
        return [
            _slot_from_row(row)
            for row in self._fetchall(
                """SELECT * FROM slot WHERE household_id=%s AND person_id=%s
                   ORDER BY slot_name""",
                (household, person),
            )
        ]

    def effective_slots_for_profile(self, household: HouseholdId, person: PersonId) -> list[Slot]:
        """Return base profile slots overlaid by their latest identity repair assignment."""

        profile = self.profile_for_person(household, person)
        if profile is None:
            return []
        rows = self._fetchall(
            """SELECT s.*, assignment.state AS assignment_state,
                       assignment.fact_ref AS assignment_fact_ref,
                       assignment.resolved_by AS assignment_resolved_by,
                       assignment.research_contributed AS assignment_research_contributed,
                       assignment.as_of AS assignment_as_of
                  FROM slot AS s
             LEFT JOIN LATERAL (
                 SELECT state, fact_ref, resolved_by, research_contributed, as_of
                   FROM identity_slot_assignment AS source_assignment
                  WHERE source_assignment.household_id = s.household_id
                    AND source_assignment.person_id = s.person_id
                    AND source_assignment.slot_name = s.slot_name
                  ORDER BY source_assignment.assignment_seq DESC LIMIT 1
             ) AS assignment ON TRUE
                 WHERE s.household_id = %s AND s.person_id = %s
                 ORDER BY s.slot_name""",
            (household, person),
        )
        return list(
            live_projection_slots(
                [_effective_slot_from_row(row) for row in rows],
                superseded=self.supersession_for(profile.profile_id) is not None,
            )
        )

    def resolve_profile_slot(
        self,
        ref: SlotRef,
        state: SlotState,
        fact_ref: FactId | None,
        resolved_by: ResolvedBy,
    ) -> None:
        if resolved_by is ResolvedBy.research and state is SlotState.ABSENT:
            raise ResearchAbsentForbidden("research can never establish absence")
        self._refuse_resolution_against_a_superseded_profile(ref.household_id, ref.person_id)
        current = self._fetchone(
            """SELECT s.*, assignment.assignment_seq,
                       assignment.operation AS assignment_operation,
                       assignment.state AS assignment_state,
                       assignment.fact_ref AS assignment_fact_ref,
                       assignment.resolved_by AS assignment_resolved_by,
                       assignment.research_contributed AS assignment_research_contributed,
                       assignment.as_of AS assignment_as_of
                  FROM slot AS s
             LEFT JOIN LATERAL (
                 SELECT assignment_seq, operation, state, fact_ref, resolved_by,
                        research_contributed, as_of
                   FROM identity_slot_assignment AS source_assignment
                  WHERE source_assignment.household_id = s.household_id
                    AND source_assignment.person_id = s.person_id
                    AND source_assignment.slot_name = s.slot_name
                  ORDER BY source_assignment.assignment_seq DESC LIMIT 1
             ) AS assignment ON TRUE
                 WHERE s.household_id=%s AND s.person_id=%s AND s.slot_name=%s""",
            (ref.household_id, ref.person_id, ref.slot_name),
        )
        if current is None:
            raise SlotNotApplicable("person-addressed slot does not exist")
        if not current["applicable"]:
            raise SlotNotApplicable("person-addressed slot is not applicable")
        _assert_fact_belongs_to_profile(self, ref, fact_ref)
        effective_current = _effective_slot_from_row(current)
        existing_state = effective_current.state
        if existing_state is not SlotState.UNKNOWN and existing_state is not state:
            raise MonotonicSlotViolation("person-addressed slot transitions are monotone")
        resolving = existing_state is SlotState.UNKNOWN
        with self._write(resolved_by.value):
            if resolving:
                self._conn.execute(
                    """
                    UPDATE slot
                       SET state=%s::slot_state,
                           fact_ref=%s,
                           resolved_by=%s::resolved_by,
                           research_contributed=research_contributed OR %s,
                           as_of=now()
                     WHERE household_id=%s AND person_id=%s AND slot_name=%s
                    """,
                    (
                        state.value,
                        fact_ref,
                        resolved_by.value,
                        resolved_by is ResolvedBy.research,
                        ref.household_id,
                        ref.person_id,
                        ref.slot_name,
                    ),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE slot
                       SET research_contributed=research_contributed OR %s,
                           as_of=now()
                     WHERE household_id=%s AND person_id=%s AND slot_name=%s
                    """,
                    (
                        resolved_by is ResolvedBy.research,
                        ref.household_id,
                        ref.person_id,
                        ref.slot_name,
                    ),
                )
            if current["assignment_seq"] is not None:
                effective_fact_ref = fact_ref if resolving else effective_current.fact_ref
                effective_resolved_by = resolved_by if resolving else effective_current.resolved_by
                self._conn.execute(
                    """INSERT INTO identity_slot_assignment
                           (household_id,person_id,slot_name,state,fact_ref,resolved_by,
                            research_contributed,as_of,operation,reason,operator)
                         VALUES (%s,%s,%s,%s::slot_state,%s,%s::resolved_by,%s,now(),%s,%s,%s)""",
                    (
                        ref.household_id,
                        ref.person_id,
                        ref.slot_name,
                        state.value,
                        effective_fact_ref,
                        effective_resolved_by.value if effective_resolved_by is not None else None,
                        effective_current.research_contributed
                        or resolved_by is ResolvedBy.research,
                        current["assignment_operation"],
                        "profile slot resolved after identity repair",
                        resolved_by.value,
                    ),
                )

    def correct_profile_slot(self, ref: SlotRef, *, reason: str) -> None:
        cleaned = reason.strip()
        if not cleaned:
            raise ValueError("person-addressed slot correction requires a reason")
        self._refuse_resolution_against_a_superseded_profile(ref.household_id, ref.person_id)
        if self.profile_for_person(ref.household_id, ref.person_id) is None:
            raise SlotNotApplicable(
                "person-addressed slot correction requires an instantiated profile"
            )
        current = self._fetchone(
            """SELECT s.*, assignment.assignment_seq,
                       assignment.operation AS assignment_operation,
                       assignment.state AS assignment_state,
                       assignment.fact_ref AS assignment_fact_ref,
                       assignment.resolved_by AS assignment_resolved_by,
                       assignment.research_contributed AS assignment_research_contributed,
                       assignment.as_of AS assignment_as_of
                  FROM slot AS s
             LEFT JOIN LATERAL (
                 SELECT assignment_seq, operation, state, fact_ref, resolved_by,
                        research_contributed, as_of
                   FROM identity_slot_assignment AS source_assignment
                  WHERE source_assignment.household_id = s.household_id
                    AND source_assignment.person_id = s.person_id
                    AND source_assignment.slot_name = s.slot_name
                  ORDER BY source_assignment.assignment_seq DESC LIMIT 1
             ) AS assignment ON TRUE
                 WHERE s.household_id=%s AND s.person_id=%s AND s.slot_name=%s""",
            (ref.household_id, ref.person_id, ref.slot_name),
        )
        if current is None:
            raise SlotNotApplicable("person-addressed slot does not exist")
        effective_current = _effective_slot_from_row(current)
        with self._write("store:profile-correction"):
            if effective_current.fact_ref is not None:
                owner = self._fetchone(
                    """SELECT COALESCE(assignment.person_id, f.person_id) AS person_id,
                               COALESCE(assignment.household_id, f.household_id) AS household_id
                          FROM fact AS f
                     LEFT JOIN LATERAL (
                         SELECT person_id, household_id
                           FROM identity_fact_assignment AS source_assignment
                          WHERE source_assignment.fact_id = f.fact_id
                          ORDER BY source_assignment.assignment_seq DESC LIMIT 1
                     ) AS assignment ON TRUE
                         WHERE f.fact_id=%s""",
                    (effective_current.fact_ref,),
                )
                if owner is not None and (str(owner["person_id"]), str(owner["household_id"])) == (
                    str(ref.person_id),
                    str(ref.household_id),
                ):
                    self._conn.execute(
                        "UPDATE fact SET valid_to=now() WHERE fact_id=%s AND valid_to IS NULL",
                        (effective_current.fact_ref,),
                    )
            # Match the legacy correction authority exactly: the monotonic-slot trigger
            # permits only this audited, transaction-local correction path to reopen a
            # resolved value.  A profile owner changes the address, not the authority.
            self._conn.execute("SELECT set_config('mip.allow_slot_correction', 'on', true)")
            self._conn.execute(
                """UPDATE slot SET state='UNKNOWN',fact_ref=NULL,resolved_by=NULL,as_of=now()
                    WHERE household_id=%s AND person_id=%s AND slot_name=%s""",
                (ref.household_id, ref.person_id, ref.slot_name),
            )
            if current["assignment_seq"] is not None:
                self._conn.execute(
                    """INSERT INTO identity_slot_assignment
                           (household_id,person_id,slot_name,state,fact_ref,resolved_by,
                            research_contributed,as_of,operation,reason,operator)
                         VALUES (%s,%s,%s,'UNKNOWN',NULL,NULL,false,now(),%s,%s,'store')""",
                    (
                        ref.household_id,
                        ref.person_id,
                        ref.slot_name,
                        current["assignment_operation"],
                        f"profile slot correction: {cleaned}",
                    ),
                )
            self._conn.execute(
                """INSERT INTO audit (actor, action, object_kind, object_id)
                   VALUES ('store', %s, 'slot_correction', %s)""",
                (
                    f"correct:{cleaned}",
                    f"{ref.household_id}:{ref.person_id}:{ref.slot_name}",
                ),
            )

    def append_household_projection(
        self, projection: HouseholdProjection, *, computed_at: datetime
    ) -> HouseholdProjectionReceipt:
        checksum = hashlib.sha256(
            canonical_json(projection.model_dump(mode="json")).encode("utf-8")
        ).hexdigest()
        with self._write("projection:append"):
            row = self._fetchone(
                "SELECT household_projection_append(%s,%s,%s,%s) AS receipt",
                (
                    projection.household_id,
                    Jsonb(projection.model_dump(mode="json")),
                    checksum,
                    computed_at,
                ),
            )
        assert row is not None
        return HouseholdProjectionReceipt.model_validate(row["receipt"])

    def latest_household_projection(
        self, household: HouseholdId
    ) -> HouseholdProjectionReceipt | None:
        row = self._fetchone(
            """SELECT household_id,projection_version,computed_at,checksum,projection_json
                 FROM household_projection_receipt WHERE household_id=%s
                 ORDER BY projection_version DESC LIMIT 1""",
            (household,),
        )
        return _receipt_from_row(row) if row is not None else None

    def household_projection(
        self, household: HouseholdId, projection_version: int
    ) -> HouseholdProjectionReceipt | None:
        row = self._fetchone(
            """SELECT household_id,projection_version,computed_at,checksum,projection_json
                 FROM household_projection_receipt
                WHERE household_id=%s AND projection_version=%s""",
            (household, projection_version),
        )
        return _receipt_from_row(row) if row is not None else None

    def append_research_anchor(self, anchor: ResearchAnchor) -> ResearchAnchor:
        with self._write("profile:append_research_anchor"):
            profile = self._fetchone(
                "SELECT household_id, person_id FROM person_profile WHERE profile_id = %s",
                (anchor.profile_id,),
            )
            if profile is None:
                raise ValueError(f"profile {anchor.profile_id} does not exist")
            if str(profile["household_id"]) != str(anchor.household_id) or str(
                profile["person_id"]
            ) != str(anchor.person_id):
                raise ValueError(
                    f"anchor owner triple ({anchor.profile_id}, {anchor.household_id}, {anchor.person_id}) "
                    f"does not match profile owner triple ({anchor.profile_id}, {profile['household_id']}, {profile['person_id']})"
                )
            if anchor.supersedes_anchor_id is not None:
                superseded = self._fetchone(
                    """SELECT profile_id, anchor_class
                         FROM profile_research_anchor WHERE anchor_id = %s""",
                    (anchor.supersedes_anchor_id,),
                )
                if superseded is None:
                    raise ValueError(
                        f"superseded anchor {anchor.supersedes_anchor_id} does not exist"
                    )
                if (
                    str(superseded["profile_id"]) != str(anchor.profile_id)
                    or str(superseded["anchor_class"]) != anchor.anchor_class.value
                ):
                    raise ValueError(
                        "a research anchor may supersede only an anchor of the same profile and class"
                    )
                successor = self._fetchone(
                    "SELECT anchor_id FROM profile_research_anchor WHERE supersedes_anchor_id = %s",
                    (anchor.supersedes_anchor_id,),
                )
                if successor is not None and str(successor["anchor_id"]) != anchor.anchor_id:
                    raise ValueError(
                        f"research anchor {anchor.supersedes_anchor_id} already has a successor"
                    )

            cursor = self._conn.execute(
                """
                INSERT INTO profile_research_anchor (
                    anchor_id, household_id, person_id, profile_id,
                    anchor_class, anchor_value, anchor_value_norm, label,
                    origin, origin_ref, source_url, source_date,
                    recorded_by, recorded_at, supersedes_anchor_id
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (profile_id, anchor_class, anchor_value_norm, origin_ref) DO NOTHING
                RETURNING anchor_id
                """,
                (
                    anchor.anchor_id,
                    anchor.household_id,
                    anchor.person_id,
                    anchor.profile_id,
                    anchor.anchor_class.value,
                    anchor.anchor_value,
                    anchor.anchor_value_norm,
                    anchor.label,
                    anchor.origin.value,
                    anchor.origin_ref,
                    anchor.source_url,
                    anchor.source_date,
                    anchor.recorded_by,
                    anchor.recorded_at,
                    anchor.supersedes_anchor_id,
                ),
            )
            inserted = cursor.fetchone()
            if inserted is not None:
                return anchor
            existing = self._fetchone(
                """
                SELECT * FROM profile_research_anchor
                WHERE profile_id = %s AND anchor_class = %s AND anchor_value_norm = %s AND origin_ref = %s
                """,
                (
                    anchor.profile_id,
                    anchor.anchor_class.value,
                    anchor.anchor_value_norm,
                    anchor.origin_ref,
                ),
            )
            assert existing is not None
            existing_anchor = _anchor_from_row(existing)
            if existing_anchor.model_dump(exclude={"recorded_at"}) != anchor.model_dump(
                exclude={"recorded_at"}
            ):
                raise ValueError(
                    "an idempotent research anchor retry must match the stored content"
                )
            return existing_anchor

    def research_anchors_for_profile(self, profile_id: ProfileId) -> tuple[ResearchAnchor, ...]:
        rows = self._fetchall(
            """
            SELECT * FROM profile_research_anchor
            WHERE profile_id = %s
            ORDER BY recorded_at ASC, anchor_id ASC
            """,
            (profile_id,),
        )
        return tuple(_anchor_from_row(r) for r in rows)

    def parked_profiles(
        self,
        *,
        posture: ProfileResearchPosture,
        with_new_anchor_since_last_attempt: bool = False,
    ) -> tuple[PersonProfile, ...]:
        rows = self._fetchall(
            """
            SELECT p.*
              FROM person_profile p
             WHERE p.research_posture = %s
               AND NOT EXISTS (
                   SELECT 1 FROM person_profile_supersession s
                   WHERE s.superseded_profile_id = p.profile_id
               )
             ORDER BY p.profile_id ASC
            """,
            (posture.value,),
        )
        profiles = tuple(_profile_from_row(r) for r in rows)
        if not with_new_anchor_since_last_attempt:
            return profiles

        matching: list[PersonProfile] = []
        for profile in profiles:
            anchors = self.research_anchors_for_profile(profile.profile_id)
            effective = effective_anchors(anchors)
            if not effective:
                continue
            if profile.last_research_attempt_at is None or any(
                a.recorded_at > profile.last_research_attempt_at for a in effective.values()
            ):
                matching.append(profile)
        return tuple(matching)


def _receipt_from_row(row: dict[str, object]) -> HouseholdProjectionReceipt:
    return HouseholdProjectionReceipt(
        household_id=HouseholdId(str(row["household_id"])),
        projection_version=int(cast(int, row["projection_version"])),
        computed_at=cast(datetime, row["computed_at"]),
        checksum=str(row["checksum"]),
        projection=HouseholdProjection.model_validate(row["projection_json"]),
    )


def _anchor_from_row(row: dict[str, object]) -> ResearchAnchor:
    return ResearchAnchor(
        anchor_id=str(row["anchor_id"]),
        household_id=HouseholdId(str(row["household_id"])),
        person_id=PersonId(str(row["person_id"])),
        profile_id=ProfileId(str(row["profile_id"])),
        anchor_class=AnchorClass(str(row["anchor_class"])),
        anchor_value=str(row["anchor_value"]),
        label=str(row["label"]) if row.get("label") is not None else None,
        origin=AnchorOrigin(str(row["origin"])),
        origin_ref=str(row["origin_ref"]),
        source_url=str(row["source_url"]) if row.get("source_url") is not None else None,
        source_date=cast(date | None, row.get("source_date")),
        recorded_by=str(row["recorded_by"]),
        recorded_at=cast(datetime, row["recorded_at"]),
        supersedes_anchor_id=(
            str(row["supersedes_anchor_id"])
            if row.get("supersedes_anchor_id") is not None
            else None
        ),
    )


__all__ = ["ProfilesRepo"]
