"""Review records, fail-closed transitions, and restart checks shared by all stores."""

from datetime import UTC, datetime

from pytest import raises

from mip_contracts.enums import RenderKind, RenderStatus
from mip_contracts.errors import IllegalRenderTransition
from mip_contracts.factual_projection import render_checksum
from mip_contracts.render import RenderDoc
from mip_contracts.render_review import ReviewDepth, ReviewVerdictRecord
from mip_contracts.store import FACTUAL_FALLBACK_ACTOR

from ._shared import _seeded


def check_review_verdict_integrity(factory):
    store, household = _seeded(factory)
    render_id = store.create_draft(RenderDoc(kind=RenderKind.dossier, household=household))
    store.transition(render_id, RenderStatus.review_pending, "assembler")
    checksum = render_checksum(store.render_doc(render_id))
    record = ReviewVerdictRecord(
        depth=ReviewDepth.factual_fallback,
        policy_key="fixture",
        policy_version="1",
        reviewer_class="deterministic",
        fallback_packet_checksum="a" * 64,
        projection_checksum=checksum,
        recorded_at=datetime.now(UTC),
    )
    store.record_review_verdict(render_id, record)
    store.record_review_verdict(render_id, record)
    assert store.review_verdict(render_id) == record
    assert store.render_status(render_id) is RenderStatus.review_pending
    with raises(IllegalRenderTransition, match="actor"):
        store.transition(
            render_id, RenderStatus.review_passed_fallback, "impostor", fallback_checksum=checksum
        )
    with raises(IllegalRenderTransition, match="checksum"):
        store.transition(
            render_id,
            RenderStatus.review_passed_fallback,
            FACTUAL_FALLBACK_ACTOR,
            fallback_checksum="b" * 64,
        )
    with raises(IllegalRenderTransition):
        store.transition(render_id, RenderStatus.review_passed, "model/reviewer")
    with raises(IllegalRenderTransition, match="actor"):
        store.transition(render_id, RenderStatus.review_passed, FACTUAL_FALLBACK_ACTOR)
    store.transition(
        render_id,
        RenderStatus.review_passed_fallback,
        FACTUAL_FALLBACK_ACTOR,
        fallback_checksum=checksum,
    )
    assert store.render_status(render_id) is RenderStatus.review_passed_fallback
    assert store.review_verdict(render_id) == record
    with raises(IllegalRenderTransition):
        store.record_review_verdict(
            render_id,
            ReviewVerdictRecord(
                depth=ReviewDepth.full,
                policy_key="tampered",
                policy_version="1",
                reviewer_class="remote_model",
                recorded_at=datetime.now(UTC),
            ),
        )

    held_id = store.create_draft(RenderDoc(kind=RenderKind.dossier, household=household))
    store.transition(held_id, RenderStatus.review_pending, "assembler")
    held = ReviewVerdictRecord(
        depth=ReviewDepth.held,
        policy_key="fixture",
        policy_version="1",
        reviewer_class="deterministic",
        held_reason="outage",
        recorded_at=datetime.now(UTC),
    )
    store.record_review_verdict(held_id, held)
    store.transition(held_id, RenderStatus.review_held, "gates")
    with raises(IllegalRenderTransition):
        store.transition(held_id, RenderStatus.delivered, "delivery")
    store.transition(held_id, RenderStatus.review_pending, "assembler")
    assert store.review_verdict(held_id) is None
    full = ReviewVerdictRecord(
        depth=ReviewDepth.full,
        policy_key="fixture",
        policy_version="1",
        reviewer_class="remote_model",
        recorded_at=datetime.now(UTC),
    )
    store.record_review_verdict(held_id, full)
    store.transition(held_id, RenderStatus.review_passed, "model/reviewer")
    assert store.review_verdict(held_id) == full
