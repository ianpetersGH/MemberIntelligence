"""Tests for the MVP email channel (Phase 3 step 3.4).

Asserts:
* Conformance with check_delivery_conformance.
* No credentials in config.yaml.
* Successful delivery sends email with MD, HTML, and PDF attachment to configured recipient.
* Idempotency: second send is a no-op without duplicate email or appearance records.
* Failure: mid-send transport exception leaves row in review_passed; retry succeeds.
* State machine: unpassed renders cannot be sent via email.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from email.message import EmailMessage
from pathlib import Path

import pytest

from mip_contracts.config import EmailConfig
from mip_contracts.domain import Person
from mip_contracts.enums import EventKind, PersonKind, RenderKind, RenderStatus
from mip_contracts.errors import DeliveryFailed, IllegalRenderTransition, RecipientNotAllowed
from mip_contracts.factual_projection import render_checksum
from mip_contracts.gates import GateVerdict
from mip_contracts.ids import EventId, HouseholdId, PersonId, RenderId
from mip_contracts.ingest import DateRange
from mip_contracts.render import (
    ALERT_BANNER,
    AlertEvidenceRef,
    AlertPayload,
    DeliveryReceipt,
    RenderDoc,
    RenderLine,
    RenderPeriod,
    RenderSection,
)
from mip_contracts.render_review import ReviewDepth, ReviewVerdictRecord
from mip_contracts.store import ALERT_CODE_GATE_ACTOR
from mip_contracts.testing.conformance import check_delivery_conformance
from mip_contracts.testing.golden import HH_JORDAN
from mip_contracts.testing.memory_store import InMemoryStore
from mip_contracts.watch import WatchEvent
from mip_delivery import (
    TEST_SEND_HEADER,
    TEST_SEND_SUBJECT_PREFIX,
    EmailBody,
    EmailDelivery,
    RecordingSmtpTransport,
    build_smtp_transport,
    build_transport_check_message,
)
from mip_delivery.transport import message_id_for

MARKDOWN = "# Jordan Vale Household — B · E 61/100 · C 27%\n"
HTML = "<h1>Jordan Vale Household</h1>"
PDF_BYTES = b"%PDF-1.4 sample pdf bytes"


def sample_body(households: tuple[HouseholdId, ...] = (HH_JORDAN,)) -> EmailBody:
    return EmailBody(
        subject="Intelligence Dossier: Jordan Vale",
        markdown=MARKDOWN,
        households=households,
        html=HTML,
        pdf=PDF_BYTES,
        pdf_filename="hh-jordan-vale.pdf",
    )


def passed_render(store: InMemoryStore, household: HouseholdId = HH_JORDAN) -> RenderId:
    render_id = store.create_draft(RenderDoc(kind=RenderKind.dossier, household=household))
    store.transition(render_id, RenderStatus.review_pending, by="assembler")
    store.transition(render_id, RenderStatus.review_passed, by="gates")
    return render_id


def fallback_render(store: InMemoryStore) -> tuple[RenderId, ReviewVerdictRecord]:
    render_id = store.create_draft(RenderDoc(kind=RenderKind.dossier, household=HH_JORDAN))
    store.transition(render_id, RenderStatus.review_pending, by="assembler")
    now = datetime(2026, 9, 10, tzinfo=UTC)
    record = ReviewVerdictRecord(
        depth=ReviewDepth.factual_fallback,
        policy_key="render_review:separate_model",
        policy_version="619-s1",
        reviewer_class="deterministic",
        fallback_packet_checksum="a" * 64,
        projection_checksum=render_checksum(store.render_doc(render_id)),
        recorded_at=now,
    )
    from mip_gates import persist_render_verdict

    persist_render_verdict(
        store,
        render_id,
        GateVerdict(
            passed=True,
            reviewer_model="fixture",
            at=now,
            depth=ReviewDepth.factual_fallback,
        ),
        record,
    )
    return render_id, record


# --------------------------------------------------------------------------------------
# Conformance
# --------------------------------------------------------------------------------------


def test_email_delivery_conformance() -> None:
    store = InMemoryStore()
    delivery = EmailDelivery(store, transport=RecordingSmtpTransport())
    render_id = RenderId("render-conformance")
    store.renders[render_id] = (
        RenderDoc(kind=RenderKind.dossier, household=HH_JORDAN),
        RenderStatus.review_passed,
    )
    delivery.stage(render_id, sample_body())
    check_delivery_conformance(delivery)


# --------------------------------------------------------------------------------------
# Secrets discipline
# --------------------------------------------------------------------------------------


def test_no_smtp_credentials_in_config_yaml() -> None:
    config = (Path(__file__).resolve().parents[3] / "config.yaml").read_text()
    lower = config.lower()
    assert "smtp_user" not in lower
    assert "smtp_password" not in lower
    assert "password:" not in lower
    assert "secret:" not in lower


def test_build_smtp_transport_requires_env_credentials() -> None:
    config = EmailConfig()
    with pytest.raises(DeliveryFailed, match="MIP_SMTP_USER and MIP_SMTP_PASSWORD"):
        build_smtp_transport(config, env={})

    transport = build_smtp_transport(
        config,
        env={"MIP_SMTP_USER": "user", "MIP_SMTP_PASSWORD": "secret-pw"},
    )
    assert transport is not None


# --------------------------------------------------------------------------------------
# Delivery & formatting
# --------------------------------------------------------------------------------------


def test_email_delivery_sends_to_configured_recipient_and_records_channel() -> None:
    store = InMemoryStore()
    transport = RecordingSmtpTransport()
    config = EmailConfig(
        from_address="mip-sender@example.com",
        recipient="pilot@example.com",
    )
    delivery = EmailDelivery(store, config=config, transport=transport, outcomes=store)
    render_id = passed_render(store)
    delivery.stage(render_id, sample_body())

    receipt = delivery.deliver(render_id)

    assert isinstance(receipt, DeliveryReceipt)
    assert receipt.channel == "email"
    assert store.render_status(render_id) is RenderStatus.delivered

    assert len(transport.sent_messages) == 1
    msg = transport.sent_messages[0]
    assert msg["From"] == "mip-sender@example.com"
    assert msg["To"] == "pilot@example.com"
    assert msg["Subject"] == "Intelligence Dossier: Jordan Vale"

    # Check multipart formatting with text/plain, text/html, and pdf attachment
    assert msg.get_content_type() == "multipart/mixed"
    parts = list(msg.iter_parts())
    assert len(parts) == 2  # alternative (plain+html) and attachment
    alt_part, att_part = parts[0], parts[1]
    assert alt_part.get_content_type() == "multipart/alternative"
    assert att_part.get_content_type() == "application/pdf"
    assert att_part.get_filename() == "hh-jordan-vale.pdf"
    assert att_part.get_payload(decode=True) == PDF_BYTES

    # Check appearance records
    assert len(store.appearances) == 1
    assert store.appearances[0][0] == HH_JORDAN
    assert store.appearances[0][1] == render_id


# --------------------------------------------------------------------------------------
# Idempotency
# --------------------------------------------------------------------------------------


def test_second_send_is_idempotent() -> None:
    store = InMemoryStore()
    transport = RecordingSmtpTransport()
    delivery = EmailDelivery(store, transport=transport, outcomes=store)
    render_id = passed_render(store)
    delivery.stage(render_id, sample_body())

    first_receipt = delivery.deliver(render_id)
    assert len(transport.sent_messages) == 1
    assert len(store.appearances) == 1

    second_receipt = delivery.deliver(render_id)
    assert second_receipt == first_receipt
    assert len(transport.sent_messages) == 1, "no duplicate email sent"
    assert len(store.appearances) == 1, "no duplicate appearance row recorded"


# --------------------------------------------------------------------------------------
# Failure handling
# --------------------------------------------------------------------------------------


def test_transport_failure_leaves_render_review_passed_and_retry_succeeds() -> None:
    store = InMemoryStore()
    transport = RecordingSmtpTransport(
        raise_on_send=DeliveryFailed("SMTP connection timed out", retryable=True)
    )
    delivery = EmailDelivery(store, transport=transport, outcomes=store)
    render_id = passed_render(store)
    delivery.stage(render_id, sample_body())

    with pytest.raises(DeliveryFailed, match="timed out"):
        delivery.deliver(render_id)

    # Row status must remain review_passed, never transitioned to delivered
    assert store.render_status(render_id) is RenderStatus.review_passed
    assert len(store.appearances) == 0

    # Resolve transport error on retry
    transport.raise_on_send = None
    receipt = delivery.deliver(render_id)

    assert receipt.channel == "email"
    assert store.render_status(render_id) is RenderStatus.delivered
    assert len(transport.sent_messages) == 1
    assert len(store.appearances) == 1


class AcceptThenTimeoutTransport:
    """Accepts the message for send but times out before receiving the final response."""

    def __init__(self) -> None:
        self.sent_messages: list[EmailMessage] = []

    def send_message(self, message: EmailMessage) -> None:
        self.sent_messages.append(message)
        raise DeliveryFailed(
            "SMTP connection timed out waiting for server response", retryable=False
        )


def test_accept_then_timeout_second_claim_unclaimable_no_double_send() -> None:
    store = InMemoryStore()
    transport = AcceptThenTimeoutTransport()
    delivery = EmailDelivery(store, transport=transport, outcomes=store)
    render_id = passed_render(store)
    delivery.stage(render_id, sample_body())

    # First attempt: transport accepts then times out
    with pytest.raises(DeliveryFailed, match="timed out"):
        delivery.deliver(render_id)

    delivery_key = f"render:{render_id}:email"
    claim = store.delivery_claims.get(delivery_key)
    assert claim is not None
    assert claim.state == "failed"
    assert claim.retryable is False

    # Second claim: must not be claimable
    second_claim = store.claim_delivery(
        delivery_key,
        render_id=render_id,
        channel="email",
        event_id=None,
        now=datetime.now(tz=UTC),
        lease_seconds=300,
    )
    assert second_claim is None, "failed non-retryable delivery must not be re-claimed"

    # Subsequent delivery attempt must not send twice
    with pytest.raises(DeliveryFailed):
        delivery.deliver(render_id)
    assert len(transport.sent_messages) == 1, "nothing is sent twice"


def test_uncertain_send_resolved_sent_marks_delivered_and_returns_receipt_without_resend() -> None:
    store = InMemoryStore()
    transport = AcceptThenTimeoutTransport()
    delivery = EmailDelivery(store, transport=transport, outcomes=store)
    render_id = passed_render(store)
    delivery.stage(render_id, sample_body())

    with pytest.raises(DeliveryFailed, match="timed out"):
        delivery.deliver(render_id)

    delivery_key = f"render:{render_id}:email"
    uncertain = store.list_uncertain_deliveries()
    assert len(uncertain) == 1
    assert uncertain[0].delivery_key == delivery_key

    # Operator confirms it was sent
    store.resolve_delivery(delivery_key, sent=True, note="operator confirmed via inbox")
    assert store.list_uncertain_deliveries() == []
    assert store.render_status(render_id) is RenderStatus.delivered

    # Deliver attempt now returns the existing receipt without resending
    receipt = delivery.deliver(render_id)
    assert receipt.channel == "email"
    assert len(transport.sent_messages) == 1, "still only the single original message sent"


def test_uncertain_send_resolved_not_sent_allows_retry_and_succeeds() -> None:
    store = InMemoryStore()
    transport = AcceptThenTimeoutTransport()
    delivery = EmailDelivery(store, transport=transport, outcomes=store)
    render_id = passed_render(store)
    delivery.stage(render_id, sample_body())

    with pytest.raises(DeliveryFailed, match="timed out"):
        delivery.deliver(render_id)

    delivery_key = f"render:{render_id}:email"
    assert len(store.list_uncertain_deliveries()) == 1

    # Operator marks not-sent (retryable)
    store.resolve_delivery(delivery_key, sent=False)
    assert store.list_uncertain_deliveries() == []

    # Transport is fixed
    class WorkingTransport:
        def __init__(self) -> None:
            self.sent_messages = transport.sent_messages

        def send_message(self, msg) -> None:
            self.sent_messages.append(msg)

    delivery.transport = WorkingTransport()

    # Retry delivers successfully
    receipt = delivery.deliver(render_id)
    assert receipt.channel == "email"
    assert store.render_status(render_id) is RenderStatus.delivered
    assert len(transport.sent_messages) == 2, "second message sent on retry"


# --------------------------------------------------------------------------------------
# State machine enforcement
# --------------------------------------------------------------------------------------


def test_cannot_deliver_unpassed_render() -> None:
    store = InMemoryStore()
    transport = RecordingSmtpTransport()
    delivery = EmailDelivery(store, transport=transport)
    render_id = store.create_draft(RenderDoc(kind=RenderKind.dossier, household=HH_JORDAN))
    delivery.stage(render_id, sample_body())

    with pytest.raises(IllegalRenderTransition):
        delivery.deliver(render_id)

    assert len(transport.sent_messages) == 0, "nothing emailed for unpassed render"


def test_a_held_render_cannot_be_delivered() -> None:
    store = InMemoryStore()
    render_id = store.create_draft(RenderDoc(kind=RenderKind.dossier, household=HH_JORDAN))
    store.transition(render_id, RenderStatus.review_pending, by="assembler")
    now = datetime(2026, 9, 10, tzinfo=UTC)
    record = ReviewVerdictRecord(
        depth=ReviewDepth.held,
        policy_key="render_review:separate_model",
        policy_version="619-s1",
        reviewer_class="deterministic",
        held_reason="outage",
        recorded_at=now,
    )
    from mip_gates import persist_render_verdict

    persist_render_verdict(
        store,
        render_id,
        GateVerdict(passed=False, reviewer_model="fixture", at=now, depth=ReviewDepth.held),
        record,
    )
    transport = RecordingSmtpTransport()
    delivery = EmailDelivery(store, transport=transport)
    delivery.stage(render_id, sample_body())

    with pytest.raises(IllegalRenderTransition):
        delivery.deliver(render_id)

    assert transport.sent_messages == []


def test_a_fallback_render_delivers_only_its_own_projection() -> None:
    store = InMemoryStore()
    render_id, record = fallback_render(store)
    transport = RecordingSmtpTransport()
    delivery = EmailDelivery(store, transport=transport)
    delivery.stage(
        render_id,
        EmailBody(
            subject="factual fallback",
            markdown="mutated staged projection",
            projection_checksum="b" * 64,
        ),
    )

    with pytest.raises(IllegalRenderTransition, match="persisted factual projection"):
        delivery.deliver(render_id)

    assert store.review_verdict(render_id) == record
    assert store.render_status(render_id) is RenderStatus.review_passed_fallback
    assert transport.sent_messages == []

    delivery.stage(
        render_id,
        EmailBody(
            subject="factual fallback",
            markdown="exact staged projection",
            projection_checksum=record.projection_checksum,
        ),
    )
    delivery.deliver(render_id)
    assert store.render_status(render_id) is RenderStatus.delivered
    assert len(transport.sent_messages) == 1


def test_a_fallback_status_without_a_fallback_record_cannot_be_delivered() -> None:
    store = InMemoryStore()
    render_id = store.create_draft(RenderDoc(kind=RenderKind.dossier, household=HH_JORDAN))
    doc, _status = store.renders[render_id]
    store.renders[render_id] = (doc, RenderStatus.review_passed_fallback)
    transport = RecordingSmtpTransport()
    delivery = EmailDelivery(store, transport=transport)
    delivery.stage(
        render_id,
        EmailBody(subject="forged fallback", markdown="body", projection_checksum="a" * 64),
    )

    with pytest.raises(IllegalRenderTransition, match="persisted factual projection"):
        delivery.deliver(render_id)

    assert transport.sent_messages == []


def test_the_live_transport_factory_has_no_dry_run_mode() -> None:
    """There is no env var that turns a real send into a recorded one.

    A switch inside the live factory would mean one exported variable could make every send
    silently succeed while no mail left the building — `delivered` on the row, appearance
    rows written, and no way to re-send, because `delivered -> delivered` is forbidden. The
    recording transport is reached by naming a different entry point in config, which is how
    every other collaborator in this system is swapped.
    """
    for suspect in ("MIP_SMTP_MODE", "MIP_SMTP_DRY_RUN", "MIP_SMTP_RECORD"):
        with pytest.raises(DeliveryFailed, match="MIP_SMTP_USER"):
            build_smtp_transport(EmailConfig(), env={suspect: "record"})


def test_a_second_send_from_a_new_process_is_a_no_op_not_a_crash() -> None:
    """The AC is about a second ``--send``, which is a second *process*.

    The first delivery's in-memory record is gone by then, so idempotency has to come off
    the render row. Reading it from anywhere else leaves the retry walking
    ``delivered -> delivered``, which the state machine refuses — turning "already sent,
    nothing to do" into a crash.
    """
    store = InMemoryStore()
    render_id = passed_render(store)

    first = EmailDelivery(store, transport=RecordingSmtpTransport(), outcomes=store)
    first.stage(render_id, sample_body())
    first.deliver(render_id)

    # A fresh instance, as a second `mip digest --send` would build.
    second_transport = RecordingSmtpTransport()
    second = EmailDelivery(store, transport=second_transport, outcomes=store)
    second.stage(render_id, sample_body())
    receipt = second.deliver(render_id)

    assert receipt.channel == "email"
    assert second_transport.sent_messages == [], "no duplicate email on the second process"
    assert len(store.appearances) == 1, "no duplicate appearance row"


def test_a_duplicate_delivery_returns_the_original_persisted_receipt_timestamp() -> None:
    store = InMemoryStore()
    render_id = passed_render(store)
    first = EmailDelivery(
        store,
        transport=RecordingSmtpTransport(),
        clock=lambda: datetime(2026, 7, 31, 12, tzinfo=UTC),
    )
    first.stage(render_id, sample_body())
    original = first.deliver(render_id)
    second_transport = RecordingSmtpTransport()
    second = EmailDelivery(
        store,
        transport=second_transport,
        clock=lambda: datetime(2026, 8, 1, 12, tzinfo=UTC),
    )
    second.stage(render_id, sample_body())

    replay = second.deliver(render_id)

    assert replay == original
    assert second_transport.sent_messages == []


def test_the_channel_will_not_construct_without_a_transport() -> None:
    """No default recording fake: a channel nobody gave a transport must not report
    successful delivery of nothing."""
    with pytest.raises(TypeError, match="transport"):
        EmailDelivery(InMemoryStore())  # type: ignore[call-arg]


# --------------------------------------------------------------------------------------
# Phase 5.0 — typed digest identity and fast-lane alert delivery
# --------------------------------------------------------------------------------------


def _passed_digest(store: InMemoryStore, *, title: str, period: RenderPeriod | None) -> RenderId:
    render_id = store.create_draft(RenderDoc(kind=RenderKind.digest, title=title, period=period))
    store.transition(render_id, RenderStatus.review_pending, by="assembler")
    store.transition(render_id, RenderStatus.review_passed, by="gates")
    return render_id


def test_delivery_idempotency_keys_on_the_typed_period_not_the_title() -> None:
    store = InMemoryStore()
    transport = RecordingSmtpTransport()
    delivery = EmailDelivery(store, transport=transport)
    period = RenderPeriod.from_date(date(2026, 7, 31))
    first = _passed_digest(store, title="The original title", period=period)
    delivery.stage(first, EmailBody(subject="first", markdown="first"))
    delivery.deliver(first)

    retitled = _passed_digest(store, title="A harmless retitle", period=period)
    delivery.stage(retitled, EmailBody(subject="second", markdown="second"))
    receipt = delivery.deliver(retitled)

    assert receipt.render_id == first
    assert len(transport.sent_messages) == 1, "same period is already delivered; no-op"


def test_a_legacy_render_without_a_period_falls_back_to_title_keying() -> None:
    store = InMemoryStore()
    transport = RecordingSmtpTransport()
    delivery = EmailDelivery(store, transport=transport)
    title = "Member Intelligence Digest — 2026-07-24 to 2026-07-31"
    first = _passed_digest(store, title=title, period=None)
    delivery.stage(first, EmailBody(subject="first", markdown="first"))
    delivery.deliver(first)

    same_title = _passed_digest(store, title=title, period=None)
    delivery.stage(same_title, EmailBody(subject="second", markdown="second"))
    receipt = delivery.deliver(same_title)

    assert receipt.render_id == first
    assert len(transport.sent_messages) == 1
    assert (
        store.delivered_digest(DateRange(start=date(2026, 7, 24), end=date(2026, 7, 31))) == first
    )


def test_push_alert_refuses_a_recipient_not_on_the_allowlist() -> None:
    store = InMemoryStore()
    transport = RecordingSmtpTransport()
    delivery = EmailDelivery(
        store,
        transport=transport,
        alert_recipient_allowlist=("operator@example.com",),
    )
    doc = RenderDoc(
        kind=RenderKind.alert,
        title=ALERT_BANNER,
        sections=[
            RenderSection(
                name="incident",
                rows=[
                    RenderLine(
                        slot="incident",
                        state_glyph="!",
                        text="Public incident near a known municipality anchor.",
                        source_url="https://news.example.test/incident",
                        source_date="2026-07-31",
                    )
                ],
            )
        ],
    )
    render_id = store.create_draft(doc)
    store.transition(
        render_id,
        RenderStatus.review_passed,
        by=ALERT_CODE_GATE_ACTOR,
        code_gate_passed=True,
    )

    with pytest.raises(RecipientNotAllowed):
        delivery.push_alert(
            AlertPayload(
                event_id=EventId("event-alert"),
                person=PersonId("person-alert"),
                render_id=render_id,
                recipient="subject@example.com",
            )
        )

    assert transport.sent_messages == []
    assert store.render_status(render_id) is RenderStatus.review_passed


def test_push_alert_refuses_an_alert_that_reached_review_passed_without_the_alert_code_gate() -> (
    None
):
    store = InMemoryStore()
    household = HouseholdId("hh-alert-proof")
    person = Person(
        person_id=PersonId("person-alert-proof"),
        household_id=household,
        full_name="Alert Proof",
        kind=PersonKind.member,
    )
    store.create_household(household, "Alert Proof Household", people=[person])
    transport = RecordingSmtpTransport()
    delivery = EmailDelivery(
        store,
        transport=transport,
        alert_recipient_allowlist=("operator@example.com",),
    )
    event_id = store.record(
        WatchEvent(
            person_id=person.person_id,
            kind=EventKind.incident,
            occurred_at=datetime(2026, 7, 31, tzinfo=UTC),
            summary="fixture incident",
        ),
        actor="fastlane",
    )
    doc = RenderDoc(
        kind=RenderKind.alert,
        event_id=event_id,
        person_id=person.person_id,
        household=household,
        title=ALERT_BANNER,
        sections=[
            RenderSection(
                name="incident",
                rows=[
                    RenderLine(
                        slot="incident",
                        state_glyph="!",
                        text="A sourced public incident matched a known location.",
                        source_url="https://news.example.test/incident",
                        source_date="2026-07-31",
                    )
                ],
            )
        ],
    )
    render_id = store.create_draft(doc, actor="fastlane")
    # An ordinary review approval is intentionally not proof of the alert-specific gate.
    store.transition(render_id, RenderStatus.review_pending, by="assembler")
    store.transition(render_id, RenderStatus.review_passed, by="gates")

    with pytest.raises(DeliveryFailed, match="persisted passing deterministic gate proof"):
        delivery.push_alert(
            AlertPayload(
                event_id=event_id,
                person=person.person_id,
                render_id=render_id,
                recipient="operator@example.com",
                evidence_chain=[
                    AlertEvidenceRef(
                        event_id=event_id,
                        source_url="https://news.example.test/incident",
                        source_date="2026-07-31",
                    )
                ],
            )
        )
    assert transport.sent_messages == []


# --------------------------------------------------------------------------------------
# The transport check message (issue #82 / Phase 5 §5.5)
# --------------------------------------------------------------------------------------


def test_transport_check_message_is_addressed_and_labelled_as_a_drill() -> None:
    config = EmailConfig(
        host="smtp.example.test",
        port=587,
        from_address="mip@example.test",
        recipient="operator@example.com",
    )
    at = datetime(2026, 8, 8, 12, 0, tzinfo=UTC)

    message = build_transport_check_message(config, recipient=config.recipient, now=at)

    assert message["From"] == "mip@example.test"
    assert message["To"] == "operator@example.com"
    assert message["Subject"].startswith(TEST_SEND_SUBJECT_PREFIX)
    assert message[TEST_SEND_HEADER] == "2026-08-08T12:00:00+00:00"
    # A receipt needs an id, and smtplib does not supply one.
    assert message["Message-ID"]
    # The domain comes from the sender address, not a host-name lookup (issue #557).
    assert message["Message-ID"].endswith("@example.test>")


def test_message_id_for_uses_the_domain_of_a_display_name_address() -> None:
    message_id = message_id_for("Membership Intelligence <a@b.c>")

    assert message_id.endswith("@b.c>")


def test_message_id_for_without_an_at_sign_is_still_well_formed() -> None:
    message_id = message_id_for("not-an-email-address")

    assert message_id.startswith("<")
    assert message_id.endswith(">")


def test_transport_check_message_body_is_fixed_apart_from_the_transport_facts() -> None:
    """The drill proves a socket, not a document.

    Asserted as a whole body rather than as absent keywords: the only way to be sure no
    member data can ride along is for the message to have no variable parts except the
    host, the addresses, and the clock — all of which are here in full.
    """
    config = EmailConfig(recipient="operator@example.com")
    at = datetime(2026, 8, 8, 12, 0, tzinfo=UTC)

    body = build_transport_check_message(config, recipient=config.recipient, now=at).get_content()

    assert body == (
        "This is an operator-initiated SMTP transport check from the Membership\n"
        "Intelligence Program. It carries no member, household, or claim data.\n"
        "\n"
        "host          smtp.example.com:587\n"
        "from          mip@example.com\n"
        "to            operator@example.com\n"
        "sent          2026-08-08T12:00:00+00:00\n"
        "\n"
        "If this arrived, the configured transport can deliver dossiers, digests,\n"
        "and incident alerts to this address.\n"
    )
