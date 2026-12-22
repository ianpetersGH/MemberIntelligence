"""The read-only preview of a profile-aware identity repair (ADR-0024 §4, issue #295 slice 6).

ADR-0024 §4 originally asked for successor profile ids and acceptance-packet staleness.
ADR-0026 retired the packet consumer; this module retains the read-only successor-profile
preview, and the whole of its difficulty is one sentence in
``PostgresStore._identity_repair_transaction``:

    *"Repair reads cannot be a preview outside the write transaction: otherwise two
    inverse repairs can each observe an active pair and create a tombstone cycle."*

So there are **two** non-applying modes of ``mip identity``, and they are different things
rather than one thing named twice:

* ``mip identity merge A B`` (no ``--apply``) is the **locked plan**.  It runs inside the
  ``SERIALIZABLE`` repair transaction, takes every row and advisory lock the apply takes,
  and is authoritative: nothing can change the inputs between the plan and an apply that
  shares its transaction.  It is also, for that reason, a write-capable code path.
* ``mip identity merge A B --dry-run`` is this module: a **preview**.  It opens no
  transaction, takes no lock, and calls no method that can write.  Its price is stated in
  :data:`PREVIEW_IS_NOT_A_RESERVATION` and printed on every path, including the refusals —
  a preview is a reading of the store at one moment, and the store may have moved by the
  time an operator acts on it. Nothing here reserves an id or a household.

That weakness is deliberate and is the reason this is a separate mode rather than an
enrichment of the locked plan.  Making the preview authoritative would mean opening the
write transaction, which is exactly what slice 6 is specified not to do.

**How "read-only" is asserted.**  Not by inspection, and not only by a test that counts
rows afterwards.  Three independent statements:

1. Every function here is typed against :class:`ReadOnlyRepairStore`, a protocol that
   declares six reads and no writer, so ``mypy`` rejects a call to ``repair_merge``,
   ``instantiate_profile`` or ``append_household_projection`` in this module.
2. At runtime the CLI hands them a :class:`ReadOnlyRepairView`, which forwards exactly
   those six reads and has no other public attribute at all — ``hasattr(view,
   "repair_merge")`` is ``False``, so there is nothing to reach a writer through.
3. The Postgres leg drives the whole preview over a connection whose session is
   ``default_transaction_read_only``, with a control that proves the connection really
   would refuse a write.

**What it deliberately does not compute.**  The moved fact ids, the moved slots and the
mixed-provenance classification are the store's own, derived from the effective-overlay
reads that only the store has.  Re-deriving them here would give identity repair a second
implementation of its own core with no way to keep the two equal, and the first time they
disagreed the preview would be the more convincing of the two.  The preview reports the
selected sources — which are a plain read, or in a split the operator's own argument — and
points at the locked plan for the rest.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Literal, Protocol, TextIO, cast, runtime_checkable

from pydantic import BaseModel, ConfigDict

from mip_contracts.domain import Person
from mip_contracts.identity import SourceRecordRef
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileRepairMove,
    ProfileSupersession,
    plan_merge_profile_move,
    plan_split_profile_move,
)

#: Printed on **every** preview, including the refusals.  The locked plan can promise that
#: its inputs will not move under it, because it holds the locks that stop them.  This
#: cannot, and an operator who reads a successor id here and applies an hour later is
#: entitled to know which of the two he is holding.
PREVIEW_IS_NOT_A_RESERVATION = (
    "read-only preview: no transaction opened, no lock taken, nothing reserved — the store "
    "may change before --apply, so rerun without --dry-run for the locked plan"
)

#: The refusal when the composed store cannot answer the reads a preview is made of.  A
#: preview that quietly reported "no packets affected" because it could not read the
#: profile surface would be the worst output this command could produce.
UNREADABLE_STORE_REFUSAL = (
    "this store cannot answer the reads a profile-aware preview is made of, so the preview "
    "would be silence rather than an answer"
)


@runtime_checkable
class ReadOnlyRepairStore(Protocol):
    """The complete surface a repair preview is allowed to touch.

    Six reads.  There is deliberately no ``repair_merge``, no ``repair_split``, no
    ``instantiate_profile``, no ``supersede_profile`` and no
    ``append_household_projection``: a preview that could name one of them would be a dry
    run only by convention, and this module is checked by ``mypy`` against exactly this.
    """

    def person_by_id(self, person_id: PersonId) -> Person | None: ...

    def source_refs_for(self, person_id: PersonId) -> list[SourceRecordRef]: ...

    def profile_for_person(
        self, household: HouseholdId, person: PersonId
    ) -> PersonProfile | None: ...

    def profiles_for_household(self, household: HouseholdId) -> tuple[PersonProfile, ...]: ...

    def supersession_for(self, profile_id: ProfileId) -> ProfileSupersession | None: ...


class ReadOnlyRepairView:
    """A store narrowed to :class:`ReadOnlyRepairStore`, by construction rather than by care.

    Every method is written out.  A ``__getattr__`` forwarder would have been shorter and
    would have forwarded ``repair_merge`` too, which is the one thing this class exists to
    make impossible; with explicit methods the wrapper simply has no such attribute, and
    ``test_the_read_only_view_exposes_reads_and_nothing_else`` pins the public surface so a
    later hand cannot widen it without a test noticing.

    :meth:`of` is where the preview fails closed.  A store missing any of the five reads
    gets a refusal naming what is missing, rather than a preview that silently found
    nothing.
    """

    __slots__ = ("_store",)

    #: Every name :class:`ReadOnlyRepairStore` declares.  Kept as data so :meth:`of` and
    #: the surface test ask the same question.
    REQUIRED_READS: tuple[str, ...] = (
        "person_by_id",
        "profile_for_person",
        "profiles_for_household",
        "source_refs_for",
        "supersession_for",
    )

    def __init__(self, store: object) -> None:
        # Narrowed here and nowhere else.  ``_store`` is typed as the read protocol rather
        # than as the store, so ``mypy`` refuses ``self._store.repair_merge(...)`` inside
        # this class too — the wrapper is checked by the same rule it exists to impose.
        self._store: ReadOnlyRepairStore = cast(ReadOnlyRepairStore, store)

    @classmethod
    def missing_reads(cls, store: object) -> tuple[str, ...]:
        return tuple(
            name for name in cls.REQUIRED_READS if not callable(getattr(store, name, None))
        )

    @classmethod
    def of(cls, store: object) -> ReadOnlyRepairView | None:
        """The view, or ``None`` when this store cannot answer a preview at all."""

        if cls.missing_reads(store):
            return None
        return cls(store)

    def person_by_id(self, person_id: PersonId) -> Person | None:
        return self._store.person_by_id(person_id)

    def source_refs_for(self, person_id: PersonId) -> list[SourceRecordRef]:
        return self._store.source_refs_for(person_id)

    def profile_for_person(self, household: HouseholdId, person: PersonId) -> PersonProfile | None:
        return self._store.profile_for_person(household, person)

    def profiles_for_household(self, household: HouseholdId) -> tuple[PersonProfile, ...]:
        return self._store.profiles_for_household(household)

    def supersession_for(self, profile_id: ProfileId) -> ProfileSupersession | None:
        return self._store.supersession_for(profile_id)


class IdentityRepairPreview(BaseModel):
    """What a profile-aware repair would do, read without writing anything.

    Every field is either a read of the store as it is now or a value the *same pure
    planner the apply uses* derived from those reads — never a second implementation of
    the store's decision.  That is what lets :attr:`successor_profile_id` be asserted equal
    to the applied result rather than merely similar to it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    action: Literal["merge", "split"]
    primary_person_id: PersonId
    secondary_person_id: PersonId
    #: ``False`` when there is no ``PersonProfile`` to move — no disposition reference, or
    #: the named person holds no profile.  The rest of the profile fields are then empty
    #: because the repair genuinely has no profile half, not because the preview declined
    #: to look.
    profile_move_planned: bool = False
    successor_profile_id: str | None = None
    #: Whether the destination person **already holds** the successor profile.  A merge into
    #: an already-profiled survivor instantiates nothing: ``person_profile_person_once``
    #: makes a second profile for that person unrepresentable, so the survivor's own profile
    #: *is* the successor and only the lineage row and the re-projection are new.  Printing
    #: "would be instantiated" over an id that already exists would be the preview's easiest
    #: lie, and it is the branch a reader is most likely to assume away.
    successor_already_exists: bool = False
    #: The profile half of this repair has already run, so an apply would change nothing.
    #: ADR-0024 §4 rules replay to be idempotence rather than compensation, and the locked
    #: plan prints ``already applied — no changes`` for it; a preview that did not check
    #: would describe a supersession that was written weeks ago as one it is about to make,
    #: which is the difference between a retry after a lost connection and a new repair.
    profile_move_already_applied: bool = False
    #: The successor a *different* repair already superseded this profile into.  A profile
    #: is superseded at most once (a baseline rule), so this is a repair the apply would refuse
    #: rather than replay, and the two must not be printed as the same thing.
    superseded_by_a_different_successor: str | None = None
    #: ``None`` for a split, always.  ADR-0024 §1's dated correction of 2026-08-15: a split
    #: leaves its source person live in the source household, ``person_profile_person_once``
    #: forbids replacing their profile, and superseding it would freeze a person who did
    #: not move.  ``repair_kind='split'`` on the supersession table has no producer.  A preview
    #: promising a lineage row for a split would be describing a write nothing performs.
    superseded_profile_id: str | None = None
    supersession_rows: int = 0
    reprojected_household_ids: tuple[str, ...] = ()
    selected_source_refs: tuple[str, ...] = ()
    #: Households the repair names that already hold a ``PersonProfile`` while the repair
    #: has no authority to move one.  Both stores refuse on exactly this, before anything
    #: else they refuse on, so the preview can say so rather than hint at it.
    refused_profiled_household_ids: tuple[str, ...] = ()


