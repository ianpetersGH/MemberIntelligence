"""In-memory retrieval-promotion ledger repository (issue #525 S3.2)."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from mip_contracts.ids import ProfileId
from mip_contracts.retrieval_promotion import RetrievalPromotion

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


def _immutable_content(promotion: RetrievalPromotion) -> dict[str, object]:
    return promotion.model_dump(
        exclude={"promoted_at", "evidence_promoted_at", "evidence_record_ids"}
    )


class RetrievalPromotionRepo(_InMemoryBase):
    def _retrieval_promotion_state(self) -> None:
        if hasattr(self, "retrieval_promotions"):
            return
        self._source_state()
        self.retrieval_promotions: dict[str, RetrievalPromotion] = {}
        self._retrieval_promotion_by_pair: dict[tuple[str, str], str] = {}

    def append_retrieval_promotion(self, promotion: RetrievalPromotion) -> RetrievalPromotion:
        if promotion.evidence_promoted_at is not None or promotion.evidence_record_ids:
            raise ValueError("retrieval promotion evidence fields must be pristine on append")
        self._retrieval_promotion_state()
        with self._source_chassis_lock:
            pair = (promotion.retrieval_batch_id, str(promotion.profile_id))
            existing_id = self._retrieval_promotion_by_pair.get(pair)
            if existing_id is not None:
                existing = self.retrieval_promotions[existing_id]
                if _immutable_content(existing) != _immutable_content(promotion):
                    raise ValueError(
                        "an idempotent retrieval promotion retry must match the stored content"
                    )
                return existing
            self.retrieval_promotions[promotion.promotion_id] = promotion
            self._retrieval_promotion_by_pair[pair] = promotion.promotion_id
            self._record_audit(
                "orchestrator", "append", "retrieval_promotion", promotion.promotion_id
            )
            return promotion

    def retrieval_promotion_for(
        self, retrieval_batch_id: str, profile_id: ProfileId
    ) -> RetrievalPromotion | None:
        self._retrieval_promotion_state()
        promotion_id = self._retrieval_promotion_by_pair.get((retrieval_batch_id, str(profile_id)))
        return self.retrieval_promotions.get(promotion_id) if promotion_id is not None else None

    def retrieval_promotions_for_batch(
        self, retrieval_batch_id: str
    ) -> tuple[RetrievalPromotion, ...]:
        self._retrieval_promotion_state()
        rows = [
            row
            for row in self.retrieval_promotions.values()
            if row.retrieval_batch_id == retrieval_batch_id
        ]
        return tuple(sorted(rows, key=lambda row: str(row.profile_id)))

    def retrieval_promotions_for_rerun_batch(
        self, rerun_batch_id: str
    ) -> tuple[RetrievalPromotion, ...]:
        self._retrieval_promotion_state()
        rows = [
            row
            for row in self.retrieval_promotions.values()
            if row.rerun_batch_id == rerun_batch_id
        ]
        return tuple(sorted(rows, key=lambda row: str(row.profile_id)))

    def record_evidence_promotion(
        self,
        promotion_id: str,
        *,
        promoted_at: datetime,
        evidence_record_ids: tuple[str, ...],
    ) -> RetrievalPromotion:
        self._retrieval_promotion_state()
        with self._source_chassis_lock:
            current = self.retrieval_promotions.get(promotion_id)
            if current is None:
                raise ValueError(f"unknown retrieval promotion {promotion_id}")
            if current.evidence_promoted_at is not None:
                raise ValueError(f"retrieval promotion {promotion_id} already recorded evidence")
            updated = current.model_copy(
                update={
                    "evidence_promoted_at": promoted_at,
                    "evidence_record_ids": evidence_record_ids,
                }
            )
            # model_copy does not re-run validation; validate the final stored contract.
            updated = RetrievalPromotion.model_validate(updated.model_dump())
            self.retrieval_promotions[promotion_id] = updated
            self._record_audit("research", "record_evidence", "retrieval_promotion", promotion_id)
            return updated


__all__ = ["RetrievalPromotionRepo"]
