"""The adversarial render review payloads (F8.2, Phase 3 step 3.1).

These live in ``contracts`` rather than in ``gates`` for the same reason
:class:`~mip_contracts.research.ResearchTaskPayload` does: ``llm`` enforces its task
kinds *by type* (Architecture B.3) and may not import ``gates``. A payload type that only
one side can name forces the other side to guess — by class name, by duck typing — and a
guess is not an enforcement.

``RenderRejectCode`` is a ``Literal`` over the render half of the frozen
:data:`~mip_contracts.gates.GATE_REJECT_CODES` registry, exactly as ``ResearchRejectCode``
is for the research half: the schema is the validation, so a model cannot invent a reject
code and have it persisted as though the system had defined it. Rejection reasons feed the
reviewer loop (F8.6); a free-text code would make that record unauditable.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .dossier_prose import ResolvedSlotRow
from .enums import IdentityStatus, TaskKind
from .ids import HouseholdId, ModelRef, PersonId, ProviderCallId, RenderId
from .render import RenderDoc

#: The four document-visible render-review codes. Machine-state codes
#: (``render_below_confirmed_identity``, ``render_illegal_state``,
#: ``gate_not_implemented``) are absent because they are not the reviewer's to return.
#: Historical verdict reasons remain readable through the generic ``RejectReason`` /
#: ``PersistedRejectReason`` contracts; no ``RenderReviewResponse`` is persisted.
RenderRejectCode = Literal[
    "sentence_ungrounded",
    "sentence_value_mismatch",
    "render_missing_source_or_date",
    "render_contains_recommended_action",
]

_CHECKSUM_PATTERN = r"^[0-9a-f]{64}$"


def _content_checksum(document: object) -> str:
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


class ReviewDepth(StrEnum):
    """How far an accepted review progressed, or why it did not surface."""

    full = "full"
    alternate = "alternate"
    factual_fallback = "factual_fallback"
    held = "held"


class ReviewFailureClass(StrEnum):
    """Closed operational and deterministic failure classes for review attempts."""

    outage = "outage"
    timeout = "timeout"
    malformed_response = "malformed_response"
    refusal = "refusal"
    route_forbidden = "route_forbidden"
    evidence_failure = "evidence_failure"


class ReviewAttempt(BaseModel):
    """One review rung, shaped to reconcile with its provider call-log row."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task: TaskKind
    model: ModelRef
    rung_index: int = Field(ge=0)
    outcome: Literal["passed", "rejected", "failed"]
    failure_class: ReviewFailureClass | None = None
    error_code: str | None = None
    provider_call_id: ProviderCallId | None = None
    duration_ms: int = Field(ge=0)


class ReviewVerdictRecord(BaseModel):
    """Immutable terminal review history stored beside a render."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    depth: ReviewDepth
    policy_key: str
    policy_version: str
    attempts: tuple[ReviewAttempt, ...] = ()
    reviewer_class: Literal["remote_model", "local_model", "deterministic"]
    fallback_packet_checksum: str | None = Field(default=None, pattern=_CHECKSUM_PATTERN)
    projection_checksum: str | None = Field(default=None, pattern=_CHECKSUM_PATTERN)
    held_reason: str | None = None
    excluded_line_count: int = Field(default=0, ge=0)
    recorded_at: datetime
    content_checksum: str = Field(default="", pattern=r"^$|^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _terminal_fields_match_depth(self) -> ReviewVerdictRecord:
        factual = self.depth is ReviewDepth.factual_fallback
        held = self.depth is ReviewDepth.held
        if (self.fallback_packet_checksum is not None) is not factual:
            raise ValueError("fallback_packet_checksum is required iff depth is factual_fallback")
        if (self.projection_checksum is not None) is not factual:
            raise ValueError("projection_checksum is required iff depth is factual_fallback")
        if (self.held_reason is not None) is not held:
            raise ValueError("held_reason is required iff depth is held")
        document = self.model_dump(mode="json", exclude={"content_checksum"})
        expected = _content_checksum(document)
        if not self.content_checksum:
            object.__setattr__(self, "content_checksum", expected)
        elif self.content_checksum != expected:
            raise ValueError("review verdict content checksum mismatch")
        return self


class FallbackFact(BaseModel):
    """One source-backed fact eligible for the restricted factual fallback."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    section: str
    slot: str
    text: str
    source_url: str
    source_title: str
    source_date: str
    provenance: str
    person_id: PersonId | None = None
    source_event_id: str | None = None
    note_qualification_ref: str | None = None
    uncertainty: Literal["confirmed", "contradicted", "absent"]

    @model_validator(mode="after")
    def _staff_note_is_qualified(self) -> FallbackFact:
        normalized = self.provenance.strip().lower().replace("-", "_").replace(" ", "_")
        is_staff_note = normalized == "staff_note" or normalized.startswith("staff_note:")
        if (self.note_qualification_ref is not None) is not is_staff_note:
            raise ValueError("note_qualification_ref is required iff provenance is a staff note")
        return self


