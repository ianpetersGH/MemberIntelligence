"""Primary-store ledger contracts for retrieval promotion (issue #525 S3.2).

The retrieval database remains an isolated, read-only input to the bridge. These rows are
the durable primary-store receipt saying what one retrieval batch did for one profile.
All fields are immutable except the one-time evidence-promotion receipt.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from .ids import HouseholdId, PersonId, ProfileId, RunId

RetrievalPromotionDisposition = Literal[
    "anchored",
    "conflicting",
    "no_anchor",
    "unconfirmed",
    "already_confirmed",
    "independently_confirmed",
]

_PROMOTION_ID_RE = re.compile(r"^promotion-[0-9a-f]{24}$")


def derive_retrieval_promotion_id(retrieval_batch_id: str, profile_id: str) -> str:
    """Return the stable identity for one (retrieval batch, profile) promotion."""

    payload = json.dumps(
        [str(retrieval_batch_id), str(profile_id)],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return f"promotion-{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:24]}"


class RetrievalPromotion(BaseModel):
    """Append-only disposition for one profile in one finished retrieval batch."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    promotion_id: str = Field(pattern=r"^promotion-[0-9a-f]{24}$")
    retrieval_batch_id: str = Field(min_length=1)
    retrieval_call_ids: tuple[str, ...] = Field(min_length=1)
    household_id: HouseholdId
    person_id: PersonId
    profile_id: ProfileId
    disposition: RetrievalPromotionDisposition
    reasons: tuple[str, ...] = ()
    anchor_ids: tuple[str, ...] = ()
    retrieval_run_id: RunId | None = None
    rerun_batch_id: str | None = None
    promoted_at: AwareDatetime
    evidence_promoted_at: AwareDatetime | None = None
    evidence_record_ids: tuple[str, ...] = ()

    @model_validator(mode="before")
    @classmethod
    def _derived_id(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        batch_id = str(data.get("retrieval_batch_id", ""))
        profile_id = str(data.get("profile_id", ""))
        expected = derive_retrieval_promotion_id(batch_id, profile_id)
        supplied = data.get("promotion_id")
        if supplied is None:
            return {**data, "promotion_id": expected}
        if not _PROMOTION_ID_RE.fullmatch(str(supplied)) or supplied != expected:
            raise ValueError(
                f"promotion_id mismatch: expected {expected} for "
                f"({batch_id}, {profile_id}), got {supplied}"
            )
        return data

    @model_validator(mode="after")
    def _shape(self) -> RetrievalPromotion:
        if (self.disposition in {"anchored", "independently_confirmed"}) != bool(self.anchor_ids):
            raise ValueError(
                "anchor-bearing dispositions require anchor_ids, and only they may carry them"
            )
        if self.evidence_promoted_at is None and self.evidence_record_ids:
            raise ValueError("evidence_record_ids require evidence_promoted_at")
        return self


__all__ = [
    "RetrievalPromotion",
    "RetrievalPromotionDisposition",
    "derive_retrieval_promotion_id",
]
