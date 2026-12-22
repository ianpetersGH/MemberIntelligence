from datetime import UTC, datetime

import pytest

from mip_contracts.enums import RenderKind, RenderStatus
from mip_contracts.errors import IllegalRenderTransition
from mip_contracts.factual_projection import render_checksum
from mip_contracts.render import RenderDoc
from mip_contracts.render_review import ReviewDepth, ReviewVerdictRecord
from mip_contracts.store import FACTUAL_FALLBACK_ACTOR
from mip_contracts.testing.conformance._shared import _seeded
from mip_contracts.testing.conformance.review_verdicts import check_review_verdict_integrity


@pytest.mark.postgres
def test_fallback_actor_and_verdict_integrity_postgres(pg_store):
    check_review_verdict_integrity(lambda: pg_store)


@pytest.mark.postgres
def test_raw_sql_fallback_requires_record_actor_and_exact_unicode_document(pg_store):
    store, household = _seeded(lambda: pg_store)
    render_id = store.create_draft(
        RenderDoc(kind=RenderKind.dossier, household=household, title="Café — 家庭")
    )
    store.transition(render_id, RenderStatus.review_pending, "assembler")
    with pytest.raises(IllegalRenderTransition), store._write(FACTUAL_FALLBACK_ACTOR):
        store._conn.execute(
            "UPDATE render SET status='review_passed_fallback' WHERE render_id=%s", (render_id,)
        )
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
    with pytest.raises(IllegalRenderTransition, match="actor"), store._write("impostor"):
        store._conn.execute(
            "UPDATE render SET status='review_passed_fallback' WHERE render_id=%s", (render_id,)
        )
    store.transition(
        render_id,
        RenderStatus.review_passed_fallback,
        FACTUAL_FALLBACK_ACTOR,
        fallback_checksum=checksum,
    )
    with pytest.raises(IllegalRenderTransition, match="checksum"), store._write("assembler"):
        store._conn.execute(
            "UPDATE render SET doc=jsonb_set(doc,'{title}','\"tampered\"') WHERE render_id=%s",
            (render_id,),
        )


@pytest.mark.postgres
def test_held_row_cannot_be_delivered_by_raw_sql(pg_store):
    store, household = _seeded(lambda: pg_store)
    render_id = store.create_draft(RenderDoc(kind=RenderKind.dossier, household=household))
    store.transition(render_id, RenderStatus.review_pending, "assembler")
    store.record_review_verdict(
        render_id,
        ReviewVerdictRecord(
            depth=ReviewDepth.held,
            policy_key="fixture",
            policy_version="1",
            reviewer_class="deterministic",
            held_reason="outage",
            recorded_at=datetime.now(UTC),
        ),
    )
    store.transition(render_id, RenderStatus.review_held, "gates")
    with pytest.raises(IllegalRenderTransition), store._write("delivery"):
        store._conn.execute("UPDATE render SET status='delivered' WHERE render_id=%s", (render_id,))
