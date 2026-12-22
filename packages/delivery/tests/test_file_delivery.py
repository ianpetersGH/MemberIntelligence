"""Delivery = write the md to ``./out/`` and drive ``review_passed -> delivered``.

The state machine is the point. Everything else here asserts an absence: no channel but a
file, no method that takes an address, no send path to a subject (Tech §9, F9.7).
"""

from __future__ import annotations

from datetime import date, datetime

import pytest

from mip_contracts.enums import RenderKind, RenderStatus
from mip_contracts.errors import DeliveryFailed, IllegalRenderTransition, NotInMVP
from mip_contracts.ids import ChannelRef, EventId, HouseholdId, PersonId, RenderId
from mip_contracts.render import AlertPayload, DeliveryReceipt, RenderDoc
from mip_contracts.testing.conformance import check_delivery_conformance
from mip_contracts.testing.golden import HH_JORDAN
from mip_contracts.testing.memory_store import InMemoryStore
from mip_delivery import (
    DEFAULT_OUTPUT_DIR,
    FILE_CHANNEL,
    DossierBody,
    FileDelivery,
    check_recipient,
)

MARKDOWN = "# Jordan Vale Household — B · E 61/100 · C 27% · promising_thin\n"


def body(household: HouseholdId = HH_JORDAN) -> DossierBody:
    return DossierBody(household=household, markdown=MARKDOWN, generated_on=date(2026, 7, 30))


def passed_render(store: InMemoryStore, household: HouseholdId = HH_JORDAN) -> RenderId:
    """Walk a render row to ``review_passed`` the way ``assembler`` + ``gates`` will."""
    render_id = store.create_draft(RenderDoc(kind=RenderKind.dossier, household=household))
    store.transition(render_id, RenderStatus.review_pending, by="assembler")
    store.transition(render_id, RenderStatus.review_passed, by="gates")
    return render_id


# --------------------------------------------------------------------------------------
# Conformance
# --------------------------------------------------------------------------------------


def test_delivery_conformance(tmp_path) -> None:
    store = InMemoryStore()
    delivery = FileDelivery(store, output_dir=tmp_path)
    render_id = RenderId("render-conformance")
    # Test scaffolding: place a review-passed row under the id the suite uses.
    store.renders[render_id] = (
        RenderDoc(kind=RenderKind.dossier, household=HH_JORDAN),
        RenderStatus.review_passed,
    )
    delivery.stage(render_id, body())
    check_delivery_conformance(delivery)


# --------------------------------------------------------------------------------------
# The file
# --------------------------------------------------------------------------------------


def test_the_dossier_lands_in_out_named_for_household_and_date(tmp_path) -> None:
    store = InMemoryStore()
    delivery = FileDelivery(store, output_dir=tmp_path / "out")
    render_id = passed_render(store)
    delivery.stage(render_id, body())

    receipt = delivery.deliver(render_id)

    written = tmp_path / "out" / "hh-jordan-vale-2026-07-30.md"
    assert written.read_text(encoding="utf-8") == MARKDOWN
    assert isinstance(receipt, DeliveryReceipt)
    assert receipt.channel == "file"
    assert store.render_status(render_id) is RenderStatus.delivered
    assert delivery.body_refs[render_id] == str(written)
    assert not list((tmp_path / "out").glob("*.part")), "no partial file is left behind"


def test_the_default_output_dir_is_out() -> None:
    assert DEFAULT_OUTPUT_DIR == "./out"
    assert FILE_CHANNEL == "file"


def test_delivery_refuses_anything_but_review_passed_and_leaves_no_file(tmp_path) -> None:
    """Nothing surfaces without a passed review (Tech §6) — and a render that may not
    surface must not leave an artefact on disk either."""
    store = InMemoryStore()
    delivery = FileDelivery(store, output_dir=tmp_path / "out")
    render_id = store.create_draft(RenderDoc(kind=RenderKind.dossier, household=HH_JORDAN))
    delivery.stage(render_id, body())

    with pytest.raises(IllegalRenderTransition):
        delivery.deliver(render_id)

    assert list((tmp_path / "out").iterdir()) == []
    assert store.render_status(render_id) is RenderStatus.draft
    assert delivery.receipts == []


def test_redelivery_is_refused_by_the_state_machine(tmp_path) -> None:
    store = InMemoryStore()
    delivery = FileDelivery(store, output_dir=tmp_path)
    render_id = passed_render(store)
    delivery.stage(render_id, body())
    delivery.deliver(render_id)
    with pytest.raises(IllegalRenderTransition):
        delivery.deliver(render_id)


def test_delivery_never_composes_content(tmp_path) -> None:
    """``delivery`` transports; ``assembler`` composes (Architecture B.14)."""
    store = InMemoryStore()
    delivery = FileDelivery(store, output_dir=tmp_path)
    render_id = passed_render(store)
    with pytest.raises(DeliveryFailed) as caught:
        delivery.deliver(render_id)
    assert caught.value.retryable is False


def test_the_appearance_timestamp_is_recorded(tmp_path) -> None:
    """FR5/F7.1: the system's job is timestamps, not advocacy."""
    store = InMemoryStore()
    delivery = FileDelivery(store, output_dir=tmp_path, outcomes=store)
    render_id = passed_render(store)
    delivery.stage(render_id, body())
    delivery.deliver(render_id)
    assert [(hh, rid) for hh, rid, _ in store.appearances] == [(HH_JORDAN, render_id)]
    assert isinstance(store.appearances[0][2], datetime)


# --------------------------------------------------------------------------------------
# The absences (F9.7, Tech §9)
# --------------------------------------------------------------------------------------


def test_there_is_no_transport_but_a_file(tmp_path) -> None:
    store = InMemoryStore()
    delivery = FileDelivery(store, output_dir=tmp_path)
    render_id = passed_render(store)
    delivery.stage(render_id, body())
    with pytest.raises(DeliveryFailed, match="no transport exists"):
        delivery.deliver(render_id, ChannelRef("email"))
    assert store.render_status(render_id) is RenderStatus.review_passed


def test_no_method_on_the_delivery_surface_takes_an_address() -> None:
    """The structural fact: no send path to any subject exists in code (Tech §9)."""
    surface = {name for name in dir(FileDelivery) if not name.startswith("_")}
    assert not surface & {"send", "send_email", "email", "notify", "contact"}
    assert surface == {"deliver", "push_alert", "stage", "staged"}


def test_the_recipient_allowlist_hard_fails() -> None:
    """There is no send path to any subject anywhere in this system (F9.7)."""
    from mip_contracts.errors import RecipientNotAllowed

    check_recipient("mina@example.com", ("mina@example.com", "operator@example.com"))
    with pytest.raises(RecipientNotAllowed):
        check_recipient("prospect@example.com", ("mina@example.com",))


def test_the_allowlist_travels_with_the_delivery_service(tmp_path) -> None:
    delivery = FileDelivery(InMemoryStore(), output_dir=tmp_path, recipient_allowlist=("operator",))
    assert delivery.recipient_allowlist == ("operator",)


def test_push_alert_arrives_with_the_fast_lane(tmp_path) -> None:
    delivery = FileDelivery(InMemoryStore(), output_dir=tmp_path)
    with pytest.raises(NotInMVP):
        delivery.push_alert(AlertPayload(event_id=EventId("e-1"), person=PersonId("p-1")))
