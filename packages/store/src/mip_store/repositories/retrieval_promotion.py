"""SQL-backed retrieval-promotion ledger repository (issue #525 S3.2)."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, cast

import psycopg
from psycopg.types.json import Jsonb

from mip_contracts.ids import HouseholdId, PersonId, ProfileId, RunId
from mip_contracts.retrieval_promotion import (
    RetrievalPromotion,
    RetrievalPromotionDisposition,
)

if TYPE_CHECKING:
    from ._base import _PostgresBase
else:
    _PostgresBase = object


def _promotion_from_row(row: dict[str, object]) -> RetrievalPromotion:
    return RetrievalPromotion(
        promotion_id=str(row["promotion_id"]),
        retrieval_batch_id=str(row["retrieval_batch_id"]),
        retrieval_call_ids=tuple(cast(list[str], row["retrieval_call_ids"])),
        household_id=HouseholdId(str(row["household_id"])),
        person_id=PersonId(str(row["person_id"])),
        profile_id=ProfileId(str(row["profile_id"])),
        disposition=cast(RetrievalPromotionDisposition, row["disposition"]),
        reasons=tuple(cast(list[str], row["reasons"])),
        anchor_ids=tuple(cast(list[str], row["anchor_ids"])),
        retrieval_run_id=(
            RunId(str(row["retrieval_run_id"])) if row.get("retrieval_run_id") is not None else None
        ),
        rerun_batch_id=(
            str(row["rerun_batch_id"]) if row.get("rerun_batch_id") is not None else None
        ),
        promoted_at=cast(datetime, row["promoted_at"]),
        evidence_promoted_at=cast(datetime | None, row.get("evidence_promoted_at")),
        evidence_record_ids=tuple(cast(list[str], row["evidence_record_ids"])),
    )


def _immutable_content(promotion: RetrievalPromotion) -> dict[str, object]:
    return promotion.model_dump(
        exclude={"promoted_at", "evidence_promoted_at", "evidence_record_ids"}
    )


class RetrievalPromotionRepo(_PostgresBase):
    """The primary-store receipt for the read-only retrieval bridge."""

    def append_retrieval_promotion(self, promotion: RetrievalPromotion) -> RetrievalPromotion:
        if promotion.evidence_promoted_at is not None or promotion.evidence_record_ids:
            raise ValueError("retrieval promotion evidence fields must be pristine on append")
        with self._write("orchestrator:retrieval-promotion"):
            cursor = self._conn.execute(
                """
                INSERT INTO retrieval_promotion (
                    promotion_id, retrieval_batch_id, retrieval_call_ids,
                    household_id, person_id, profile_id, disposition, reasons,
                    anchor_ids, retrieval_run_id, rerun_batch_id, promoted_at,
                    evidence_promoted_at, evidence_record_ids
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (retrieval_batch_id, profile_id) DO NOTHING
                RETURNING *
                """,
                (
                    promotion.promotion_id,
                    promotion.retrieval_batch_id,
                    Jsonb(list(promotion.retrieval_call_ids)),
                    promotion.household_id,
                    promotion.person_id,
                    promotion.profile_id,
                    promotion.disposition,
                    Jsonb(list(promotion.reasons)),
                    Jsonb(list(promotion.anchor_ids)),
                    promotion.retrieval_run_id,
                    promotion.rerun_batch_id,
                    promotion.promoted_at,
                    promotion.evidence_promoted_at,
                    Jsonb(list(promotion.evidence_record_ids)),
                ),
            )
            inserted = cursor.fetchone()
            if inserted is not None:
                return _promotion_from_row(inserted)

            row = self._fetchone(
                """SELECT * FROM retrieval_promotion
                     WHERE retrieval_batch_id=%s AND profile_id=%s""",
                (promotion.retrieval_batch_id, promotion.profile_id),
            )
            assert row is not None
            existing = _promotion_from_row(row)
            if _immutable_content(existing) != _immutable_content(promotion):
                raise ValueError(
                    "an idempotent retrieval promotion retry must match the stored content"
                )
            return existing

    def retrieval_promotion_for(
        self, retrieval_batch_id: str, profile_id: ProfileId
    ) -> RetrievalPromotion | None:
        row = self._fetchone(
            """SELECT * FROM retrieval_promotion
                 WHERE retrieval_batch_id=%s AND profile_id=%s""",
            (retrieval_batch_id, profile_id),
        )
        return _promotion_from_row(row) if row is not None else None

    def retrieval_promotions_for_batch(
        self, retrieval_batch_id: str
    ) -> tuple[RetrievalPromotion, ...]:
        rows = self._fetchall(
            """SELECT * FROM retrieval_promotion
                 WHERE retrieval_batch_id=%s ORDER BY profile_id""",
            (retrieval_batch_id,),
        )
        return tuple(_promotion_from_row(row) for row in rows)

    def retrieval_promotions_for_rerun_batch(
        self, rerun_batch_id: str
    ) -> tuple[RetrievalPromotion, ...]:
        rows = self._fetchall(
            """SELECT * FROM retrieval_promotion
                 WHERE rerun_batch_id=%s ORDER BY profile_id""",
            (rerun_batch_id,),
        )
        return tuple(_promotion_from_row(row) for row in rows)

    def record_evidence_promotion(
        self,
        promotion_id: str,
        *,
        promoted_at: datetime,
        evidence_record_ids: tuple[str, ...],
    ) -> RetrievalPromotion:
        with self._write("research:retrieval-evidence-promotion"):
            try:
                self._conn.execute(
                    "SELECT public.retrieval_promotion_record_evidence(%s,%s,%s)",
                    (promotion_id, promoted_at, Jsonb(list(evidence_record_ids))),
                )
            except psycopg.errors.RaiseException as exc:
                # The SQL function owns the atomic check-and-set. Translate its closed
                # refusal surface so both stores satisfy the same public contract.
                raise ValueError(str(exc).splitlines()[0]) from exc
            row = self._fetchone(
                "SELECT * FROM retrieval_promotion WHERE promotion_id=%s", (promotion_id,)
            )
        assert row is not None
        return _promotion_from_row(row)


__all__ = ["RetrievalPromotionRepo"]