def _reprojected_household_ids(
    store: ReadOnlyRepairStore,
    *,
    source_household: HouseholdId,
    destination_household: HouseholdId,
) -> tuple[str, ...]:
    """The households ``_reproject_repaired_households`` would append a receipt for.

    Both stores re-project the repair's two households and drop any that holds no profile,
    because ``household_projection_append()`` refuses an empty contributing set and a
    household with no profile cannot describe itself at all.  The one difference a preview
    has to account for is that it reads *before* the repair: the destination will hold the
    successor whether or not it holds anything now, so it always qualifies.
    """

    candidates = {str(source_household), str(destination_household)}
    return tuple(
        sorted(
            household
            for household in candidates
            if household == str(destination_household)
            or store.profiles_for_household(HouseholdId(household))
        )
    )


def _refused_profiled_households(
    store: ReadOnlyRepairStore, households: Sequence[HouseholdId]
) -> tuple[str, ...]:
    """Mirror ``_refuse_repair_touching_a_profiled_household`` without borrowing its words.

    Both stores raise on the first household in this scope that holds a profile, before
    any other refusal they make.  The preview names the households rather than copying the
    refusal string: a copied message drifts silently, and what is worth asserting is that
    the preview and the apply *agree about the outcome*, which
    ``test_the_predicted_refusal_is_the_refusal_the_apply_makes`` drives through a real
    apply for each of the three scopes rather than trusting the mirror.
    """

    return tuple(
        sorted(
            {str(household) for household in households if store.profiles_for_household(household)}
        )
    )


