"""Contracts for the primary-store retrieval promotion receipt (#525 S3.2)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.retrieval_promotion import (
    RetrievalPromotion,
    derive_retrieval_promotion_id,
)

NOW = datetime(2026, 9, 3, 12, tzinfo=UTC)


def _promotion(**updates: object) -> RetrievalPromotion:
    data: dict[str, object] = {
        "retrieval_batch_id": "retrieval-batch-525",
        "retrieval_call_ids": ("call-1", "call-2"),
        "household_id": HouseholdId("hh-525"),
        "person_id": PersonId("person-525"),
        "profile_id": ProfileId("profile-525"),
        "disposition": "anchored",
        "anchor_ids": ("anchor-000000000000000000000525",),
        "promoted_at": NOW,
    }
    data.update(updates)
    return RetrievalPromotion.model_validate(data)


def test_promotion_id_is_structural_and_deterministic() -> None:
    promotion = _promotion()
    assert promotion.promotion_id == derive_retrieval_promotion_id(
        promotion.retrieval_batch_id, str(promotion.profile_id)
    )
    with pytest.raises(ValidationError, match="promotion_id mismatch"):
        _promotion(promotion_id="promotion-000000000000000000000000")


def test_anchor_bearing_disposition_shape_is_closed() -> None:
    with pytest.raises(ValidationError, match="anchor-bearing dispositions require"):
        _promotion(anchor_ids=())
    with pytest.raises(ValidationError, match="anchor-bearing dispositions require"):
        _promotion(disposition="no_anchor")
    independent = _promotion(disposition="independently_confirmed")
    assert independent.anchor_ids
    with pytest.raises(ValidationError, match="anchor-bearing dispositions require"):
        _promotion(disposition="independently_confirmed", anchor_ids=())


def test_evidence_ids_require_the_one_time_receipt_timestamp() -> None:
    with pytest.raises(ValidationError, match="evidence_record_ids require"):
        _promotion(evidence_record_ids=("evidence-1",))
