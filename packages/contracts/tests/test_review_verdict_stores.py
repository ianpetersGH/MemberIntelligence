from datetime import UTC, datetime

import pytest

from mip_contracts.enums import RenderKind, RenderStatus
from mip_contracts.errors import IllegalRenderTransition
from mip_contracts.factual_projection import render_checksum
from mip_contracts.render import RenderDoc
from mip_contracts.render_integrity import validate_review_transition
from mip_contracts.render_review import ReviewDepth, ReviewVerdictRecord
from mip_contracts.testing.conformance.review_verdicts import check_review_verdict_integrity
from mip_contracts.testing.memory_store import InMemoryStore, _LegacyInMemoryStore


@pytest.mark.parametrize("factory", [InMemoryStore, _LegacyInMemoryStore])
def test_fallback_actor_and_verdict_integrity(factory):
    check_review_verdict_integrity(factory)


def test_delivery_rechecks_persisted_projection_checksum_after_restart():
    doc = RenderDoc(kind=RenderKind.dossier)
    record = ReviewVerdictRecord(
        depth=ReviewDepth.factual_fallback,
        policy_key="fixture",
        policy_version="1",
        reviewer_class="deterministic",
        fallback_packet_checksum="a" * 64,
        projection_checksum=render_checksum(doc),
        recorded_at=datetime.now(UTC),
    )
    restored = ReviewVerdictRecord.model_validate_json(record.model_dump_json())
    doc.title = "tampered after review"
    with pytest.raises(IllegalRenderTransition, match="checksum"):
        validate_review_transition(doc, RenderStatus.delivered, "delivery", restored, None)