def _preview_from_move(
    store: ReadOnlyRepairStore,
    *,
    action: Literal["merge", "split"],
    primary_person_id: PersonId,
    secondary_person_id: PersonId,
    move: ProfileRepairMove | None,
    source_household: HouseholdId,
    destination_household: HouseholdId,
    selected_source_refs: tuple[str, ...],
    refusal_scope: Sequence[HouseholdId],
) -> IdentityRepairPreview:
    if move is None:
        return IdentityRepairPreview(
            action=action,
            primary_person_id=primary_person_id,
            secondary_person_id=secondary_person_id,
            selected_source_refs=selected_source_refs,
            refused_profiled_household_ids=_refused_profiled_households(store, refusal_scope),
        )
    # Asked of the store rather than inferred from ``action``: the merge planner also
    # returns an *existing* successor, and this is the same read it made that decision
    # from, so the two cannot drift into disagreeing about whether a row is new.
    successor_exists = (
        store.profile_for_person(move.destination_household_id, move.person_id) is not None
    )
    # Replay detection, from the durable marker each repair shape actually leaves behind.
    # A merge's is the lineage row; a split writes none at all (ADR-0024 §1, dated
    # correction), so its marker is the successor profile existing at the deterministic id
    # — the same fact `person_profile_instantiate()` uses to make an exact-match retry a
    # no-op.
    #
    # The lineage row is compared against **this plan's** successor rather than merely
    # counted.  ``person_profile_supersede()`` refuses a second supersession of the same
    # profile, so a row naming a *different* successor means an earlier, different repair
    # already retired this profile: the apply would raise, not be a no-op, and calling that
    # a replay would tell an operator the opposite of what is about to happen.
    lineage = (
        store.supersession_for(move.superseded_profile_id)
        if move.superseded_profile_id is not None
        else None
    )
    superseded_elsewhere = (
        str(lineage.successor_profile_id)
        if lineage is not None and lineage.successor_profile_id != move.successor_profile_id
        else None
    )
    already_applied = (
        (lineage is not None and superseded_elsewhere is None)
        if move.superseded_profile_id is not None
        else successor_exists
    )
    return IdentityRepairPreview(
        action=action,
        primary_person_id=primary_person_id,
        secondary_person_id=secondary_person_id,
        profile_move_planned=True,
        successor_profile_id=str(move.successor_profile_id),
        successor_already_exists=successor_exists,
        profile_move_already_applied=already_applied,
        superseded_by_a_different_successor=superseded_elsewhere,
        superseded_profile_id=(
            str(move.superseded_profile_id) if move.superseded_profile_id is not None else None
        ),
        # One row per superseded profile, and a split supersedes nothing.  This is derived
        # from the plan rather than from ``action`` so that the two can never disagree.
        supersession_rows=1 if move.superseded_profile_id is not None else 0,
        reprojected_household_ids=_reprojected_household_ids(
            store,
            source_household=source_household,
            destination_household=destination_household,
        ),
        selected_source_refs=selected_source_refs,
        refused_profiled_household_ids=_refused_profiled_households(store, refusal_scope),
    )


