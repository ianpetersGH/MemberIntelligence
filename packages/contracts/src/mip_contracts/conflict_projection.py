"""The conflict-set projection over repeatable evidence records (ADR-0021 §6, §9).

A contradiction in this architecture is not a row and not a table — it is the relationship
between records that share a
:attr:`~mip_contracts.evidence.EvidenceRecord.proposition_key`. That makes "is this
contested?" answerable from a record, but it leaves the *set* implicit: nothing assembled
the competing records into the thing an operator actually has to look at. ADR-0021 §9 owes
the Workbench exactly that surface — "competing records under one ``proposition_key``,
their dates, sources, ``candidate_slot``, and resolution state" — and this module is the
projection behind it.

It lives in ``contracts`` for the same reason :mod:`mip_contracts.coverage` does: the
component dependency rail (Architecture E.1) lets ``workbench`` depend on ``contracts`` and
on no other component, so a projection two components must agree on cannot live in either
of them. ``assembler`` already counts proposition groups for the dossier's supporting-
evidence block; it now counts them with :func:`proposition_group_sizes` rather than with a
second copy of the same loop.

Three properties are structural, and each one restates a rule ADR-0021 §6 states in prose:

* **Nothing is netted.** Every record in a group is carried into the set, in a
  deterministic order. A projection that picked a winner would manufacture exactly the
  false certainty the decision refuses — and it would do it in the one surface whose whole
  purpose is showing the operator that a proposition is contested.
* **A resolution is read, never inferred.** :attr:`ConflictSet.resolution` is whichever
  record *carries* a settled ``resolution_state``, and a set with none stays
  ``unresolved``. There is no rule here that decides a conflict by recency, by source
  count, or by confidence: those would each be a machine claiming the judgment that
  ADR-0021 reserves for an appended record with a written rationale.
* **One record is not a conflict.** A ``proposition_key`` with a single record is a record
  that is *ready* to be contested and is not contested. Rendering it as a conflict set
  would inflate the contested count with propositions nobody disputes.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from .evidence import (
    RESOLVED_STATES,
    EvidenceRecord,
    EvidenceResolutionState,
    EvidenceTemporalStatus,
)

#: Sort fallback for a record the store has not stamped. Unreachable after an append, and
#: present so the ordering key is total rather than optional-typed — the same reason the
#: in-memory evidence repository carries one.
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

#: How many records must share a proposition before the group is a conflict. Two: one
#: record asserts a proposition, and it takes a second to contest it.
CONFLICT_MINIMUM = 2


def proposition_group_sizes(records: Iterable[EvidenceRecord]) -> dict[str, int]:
    """How many records share each ``proposition_key``.

    Counted across every record handed in — which for a household means household-wide,
    because a contradiction does not stop being one when its two records land under
    different claim categories.
    """
    sizes: dict[str, int] = {}
    for record in records:
        if record.proposition_key is not None:
            sizes[record.proposition_key] = sizes.get(record.proposition_key, 0) + 1
    return sizes


def _record_order(record: EvidenceRecord) -> tuple[datetime, str]:
    """Oldest first, then by identity. The order in which the dispute actually arrived."""
    return (record.recorded_at or _EPOCH, str(record.record_id))


def _resolution_order(record: EvidenceRecord) -> tuple[int, datetime, str]:
    return (record.resolution_version, *_record_order(record))


@dataclass(frozen=True)
class ConflictSet:
    """Every record competing over one proposition, plus the resolution that settled it.

    Frozen, and built only by :func:`conflict_sets`, so a consumer cannot quietly drop a
    competing record on the way to a screen.
    """

    proposition_key: str
    #: Every record in the group, oldest first. Never a subset, never a winner.
    records: tuple[EvidenceRecord, ...]

    @property
    def size(self) -> int:
        return len(self.records)

    @property
    def resolution(self) -> EvidenceRecord | None:
        """The appended record that settled this proposition, if one exists.

        The highest ``resolution_version`` wins so downstream projections bind an exact
        disposition; ties fall back to append order, so the answer is total and reproducible.
        A group where no record carries a settled state has no resolution — not a guessed one.
        """
        settled = [record for record in self.records if record.resolution_state in RESOLVED_STATES]
        return max(settled, key=_resolution_order) if settled else None

    @property
    def resolution_state(self) -> EvidenceResolutionState:
        resolution = self.resolution
        return resolution.resolution_state if resolution else EvidenceResolutionState.unresolved

    @property
    def is_resolved(self) -> bool:
        return self.resolution is not None

    @property
    def disputed_fields(self) -> tuple[str, ...]:
        """The named fields under dispute, deduplicated in first-seen order.

        Empty means the disagreement is over the whole claim rather than over one value —
        which is a wider disagreement, not a smaller one.
        """
        return tuple(
            dict.fromkeys(record.disputed_field for record in self.records if record.disputed_field)
        )

    @property
    def candidate_slots(self) -> tuple[str, ...]:
        """The slots these records would have competed for, for audit only.

        A conflict set resolves no slot — no evidence record can — so this names what the
        dispute is *about*, and reaches nothing.
        """
        return tuple(
            dict.fromkeys(record.candidate_slot for record in self.records if record.candidate_slot)
        )

    @property
    def underlying_event_keys(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                record.underlying_event_key
                for record in self.records
                if record.underlying_event_key
            )
        )

    @property
    def distinct_sources(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(record.source_url for record in self.records))

    @property
    def contradicted_count(self) -> int:
        return sum(
            1
            for record in self.records
            if record.temporal_status is EvidenceTemporalStatus.contradicted
        )


def _set_order(conflict: ConflictSet) -> tuple[int, str]:
    """Unresolved sets first, then by proposition key.

    Attention order, and deterministic: what still needs a human is what the operator opened
    this surface to find, and two runs over the same records list them identically.
    """
    return (1 if conflict.is_resolved else 0, conflict.proposition_key)


def conflict_sets(records: Sequence[EvidenceRecord]) -> tuple[ConflictSet, ...]:
    """Group ``records`` into the propositions that more than one of them contests."""
    grouped: dict[str, list[EvidenceRecord]] = {}
    for record in records:
        if record.proposition_key is not None:
            grouped.setdefault(record.proposition_key, []).append(record)
    sets = [
        ConflictSet(proposition_key=key, records=tuple(sorted(group, key=_record_order)))
        for key, group in grouped.items()
        if len(group) >= CONFLICT_MINIMUM
    ]
    return tuple(sorted(sets, key=_set_order))


def unresolved_conflict_sets(records: Sequence[EvidenceRecord]) -> tuple[ConflictSet, ...]:
    """The subset a reviewer still owes a judgment on."""
    return tuple(conflict for conflict in conflict_sets(records) if not conflict.is_resolved)


def uncontested(records: Sequence[EvidenceRecord]) -> tuple[EvidenceRecord, ...]:
    """Records that belong to no conflict set, in the order they were supplied.

    Useful to a surface that wants to state how much of the retained evidence is *not*
    disputed, so a page showing three conflicts does not read as a page about a household
    whose evidence is three records.
    """
    contested = {
        record.record_id for conflict in conflict_sets(records) for record in conflict.records
    }
    return tuple(record for record in records if record.record_id not in contested)


__all__ = [
    "CONFLICT_MINIMUM",
    "ConflictSet",
    "conflict_sets",
    "proposition_group_sizes",
    "uncontested",
    "unresolved_conflict_sets",
]
