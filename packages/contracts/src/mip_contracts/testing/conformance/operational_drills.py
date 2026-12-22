"""Shared drill-receipt read-back conformance for memory and PostgreSQL (#597 S4).

The release evidence publisher reads drill receipts back out of the store. The property
that makes that evidence worth publishing is that the read hides nothing: a ``failed``
drill comes back exactly as it was appended, and narrowing by ``kind_prefix`` narrows by
drill family only, never by outcome.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from mip_contracts.operational import DrillReceipt
from mip_contracts.source_chassis import EvidenceScope

from ._shared import StoreFactory

NOW = datetime(2026, 9, 10, 12, tzinfo=UTC)
_CORPUS_SHA = hashlib.sha256(b"drill-conformance-corpus").hexdigest()


def _receipt(marker: str, *, kind: str, outcome: str, offset: int) -> DrillReceipt:
    started = NOW + timedelta(minutes=offset)
    return DrillReceipt(
        receipt_id=f"drill-conformance-{marker}",
        drill_kind=kind,
        evidence_scope=EvidenceScope.fixture,
        evidence_ref=f"specs/evidence/epic-614/release/drills/{marker}.md",
        operator="release-drill-conformance",
        started_at=started,
        completed_at=started + timedelta(seconds=30),
        duration_seconds=30.0,
        outcome=outcome,
        corpus_rows=3,
        corpus_sha256=_CORPUS_SHA,
    )


def check_drill_receipts_read_back_every_outcome(factory: StoreFactory) -> None:
    """A failed drill is read back as failed, alongside its passing and indeterminate peers."""
    store = factory()
    appended = (
        _receipt("passed", kind="release-restore", outcome="passed", offset=0),
        _receipt("failed", kind="release-restore", outcome="failed", offset=1),
        _receipt("indeterminate", kind="release-restore", outcome="indeterminate", offset=2),
    )
    for row in appended:
        store.append_drill_receipt(row)

    read_back = store.drill_receipts()
    assert [row.receipt_id for row in read_back] == [row.receipt_id for row in appended], (
        "drill receipts must read back oldest first, with nothing dropped"
    )
    assert [row.outcome for row in read_back] == ["passed", "failed", "indeterminate"], (
        "a failed drill receipt must never be filtered out of the read model"
    )
    assert read_back == list(appended), "a drill receipt must round-trip unchanged"


def check_drill_receipts_narrow_by_kind_prefix_only(factory: StoreFactory) -> None:
    """``kind_prefix`` selects a drill family and still returns that family's failures."""
    store = factory()
    store.append_drill_receipt(
        _receipt("outage-failed", kind="review-outage-alternate", outcome="failed", offset=0)
    )
    store.append_drill_receipt(
        _receipt("restore-passed", kind="release-restore", outcome="passed", offset=1)
    )

    narrowed = store.drill_receipts(kind_prefix="review-outage-")
    assert [row.receipt_id for row in narrowed] == ["drill-conformance-outage-failed"]
    assert narrowed[0].outcome == "failed"
    assert store.drill_receipts(kind_prefix="no-such-family-") == []
    assert len(store.drill_receipts()) == 2


#: Both checks, for a caller that wants to parametrise over the pair.
#:
#: Deliberately *not* part of ``STORE_INVARIANT_CHECKS``: that tuple is also replayed as
#: the runtime ``operator`` principal by ``test_runtime_role_enforcement.py``, and
#: ``operational_drill_receipt``'s writer is ``orchestrator`` (WRITER_REGISTRY). Adding
#: these there would either fail that test or force a grant the operator must not hold.
DRILL_RECEIPT_CHECKS: tuple[Callable[[StoreFactory], None], ...] = (
    check_drill_receipts_read_back_every_outcome,
    check_drill_receipts_narrow_by_kind_prefix_only,
)

__all__ = [
    "DRILL_RECEIPT_CHECKS",
    "check_drill_receipts_read_back_every_outcome",
    "check_drill_receipts_narrow_by_kind_prefix_only",
]