def preview_merge(
    store: ReadOnlyRepairStore,
    person_a: PersonId,
    person_b: PersonId,
    *,
    reason: str,
    operator: str,
    disposition_ref: str | None,
    repaired_at: datetime | None = None,
) -> IdentityRepairPreview:
    """What ``mip identity merge A B --apply`` would do to profiles and packets.

    ``person_b``'s profile is what a merge supersedes — after the merge that person has no
    live identity — and the successor is ``person_a``'s own profile if they hold one,
    otherwise a fresh ``operator`` profile at the deterministic id.  Both branches come
    from :func:`plan_merge_profile_move`, the same pure planner both stores call, so the
    id printed here is the id the apply writes rather than a re-derivation of it.

    **The refusals this cannot predict, stated so a reader does not assume it does.**  The
    only refusal mirrored here is the household-profile one, because it is the only one
    whose inputs are on the read surface.  A merge is also refused when the two people's
    research-confirmed identity subjects disagree, when either is already tombstoned, and
    when the tombstoned side has no source record — all read through private store helpers
    (``_research_subjects``, the ``identity_tombstone_for`` column) with no counterpart on
    the store protocol.  A preview naming a successor is therefore saying *this is the
    successor the profile half would create*, not *this repair will succeed*; the locked
    plan is what answers the second question.
    """

    primary, secondary = store.person_by_id(person_a), store.person_by_id(person_b)
    if primary is None or secondary is None or person_a == person_b:
        raise ValueError("merge needs two distinct persisted people")
    move = (
        None
        if disposition_ref is None
        else plan_merge_profile_move(
            superseded=store.profile_for_person(secondary.household_id, person_b),
            existing_successor=store.profile_for_person(primary.household_id, person_a),
            destination_household_id=primary.household_id,
            person_id=person_a,
            display_name=primary.full_name,
            operator=operator,
            reason=reason,
            disposition_ref=disposition_ref,
            repaired_at=repaired_at or datetime.now(UTC),
        )
    )
    return _preview_from_move(
        store,
        action="merge",
        primary_person_id=person_a,
        secondary_person_id=person_b,
        move=move,
        source_household=secondary.household_id,
        destination_household=primary.household_id,
        selected_source_refs=tuple(
            f"{ref.source_kind.value}:{ref.upstream_id}" for ref in store.source_refs_for(person_b)
        ),
        # The waiver is keyed on the plan, exactly as in both stores: with no profile to
        # move the disposition reference has bought nothing and the household-scoped
        # refusal stands for both households.
        refusal_scope=(() if move is not None else (primary.household_id, secondary.household_id)),
    )


