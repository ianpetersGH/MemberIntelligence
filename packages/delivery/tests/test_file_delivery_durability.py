"""Phase 7.8 delivery recovery and receipt truth tests."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from mip_contracts.enums import RenderKind, RenderStatus
from mip_contracts.ids import EventId, HouseholdId, RenderId
from mip_contracts.render import DeliveryManifest, RenderDoc
from mip_contracts.testing.golden import HH_JORDAN
from mip_contracts.testing.memory_store import InMemoryStore
from mip_delivery import (
    DossierBody,
    EmailDelivery,
    FileDelivery,
    RecordingSmtpTransport,
    reconcile_file_delivery,
)

AT = datetime(2026, 8, 4, 12, tzinfo=UTC)


def _passed_render(store: InMemoryStore, household: HouseholdId = HH_JORDAN) -> RenderId:
    render_id = store.create_draft(RenderDoc(kind=RenderKind.dossier, household=household))
    store.transition(render_id, RenderStatus.review_pending, by="assembler")
    store.transition(render_id, RenderStatus.review_passed, by="gates")
    return render_id


def _body() -> DossierBody:
    return DossierBody(
        household=HH_JORDAN,
        markdown="# dossier\n",
        html="<h1>dossier</h1>",
        pdf=b"%PDF-1.7 dossier",
        generated_on=date(2026, 8, 4),
    )


def _fail_replace(monkeypatch: pytest.MonkeyPatch, failure_index: int) -> None:
    real_replace = Path.replace
    calls = 0

    def replace(path: Path, target: str | Path) -> Path:
        nonlocal calls
        if calls == failure_index:
            calls += 1
            raise OSError(f"injected rename failure {failure_index}")
        calls += 1
        return real_replace(path, target)

    monkeypatch.setattr(Path, "replace", replace)


@pytest.mark.parametrize("failure_point", ("rename-0", "rename-1", "rename-2", "transition"))
def test_crash_after_each_rename_is_reconcilable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_point: str
) -> None:
    store = InMemoryStore()
    render_id = _passed_render(store)
    delivery = FileDelivery(store, output_dir=tmp_path, clock=lambda: AT)
    delivery.stage(render_id, _body())

    if failure_point.startswith("rename"):
        _fail_replace(monkeypatch, int(failure_point.rsplit("-", 1)[1]))
    else:
        original_transition = store.transition
        failed = False

        def transition(*args, **kwargs):
            nonlocal failed
            if not failed and args[1] is RenderStatus.delivered:
                failed = True
                raise OSError("injected transition failure")
            return original_transition(*args, **kwargs)

        monkeypatch.setattr(store, "transition", transition)

    with pytest.raises(OSError):
        delivery.deliver(render_id)

    report = reconcile_file_delivery(
        store, output_dir=tmp_path, dry_run=False, now=AT + timedelta(minutes=6)
    )
    assert not report.errors
    if failure_point == "transition":
        assert report.finalized == (f"render:{render_id}:file",)
        assert store.render_status(render_id) is RenderStatus.delivered
    else:
        assert report.unwound == (f"render:{render_id}:file",)
        assert store.render_status(render_id) is RenderStatus.review_passed
        delivery.stage(render_id, _body())
        delivery.deliver(render_id)
        assert store.render_status(render_id) is RenderStatus.delivered


def test_no_delivered_state_without_all_artifacts_on_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = InMemoryStore()
    render_id = _passed_render(store)
    delivery = FileDelivery(store, output_dir=tmp_path, clock=lambda: AT)
    delivery.stage(render_id, _body())
    _fail_replace(monkeypatch, 1)

    with pytest.raises(OSError):
        delivery.deliver(render_id)

    assert store.render_status(render_id) is RenderStatus.review_passed
    assert store.delivery_receipt(f"render:{render_id}:file") is None
    assert len(list(tmp_path.glob("*.html"))) <= 1


def test_reconcile_finalizes_complete_publishes_and_unwinds_partial_ones(tmp_path: Path) -> None:
    partial_store = InMemoryStore()
    partial_id = _passed_render(partial_store)
    partial = FileDelivery(partial_store, output_dir=tmp_path / "partial", clock=lambda: AT)
    partial.stage(partial_id, _body())
    real_replace = Path.replace
    calls = 0

    def fail_after_one(path: Path, target: str | Path) -> Path:
        nonlocal calls
        if calls == 1:
            raise OSError("crash")
        calls += 1
        return real_replace(path, target)

    original_replace = Path.replace
    try:
        Path.replace = fail_after_one  # type: ignore[method-assign]
        with pytest.raises(OSError):
            partial.deliver(partial_id)
    finally:
        Path.replace = original_replace  # type: ignore[method-assign]
    partial_report = reconcile_file_delivery(
        partial_store, output_dir=tmp_path / "partial", dry_run=False, now=AT + timedelta(minutes=6)
    )
    assert partial_report.unwound == (f"render:{partial_id}:file",)
    assert partial_store.render_status(partial_id) is RenderStatus.review_passed

    complete_store = InMemoryStore()
    complete_id = _passed_render(complete_store)
    complete = FileDelivery(complete_store, output_dir=tmp_path / "complete", clock=lambda: AT)
    complete.stage(complete_id, _body())
    original_transition = complete_store.transition
    failed = False

    def fail_transition(*args, **kwargs):
        nonlocal failed
        if not failed and args[1] is RenderStatus.delivered:
            failed = True
            raise OSError("crash")
        return original_transition(*args, **kwargs)

    complete_store.transition = fail_transition  # type: ignore[method-assign]
    with pytest.raises(OSError):
        complete.deliver(complete_id)
    complete_store.transition = original_transition  # type: ignore[method-assign]
    complete_report = reconcile_file_delivery(
        complete_store,
        output_dir=tmp_path / "complete",
        dry_run=False,
        now=AT + timedelta(minutes=6),
    )
    assert complete_report.finalized == (f"render:{complete_id}:file",)
    assert complete_store.render_status(complete_id) is RenderStatus.delivered


def test_unapproved_render_never_has_an_artifact_at_a_final_path(tmp_path: Path) -> None:
    store = InMemoryStore()
    render_id = store.create_draft(RenderDoc(kind=RenderKind.dossier, household=HH_JORDAN))
    delivery = FileDelivery(store, output_dir=tmp_path, clock=lambda: AT)
    delivery.stage(render_id, _body())

    with pytest.raises(Exception):
        delivery.deliver(render_id)

    assert store.render_status(render_id) is RenderStatus.draft
    assert list(tmp_path.glob("*.md")) == []
    assert list(tmp_path.glob("*.html")) == []
    assert list(tmp_path.glob("*.pdf")) == []


def test_retry_after_reconcile_delivers_exactly_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = InMemoryStore()
    render_id = _passed_render(store)
    delivery = FileDelivery(store, output_dir=tmp_path, outcomes=store, clock=lambda: AT)
    delivery.stage(render_id, _body())
    _fail_replace(monkeypatch, 0)
    with pytest.raises(OSError):
        delivery.deliver(render_id)
    reconcile_file_delivery(
        store, output_dir=tmp_path, dry_run=False, now=AT + timedelta(minutes=6)
    )
    delivery.stage(render_id, _body())
    receipt = delivery.deliver(render_id)

    assert store.delivery_receipt(f"render:{render_id}:file") == receipt
    assert len(store.appearances) == 1
    assert len(list(tmp_path.glob("*.md"))) == 1


def test_smtp_accepted_but_receipt_missing_is_recovered() -> None:
    store = InMemoryStore()
    render_id = _passed_render(store)
    delivery_key = f"render:{render_id}:email"
    claim = store.claim_delivery(
        delivery_key, render_id=render_id, channel="email", event_id=None, now=AT, lease_seconds=300
    )
    assert claim is not None
    store.prepare_delivery(
        delivery_key,
        claim.claim_token or "",
        DeliveryManifest(delivery_key=delivery_key, render_id=render_id, households=(HH_JORDAN,)),
    )
    store.mark_delivery_accepted(
        delivery_key,
        claim.claim_token or "",
        transport_message_id="<accepted@example>",
        accepted_at=AT,
    )

    recovered = EmailDelivery(
        store,
        transport=RecordingSmtpTransport(),
        outcomes=store,
        clock=lambda: AT + timedelta(minutes=1),
    )

    assert recovered.receipts[0].transport_message_id == "<accepted@example>"
    assert recovered.transport.sent_messages == []
    assert store.render_status(render_id) is RenderStatus.delivered
    assert store.delivery_receipt(delivery_key) is not None
    assert len(store.appearances) == 1


def test_smtp_accepted_alert_crash_recovers_without_recording_an_appearance() -> None:
    store = InMemoryStore()
    render_id = store.create_draft(
        RenderDoc(kind=RenderKind.alert, household=HH_JORDAN), actor="assembler"
    )
    store.transition(render_id, RenderStatus.review_pending, by="assembler")
    store.transition(render_id, RenderStatus.review_passed, by="gates")
    event_id = EventId("event-accepted-alert")
    delivery_key = f"alert:{event_id}:email"
    claim = store.claim_delivery(
        delivery_key,
        render_id=render_id,
        channel="email",
        event_id=event_id,
        now=AT,
        lease_seconds=300,
    )
    assert claim is not None and claim.claim_token is not None
    store.prepare_delivery(
        delivery_key,
        claim.claim_token,
        DeliveryManifest(delivery_key=delivery_key, render_id=render_id, households=(HH_JORDAN,)),
    )
    store.mark_delivery_accepted(
        delivery_key,
        claim.claim_token,
        transport_message_id="<accepted-alert@example>",
        accepted_at=AT,
    )

    recovered = EmailDelivery(
        store,
        transport=RecordingSmtpTransport(),
        outcomes=store,
        clock=lambda: AT + timedelta(minutes=1),
    )

    assert recovered.receipts[0].event_id == event_id
    assert recovered.transport.sent_messages == []
    assert store.render_status(render_id) is RenderStatus.delivered
    assert store.delivery_receipt(delivery_key) is not None
    assert store.appearances == []
