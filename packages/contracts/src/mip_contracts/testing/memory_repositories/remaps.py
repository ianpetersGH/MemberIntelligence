"""In-memory claim-remap audit and confidence-policy reads."""

from __future__ import annotations

from typing import TYPE_CHECKING

from mip_contracts.confidence import DEFAULT_UNDATED_POLICY, UndatedConfidencePolicy
from mip_contracts.ids import RunId
from mip_contracts.slot_semantics import ClaimRemapRecord

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


class RemapsRepo(_InMemoryBase):
    """Mirror the database's append-only remap records without process-only locks."""

    _claim_remap_records: dict[str, ClaimRemapRecord]

    def _remap_state(self) -> None:
        if not hasattr(self, "_claim_remap_records"):
            self._claim_remap_records = {}

    def append_claim_remap_record(self, record: ClaimRemapRecord) -> ClaimRemapRecord:
        self._remap_state()
        existing = self._claim_remap_records.get(record.remap_id)
        if existing is not None:
            if existing != record:
                raise ValueError(
                    f"claim remap {record.remap_id!r} already exists with different content"
                )
            return existing

        run = self.research_runs.get(record.run_id)
        claim = (
            next((item for item in run.claims if item.claim_id == record.claim_id), None)
            if run is not None
            else None
        )
        if claim is None:
            raise ValueError("claim remap must reference a claim from the same research run")
        record.validate_claim_owner(claim)
        winner = self._claim_remap_records.setdefault(record.remap_id, record)
        if winner != record:
            raise ValueError(
                f"claim remap {record.remap_id!r} already exists with different content"
            )
        return winner

    def claim_remap_records_for(self, run_id: RunId) -> tuple[ClaimRemapRecord, ...]:
        self._remap_state()
        return tuple(
            sorted(
                (
                    record
                    for record in self._claim_remap_records.values()
                    if record.run_id == run_id
                ),
                key=lambda record: (record.recorded_at, record.remap_id),
            )
        )

    def undated_confidence_policy(self) -> UndatedConfidencePolicy:
        return DEFAULT_UNDATED_POLICY


__all__ = ["RemapsRepo"]