def preview_split(
    store: ReadOnlyRepairStore,
    person_id: PersonId,
    *,
    new_person_id: PersonId,
    new_household_id: HouseholdId,
    selected_source_refs: Sequence[str],
    reason: str,
    operator: str,
    disposition_ref: str | None,
    repaired_at: datetime | None = None,
) -> IdentityRepairPreview:
    """What ``mip identity split ... --apply`` would do to profiles and packets.

    It supersedes nothing, and the preview says so as an absence rather than by omission —
    see :attr:`IdentityRepairPreview.superseded_profile_id`.  The successor is instantiated
    as the destination household's origin and starts ``not_yet_researched``, parked at the
    next ADR-0017 window; the preview deliberately prints no due date, because that date is
    derived from the moment the apply runs and would be a different date by then.

    As in :func:`preview_merge`, only the household-profile refusal is mirrored.  A split
    is also refused when the destination household already exists and is *incompatible* —
    it holds a real person, holds a resolved slot, or sits in a different municipality —
    and that check reads ``_effective_slots_for`` and an origin-person query that are not
    on the read surface.
    """

    original = store.person_by_id(person_id)
    if original is None:
        raise ValueError("split needs a persisted person")
    if new_person_id == person_id:
        raise ValueError("split destination person must be new and distinct from the source")
    move = (
        None
        if disposition_ref is None
        else plan_split_profile_move(
            source_profile=store.profile_for_person(original.household_id, person_id),
            destination_household_id=new_household_id,
            person_id=new_person_id,
            display_name=original.full_name,
            operator=operator,
            reason=reason,
            disposition_ref=disposition_ref,
            repaired_at=repaired_at or datetime.now(UTC),
        )
    )
    return _preview_from_move(
        store,
        action="split",
        primary_person_id=person_id,
        secondary_person_id=new_person_id,
        move=move,
        source_household=original.household_id,
        destination_household=new_household_id,
        selected_source_refs=tuple(selected_source_refs),
        # A planned split adjudicates only its destination; unplanned, both households are
        # refused exactly as before.
        refusal_scope=(
            (new_household_id,) if move is not None else (original.household_id, new_household_id)
        ),
    )


def print_identity_repair_preview(preview: IdentityRepairPreview, out: TextIO) -> int:
    """Print the preview in ``cmd_identity``'s idiom, and return its exit code."""

    print(f"identity {preview.action}  DRY RUN (read-only preview)", file=out)
    print(f"  sources      {len(preview.selected_source_refs)}", file=out)
    if preview.refused_profiled_household_ids:
        print(
            "  refused      the repair has no authority to move a PersonProfile and these "
            "households hold one: " + ", ".join(preview.refused_profiled_household_ids),
            file=out,
        )
    if not preview.profile_move_planned:
        print("  profiles     no profile move planned — no successor, no lineage row", file=out)
        print(f"  {PREVIEW_IS_NOT_A_RESERVATION}", file=out)
        return 2 if preview.refused_profiled_household_ids else 0
    if preview.superseded_by_a_different_successor is not None:
        print(
            f"  refused      {preview.superseded_profile_id} is already superseded, into "
            f"{preview.superseded_by_a_different_successor} rather than by this repair; a "
            "profile is superseded at most once",
            file=out,
        )
        print(f"  {PREVIEW_IS_NOT_A_RESERVATION}", file=out)
        return 2
    if preview.profile_move_already_applied:
        # The locked plan says "already applied — no changes"; this says the same thing
        # about the half it can see, and says only that, because the source and fact
        # reassignment's own idempotence is the store's read rather than this one's.
        print(
            "  replay       the profile half of this repair is already applied; "
            "an apply would change nothing here",
            file=out,
        )
    if preview.superseded_profile_id is not None:
        print(f"  superseded   {preview.superseded_profile_id}", file=out)
    born = (
        "already exists"
        if preview.profile_move_already_applied
        else (
            "already exists — the survivor's own profile is the successor"
            if preview.successor_already_exists
            else "would be instantiated"
        )
    )
    print(f"  successor    {preview.successor_profile_id}  ({born})", file=out)
    if preview.supersession_rows:
        written = " (already written)" if preview.profile_move_already_applied else ""
        print(
            f"  lineage      {preview.supersession_rows} supersession row{written}",
            file=out,
        )
    else:
        # ADR-0024 §1, dated correction 2026-08-15.  Stated rather than left blank: a
        # reader who saw no lineage line would reasonably assume the preview forgot.
        print("  lineage      none — a split supersedes nothing (ADR-0024 §1)", file=out)
    print(f"  reprojected  {', '.join(preview.reprojected_household_ids)}", file=out)
    print(
        "  plan         rerun without --dry-run for the locked plan's fact and slot counts",
        file=out,
    )
    print(f"  {PREVIEW_IS_NOT_A_RESERVATION}", file=out)
    return 0


__all__ = [
    "PREVIEW_IS_NOT_A_RESERVATION",
    "UNREADABLE_STORE_REFUSAL",
    "IdentityRepairPreview",
    "ReadOnlyRepairStore",
    "ReadOnlyRepairView",
    "preview_merge",
    "preview_split",
    "print_identity_repair_preview",
]
