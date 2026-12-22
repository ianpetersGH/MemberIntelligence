"""Shared persisted-review invariants, enforced by each store implementation."""

from .enums import RenderStatus
from .errors import IllegalRenderTransition
from .factual_projection import render_checksum
from .render import RenderDoc
from .render_review import ReviewDepth, ReviewVerdictRecord
from .store import FACTUAL_FALLBACK_ACTOR


def validate_review_transition(
    doc: RenderDoc,
    to: RenderStatus,
    by: str,
    record: ReviewVerdictRecord | None,
    fallback_checksum: str | None,
) -> None:
    if (
        to is RenderStatus.delivered
        and record is not None
        and record.depth is ReviewDepth.factual_fallback
        and record.projection_checksum != render_checksum(doc)
    ):
        raise IllegalRenderTransition(
            "delivered fallback must match its persisted projection checksum"
        )
    if to is RenderStatus.review_passed and by == FACTUAL_FALLBACK_ACTOR:
        raise IllegalRenderTransition("fallback actor cannot grant a full review")
    if to is RenderStatus.review_passed_fallback:
        if by != FACTUAL_FALLBACK_ACTOR:
            raise IllegalRenderTransition("fallback transition requires the fallback actor")
        if record is None or record.depth is not ReviewDepth.factual_fallback:
            raise IllegalRenderTransition("fallback transition requires a factual verdict")
        if (
            fallback_checksum != render_checksum(doc)
            or record.projection_checksum != fallback_checksum
        ):
            raise IllegalRenderTransition(
                "fallback projection checksum does not match stored document"
            )
    expected = {
        RenderStatus.review_passed: {ReviewDepth.full, ReviewDepth.alternate},
        RenderStatus.review_passed_fallback: {ReviewDepth.factual_fallback},
        RenderStatus.review_held: {ReviewDepth.held},
        RenderStatus.draft: {ReviewDepth.full, ReviewDepth.alternate},
    }
    if to is RenderStatus.review_held and record is None:
        raise IllegalRenderTransition("held transition requires a held verdict")
    if record is not None and to in expected and record.depth not in expected[to]:
        raise IllegalRenderTransition("review verdict depth disagrees with transition")


def validate_review_record(
    doc: RenderDoc,
    status: RenderStatus,
    existing: ReviewVerdictRecord | None,
    record: ReviewVerdictRecord,
) -> None:
    if existing == record:
        return
    if existing is not None:
        raise IllegalRenderTransition("recorded review verdict is immutable")
    if status is not RenderStatus.review_pending:
        raise IllegalRenderTransition("review verdict requires review_pending")
    if (
        record.depth is ReviewDepth.factual_fallback
        and record.projection_checksum != render_checksum(doc)
    ):
        raise IllegalRenderTransition("fallback verdict checksum does not match stored document")
