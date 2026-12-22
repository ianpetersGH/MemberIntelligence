"""The MVP email channel (Phase 3 step 3.4 / F7.9).

Delivers a dossier or digest to the single named recipient configured in
``delivery.email:``. Never contacts any subject (F9.7).

Follows the same state-machine discipline as :mod:`~mip_delivery.file_channel`:
* Nothing surfaces without a passed review (``review_passed -> delivered``).
* Send failures leave the render in ``review_passed`` (retriable).
* Idempotency: sending an already delivered render returns the existing receipt
  without re-sending an email or re-recording appearance timestamps.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import EmailMessage

from mip_contracts.config import AppConfig, EmailConfig
from mip_contracts.enums import RenderKind, RenderStatus
from mip_contracts.errors import DeliveryFailed, IllegalRenderTransition
from mip_contracts.ids import ChannelRef, HouseholdId, RenderId
from mip_contracts.render import (
    ALERT_BANNER,
    AlertPayload,
    DeliveryManifest,
    DeliveryReceipt,
)
from mip_contracts.render_review import ReviewDepth
from mip_contracts.store import ALERT_CODE_GATE_KIND, ALERT_CODE_GATE_VERSION, RenderStore
from mip_delivery.file_channel import AppearanceRecorder, check_recipient
from mip_delivery.transport import SmtpTransport, build_smtp_transport, message_id_for

EMAIL_CHANNEL = ChannelRef("email")

# A lease prevents concurrent processes from entering SMTP together.  A process that dies
# after SMTP accepts the message but before receipt persistence is at-least-once on retry;
# exactly-once requires a provider idempotency key, which SMTP does not offer here.
DELIVERY_CLAIM_LEASE_SECONDS = 300


@dataclass(frozen=True)
class EmailBody:
    """A rendered dossier or digest waiting for email delivery."""

    subject: str
    markdown: str
    households: tuple[HouseholdId, ...] = ()
    html: str | None = None
    pdf: bytes | None = None
    pdf_filename: str | None = None
    projection_checksum: str | None = None


def recover_smtp_delivery_receipts(
    store: object, *, now: datetime, outcomes: AppearanceRecorder | None = None
) -> tuple[DeliveryReceipt, ...]:
    """Finish durable accepted-send claims left without their receipt.

    The accepted marker is written after SMTP returns and before the render transition and
    receipt write.  It is therefore safe to recover without sending the message a second
    time; unaccepted expired claims remain ordinary at-least-once retry work.
    """

    recovered: list[DeliveryReceipt] = []
    for claim in store.delivery_claims_for_recovery(channel=str(EMAIL_CHANNEL), now=now):  # type: ignore[attr-defined]
        if claim.accepted_at is None or claim.transport_message_id is None:
            continue
        if store.render_status(claim.render_id) is not RenderStatus.delivered:  # type: ignore[attr-defined]
            store.transition(claim.render_id, RenderStatus.delivered, by="delivery")  # type: ignore[attr-defined]
        receipt = store.delivery_receipt(claim.delivery_key)  # type: ignore[attr-defined]
        if receipt is None:
            receipt = store.finish_delivery(  # type: ignore[attr-defined]
                claim.delivery_key,
                claim.claim_token or "",
                delivered_at=claim.accepted_at,
                transport_message_id=claim.transport_message_id,
                latency_seconds=None,
            )
        # Alert delivery deliberately does not create a digest/dossier appearance: an
        # alert is a Priority Member Follower Signal, not a surfaced sales lead. Recovery must
        # preserve the same attribution semantics as ``push_alert`` even though the SMTP
        # acceptance and receipt finalization happen in different processes.
        records_appearance = (
            store.render_doc(claim.render_id).kind is not RenderKind.alert  # type: ignore[attr-defined]
        )
        if outcomes is not None and claim.manifest is not None and records_appearance:
            for household in claim.manifest.households:
                try:
                    outcomes.record_appearance(household, claim.render_id, receipt.delivered_at)
                except Exception as exc:
                    if exc.__class__.__name__ != "AppearanceImmutable":
                        raise
        recovered.append(receipt)
    return tuple(recovered)


class EmailDelivery:
    """A :class:`~mip_contracts.render.DeliveryService` whose transport is SMTP."""

    def __init__(
        self,
        store: RenderStore,
        *,
        transport: SmtpTransport,
        config: EmailConfig | None = None,
        outcomes: AppearanceRecorder | None = None,
        alert_recipient_allowlist: tuple[str, ...] = (),
        recover_on_init: bool = True,
        clock: Callable[[], datetime] = lambda: datetime.now(tz=UTC),
    ) -> None:
        self.store = store
        self.config = config or EmailConfig()
        #: Required, and deliberately not defaulted to the recording fake. A channel that
        #: quietly discards mail when nobody passed a transport is a channel that reports
        #: successful delivery of nothing.
        self.transport = transport
        self.outcomes = outcomes
        self.alert_recipient_allowlist = alert_recipient_allowlist
        self.clock = clock
        self._staged: dict[RenderId, EmailBody] = {}
        self.receipts: list[DeliveryReceipt] = []
        self._delivered: dict[RenderId, DeliveryReceipt] = {}
        if recover_on_init:
            self.receipts.extend(
                recover_smtp_delivery_receipts(self.store, now=self.clock(), outcomes=self.outcomes)
            )

    def stage(self, render_id: RenderId, body: EmailBody) -> None:
        self._staged[render_id] = body

    def staged(self, render_id: RenderId) -> EmailBody | None:
        return self._staged.get(render_id)

    def deliver(
        self,
        render_id: RenderId,
        channel: ChannelRef = EMAIL_CHANNEL,
    ) -> DeliveryReceipt:
        if channel != EMAIL_CHANNEL:
            raise DeliveryFailed(
                f"no transport exists for channel {channel!r} in EmailDelivery; "
                "expected ChannelRef('email')",
                retryable=False,
            )
        body = self._staged.get(render_id)
        if body is None:
            raise DeliveryFailed(
                f"nothing staged for render {render_id!r} in EmailDelivery; "
                "delivery transports, it never composes content (Architecture B.14)",
                retryable=False,
            )

        status = self.store.render_status(render_id)
        doc = self.store.render_doc(render_id)
        if status is RenderStatus.review_passed_fallback:
            record = self.store.review_verdict(render_id)
            if (
                record is None
                or record.depth is not ReviewDepth.factual_fallback
                or body.projection_checksum != record.projection_checksum
            ):
                raise IllegalRenderTransition(
                    "fallback email body must match its persisted factual projection"
                )
        elif status not in {RenderStatus.review_passed, RenderStatus.delivered}:
            # Ask the store, which owns the transition map, rather than deciding here — the
            # same delegation `FileDelivery` makes. The call raises IllegalRenderTransition
            # and is reached only to raise: nothing surfaces without a passed review, and no
            # email has been composed yet, let alone sent.
            self.store.transition(render_id, RenderStatus.delivered, by="delivery")
        delivery_key = _delivery_key(doc, render_id, EMAIL_CHANNEL)
        claim = self.store.claim_delivery(
            delivery_key,
            render_id=render_id,
            channel=str(EMAIL_CHANNEL),
            event_id=None,
            now=self.clock(),
            lease_seconds=DELIVERY_CLAIM_LEASE_SECONDS,
        )
        receipt = _claimed_or_prior(claim, delivery_key)
        if receipt is not None:
            if self.store.render_status(receipt.render_id) is RenderStatus.review_passed:
                self.store.transition(receipt.render_id, RenderStatus.delivered, by="delivery")
            return receipt

        self.store.prepare_delivery(
            delivery_key,
            claim.claim_token or "",
            DeliveryManifest(
                delivery_key=delivery_key,
                render_id=render_id,
                entries=(),
                households=body.households,
            ),
        )

        message = EmailMessage()
        message["From"] = self.config.from_address
        message["To"] = self.config.recipient
        message["Subject"] = body.subject
        message.set_content(body.markdown)
        if body.html is not None:
            message.add_alternative(body.html, subtype="html")
        if body.pdf is not None:
            message.add_attachment(
                body.pdf,
                maintype="application",
                subtype="pdf",
                filename=body.pdf_filename or "dossier.pdf",
            )

        message["Message-ID"] = message_id_for(self.config.from_address)
        try:
            self.transport.send_message(message)
        except DeliveryFailed as exc:
            self.store.fail_delivery(
                delivery_key,
                claim.claim_token or "",
                reason=str(exc),
                retryable=exc.retryable,
                now=self.clock(),
            )
            raise
        except Exception as exc:
            self.store.fail_delivery(
                delivery_key,
                claim.claim_token or "",
                reason=f"{type(exc).__name__}: {exc}",
                retryable=True,
                now=self.clock(),
            )
            raise DeliveryFailed(
                f"SMTP transport failed: {type(exc).__name__}", retryable=True
            ) from exc

        at = self.clock()
        self.store.mark_delivery_accepted(
            delivery_key,
            claim.claim_token or "",
            transport_message_id=message["Message-ID"] or "",
            accepted_at=at,
        )
        self.store.transition(render_id, RenderStatus.delivered, by="delivery")
        receipt = self.store.finish_delivery(
            delivery_key,
            claim.claim_token or "",
            delivered_at=at,
            transport_message_id=message["Message-ID"],
            latency_seconds=None,
        )
        if self.outcomes is not None:
            for hh in body.households:
                self.outcomes.record_appearance(hh, render_id, at)

        self.receipts.append(receipt)
        self._delivered[render_id] = receipt
        return receipt

    def push_alert(self, alert: AlertPayload) -> DeliveryReceipt:
        """Synchronously send a pre-gated alert to an explicitly allowed operator.

        The fast lane owns composition and gate execution. Delivery reads the persisted
        alert solely to transport it, double-checks that the code gate advanced it, and
        records the end-to-end latency supplied by the incident publication time.
        """
        if alert.render_id is None:
            raise DeliveryFailed(
                "an alert payload needs its persisted alert render id", retryable=False
            )
        # This comes before even the status read or message construction: a forbidden
        # address must prove zero transport calls in every failure mode (F9.7).
        check_recipient(alert.recipient, self.alert_recipient_allowlist)
        render_id = alert.render_id
        status = self.store.render_status(render_id)
        doc = self.store.render_doc(render_id)
        if doc.kind.value != "alert":
            raise DeliveryFailed("push_alert may deliver only a RenderKind.alert", retryable=False)
        _verify_alert_transport_proof(self.store, doc, alert)
        if status not in {RenderStatus.review_passed, RenderStatus.delivered}:
            # Delegate the named transition failure to the store, as ``deliver`` does.
            self.store.transition(render_id, RenderStatus.delivered, by="delivery")
        delivery_key = f"alert:{alert.event_id}:{EMAIL_CHANNEL}"
        claim = self.store.claim_delivery(
            delivery_key,
            render_id=render_id,
            channel=str(EMAIL_CHANNEL),
            event_id=alert.event_id,
            now=self.clock(),
            lease_seconds=DELIVERY_CLAIM_LEASE_SECONDS,
        )
        receipt = _claimed_or_prior(claim, delivery_key)
        if receipt is not None:
            if self.store.render_status(receipt.render_id) is RenderStatus.review_passed:
                self.store.transition(receipt.render_id, RenderStatus.delivered, by="delivery")
            return receipt
        self.store.prepare_delivery(
            delivery_key,
            claim.claim_token or "",
            DeliveryManifest(
                delivery_key=delivery_key,
                render_id=render_id,
                entries=(),
                households=(doc.household,) if doc.household is not None else (),
            ),
        )
        message = EmailMessage()
        message["From"] = self.config.from_address
        message["To"] = alert.recipient
        message["Subject"] = doc.title or "Priority Member Follower Signal"
        message.set_content(_alert_markdown(doc, alert))
        message["Message-ID"] = message_id_for(self.config.from_address)
        try:
            self.transport.send_message(message)
        except DeliveryFailed as exc:
            self.store.fail_delivery(
                delivery_key,
                claim.claim_token or "",
                reason=str(exc),
                retryable=exc.retryable,
                now=self.clock(),
            )
            raise
        except Exception as exc:
            self.store.fail_delivery(
                delivery_key,
                claim.claim_token or "",
                reason=f"{type(exc).__name__}: {exc}",
                retryable=True,
                now=self.clock(),
            )
            raise DeliveryFailed(
                f"SMTP transport failed: {type(exc).__name__}", retryable=True
            ) from exc
        at = self.clock()
        latency = (
            (at - alert.published_at).total_seconds() if alert.published_at is not None else None
        )
        self.store.mark_delivery_accepted(
            delivery_key,
            claim.claim_token or "",
            transport_message_id=message["Message-ID"] or "",
            accepted_at=at,
        )
        self.store.transition(render_id, RenderStatus.delivered, by="delivery")
        receipt = self.store.finish_delivery(
            delivery_key,
            claim.claim_token or "",
            delivered_at=at,
            transport_message_id=message["Message-ID"],
            latency_seconds=latency,
        )
        self.receipts.append(receipt)
        self._delivered[render_id] = receipt
        return receipt


def build_alert_delivery(
    *, store: RenderStore, config: AppConfig, recover_on_init: bool = False
) -> EmailDelivery:
    """Compose the live alert delivery channel only when fastlane has a confirmed match.

    The factory is loaded by the orchestrator rather than imported by ``fastlane``.  It
    deliberately constructs the ordinary credentialed SMTP transport: a daemon must not
    report a successful priority-signal push when no real transport exists.
    """
    return EmailDelivery(
        store,
        transport=build_smtp_transport(config.delivery.email),
        config=config.delivery.email,
        alert_recipient_allowlist=config.delivery.alert_recipient_allowlist,
        recover_on_init=recover_on_init,
    )


def _alert_markdown(doc: object, alert: AlertPayload) -> str:
    """The transport form of fastlane's fixed alert render; no model participates."""
    # ``doc`` stays structural here, rather than introducing an assembler dependency into
    # delivery. The gate has already asserted every row's source/date/boundary safety.
    from mip_contracts.render import RenderDoc

    assert isinstance(doc, RenderDoc)
    evidence = [
        f"- {line.text} ({line.source_url}; {line.source_date})"
        for section in doc.sections
        for line in section.rows
    ]
    chain = [f"- {ref.source_url} ({ref.source_date})" for ref in alert.evidence_chain]
    return "\n".join(
        [
            ALERT_BANNER,
            "",
            doc.title,
            "",
            "Evidence:",
            *(evidence or chain or ["- No additional evidence text supplied."]),
        ]
    )