class ExcludedLine(BaseModel):
    """A draft line excluded from a factual fallback, with its deterministic reason."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    line_ref: str
    reason_code: str


class FactualFallbackPacket(BaseModel):
    """Checksummed source draft and deterministic fallback-selection result."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    render_id: RenderId
    household: HouseholdId
    facts: tuple[FallbackFact, ...] = ()
    excluded: tuple[ExcludedLine, ...] = ()
    built_from_assertions: tuple[str, ...] = ()
    suite_version: str
    content_checksum: str = Field(default="", pattern=r"^$|^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _packet_is_checksummed(self) -> FactualFallbackPacket:
        document = self.model_dump(mode="json", exclude={"content_checksum"})
        expected = _content_checksum(document)
        if not self.content_checksum:
            object.__setattr__(self, "content_checksum", expected)
        elif self.content_checksum != expected:
            raise ValueError("factual fallback packet content checksum mismatch")
        return self


class ReviewEvidencePacket(BaseModel):
    """Store-built evidence sent only to a same-model, separate-context reviewer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    slots: tuple[ResolvedSlotRow, ...] = ()
    identity_status: IdentityStatus
    built_by: Literal["store"] = "store"


class RenderReviewRequest(BaseModel):
    """What the adversarial reviewer is shown: the rubric and the assembled document.

    A separate-model reviewer receives only the document and rubric. A reviewer qualified
    for same-model separate-context independence may additionally receive the typed,
    store-built evidence packet — never a snapshot, scores, or raw vault notes.
    """

    model_config = ConfigDict(extra="forbid")

    rubric: str
    doc: RenderDoc
    evidence: ReviewEvidencePacket | None = None


class RenderReviewResponse(BaseModel):
    """Pass/fail plus the document-visible F8.2 dimensions.

    ``grounding_ok`` and ``identity_discipline_ok`` are blocking; ``tone_ok`` and
    ``unknowns_complete`` are recorded as advisory, the same split the research reviewer
    already makes. This response has no below-Confirmed identity field: the reviewer sees
    only the document, while the deterministic assertion sees the authoritative context.
    """

    model_config = ConfigDict(extra="forbid")

    passed: bool
    grounding_ok: bool = True
    #: Retained for response compatibility; narrowed to the document-visible same-person
    #: mixing question. It never represents or re-checks the hidden identity status.
    identity_discipline_ok: bool = True
    tone_ok: bool = True
    unknowns_complete: bool = True
    reasons: list[RenderRejectCode] = Field(default_factory=list)
    notes: str = ""


__all__ = [
    "ExcludedLine",
    "FallbackFact",
    "FactualFallbackPacket",
    "RenderRejectCode",
    "RenderReviewRequest",
    "RenderReviewResponse",
    "ReviewAttempt",
    "ReviewDepth",
    "ReviewEvidencePacket",
    "ReviewFailureClass",
    "ReviewVerdictRecord",
]
