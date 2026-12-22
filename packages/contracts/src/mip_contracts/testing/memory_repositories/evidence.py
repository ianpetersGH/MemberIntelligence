"""In-memory repeatable research evidence records (ADR-0021, issues #250/#258)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from mip_contracts.enums import ClaimCategory
from mip_contracts.errors import EvidenceRecordImmutable
from mip_contracts.evidence import EvidenceRecord, content_equal
from mip_contracts.ids import EvidenceRecordId, HouseholdId

from .. import memory_store as _facade

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


#: Only reachable for a record the store has not stamped, which cannot happen after an
#: append. Present so the sort key is total rather than optional-typed.
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _now() -> datetime:
    return _facade._now()


class EvidenceRepo(_InMemoryBase):
    """Append-only, insertion-ordered, and deliberately without a lock.

    A plain dict is enough: the facade's ``transaction()`` rolls back by deep-copying
    ``__dict__``, and every lock this store owns has to be enumerated as an exception to
    that copy. Adding one here would buy nothing (the fake is single-process) and would
    cost a new entry in the rollback exclusion list, which is a live trap in this store.
    """

    _evidence_records: dict[EvidenceRecordId, EvidenceRecord]

    def _evidence_state(self) -> None:
        if not hasattr(self, "_evidence_records"):
            self._evidence_records = {}

    def append_evidence_record(self, record: EvidenceRecord) -> EvidenceRecord:
        self._evidence_state()
        self._retention_state()  # type: ignore[attr-defined]
        with self._retention_lock:  # type: ignore[attr-defined]
            return self._append_evidence_record_locked(record)

    def _append_evidence_record_locked(self, record: EvidenceRecord) -> EvidenceRecord:
        existing = self._evidence_records.get(record.record_id)
        if existing is not None:
            if not content_equal(existing, record):
                raise EvidenceRecordImmutable(
                    f"evidence record {record.record_id!r} already exists with different "
                    "content; append a superseding record instead of rewriting one"
                )
            return existing
        # The store stamps the append, exactly as it does for a fact (Tech §2).
        stored = (
            record
            if record.recorded_at is not None
            else record.model_copy(update={"recorded_at": _now()})
        )
        if Path(stored.source_url).is_absolute() and Path(stored.source_url).resolve() in {
            Path(path).resolve() for path in self.vault_retention_tombstone_paths
        }:
            raise RuntimeError("vault path is retention-tombstoned")
        self._evidence_records[record.record_id] = stored
        return stored

    def evidence_records_for(
        self, household: HouseholdId, *, category: ClaimCategory | None = None
    ) -> tuple[EvidenceRecord, ...]:
        self._evidence_state()
        return tuple(
            sorted(
                (
                    record
                    for record in self._evidence_records.values()
                    if record.household_id == household
                    and (category is None or record.category is category)
                ),
                key=lambda record: (record.recorded_at or _EPOCH, record.record_id),
            )
        )


__all__ = ["EvidenceRepo"]