def _delivery_key(doc: object, render_id: RenderId, channel: ChannelRef) -> str:
    from mip_contracts.render import RenderDoc

    assert isinstance(doc, RenderDoc)
    if doc.kind is RenderKind.digest:
        identity = str(doc.period) if doc.period is not None else f"legacy:{doc.title}"
        return f"digest:{identity}:{channel}"
    return f"render:{render_id}:{channel}"


def _claimed_or_prior(claim: object, delivery_key: str) -> DeliveryReceipt | None:
    if claim is None:
        raise DeliveryFailed(
            f"delivery {delivery_key!r} is actively claimed by another process", retryable=True
        )
    receipt = getattr(claim, "receipt", None)
    if receipt is not None:
        return receipt
    return None


def _verify_alert_transport_proof(store: RenderStore, doc: object, alert: AlertPayload) -> None:
    """Refuse a manually review-passed alert; only the deterministic gate may surface it."""
    from mip_contracts.render import RenderDoc

    assert isinstance(doc, RenderDoc)
    proof = store.alert_gate_proof(alert.render_id) if alert.render_id is not None else None
    if (
        proof is None
        or not proof.passed
        or proof.gate_kind != ALERT_CODE_GATE_KIND
        or proof.gate_version != ALERT_CODE_GATE_VERSION
    ):
        raise DeliveryFailed(
            "alert lacks a persisted passing deterministic gate proof", retryable=False
        )
    if doc.event_id != alert.event_id or doc.person_id != alert.person:
        raise DeliveryFailed(
            "alert payload does not match the persisted event and person links", retryable=False
        )
    if not alert.evidence_chain:
        raise DeliveryFailed(
            "alert payload needs a non-empty event evidence chain", retryable=False
        )
    render_sources = {
        (line.source_url, line.source_date)
        for section in doc.sections
        for line in section.rows
        if line.source_url and line.source_date
    }
    payload_sources = {(ref.source_url, ref.source_date) for ref in alert.evidence_chain}
    if not render_sources or any(ref.event_id != alert.event_id for ref in alert.evidence_chain):
        raise DeliveryFailed("alert evidence chain does not belong to its event", retryable=False)
    if not payload_sources.issubset(render_sources):
        raise DeliveryFailed(
            "alert evidence chain does not match persisted render sources", retryable=False
        )


__all__ = [
    "EMAIL_CHANNEL",
    "EmailBody",
    "EmailDelivery",
    "DELIVERY_CLAIM_LEASE_SECONDS",
    "build_alert_delivery",
    "recover_smtp_delivery_receipts",
]
