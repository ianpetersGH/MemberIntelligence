# ruff: noqa: F401, F403, F405, F811
"""Render and delivery repository."""

from __future__ import annotations

from typing import TYPE_CHECKING

from mip_contracts.render_integrity import validate_review_record, validate_review_transition
from mip_contracts.render_review import ReviewVerdictRecord
from mip_contracts.timeutil import require_aware

from .. import memory_store as _facade
from ._base import *  # noqa: F401,F403

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


def _now() -> datetime:
    return _facade._now()


class RendersRepo(_InMemoryBase):
    """Mechanical RendersRepo mixin; state and transaction ownership remain on the facade."""

    def create_draft(self, doc: RenderDoc, *, actor: str = "assembler") -> RenderId:
        if actor not in {"assembler", "fastlane"}:
            raise ValueError("only assembler or fastlane may create render drafts")
        if actor == "fastlane" and (
            doc.event_id is None or doc.person_id is None or doc.household is None
        ):
            raise ValueError("fastlane alert drafts require event, person, and household links")
        if doc.kind is not RenderKind.alert and actor == "fastlane":
            raise ValueError("fastlane may create alert drafts only")
        render_id = RenderId(self._next("render"))
        self.renders[render_id] = (
            doc.model_copy(update={"render_id": render_id}),
            RenderStatus.draft,
        )
        self._record_audit(actor, "create_draft", "render", render_id)
        return render_id

    def claim_delivery(
        self,
        delivery_key: str,
        *,
        render_id: RenderId,
        channel: str,
        event_id: EventId | None,
        now: datetime,
        lease_seconds: int,
    ) -> DeliveryClaim | None:
        require_aware(now)
        doc, _status = self.renders[render_id]
        current = self.delivery_claims.get(delivery_key)
        if current is not None and current.state == "delivered":
            return current
        if (
            current is not None
            and current.state == "claimed"
            and current.lease_until is not None
            and current.lease_until >= now
        ):
            return None
        if current is not None and current.state == "failed" and current.retryable is False:
            return None
        attempt = (current.attempt if current is not None else 0) + 1
        claim = DeliveryClaim(
            delivery_key=delivery_key,
            render_id=render_id,
            channel=channel,
            event_id=event_id,
            state="claimed",
            claim_token=self._next("delivery-claim"),
            lease_until=now + timedelta(seconds=lease_seconds),
            attempt=attempt,
            claimed_at=now,
            retryable=True,
        )
        self.delivery_claims[delivery_key] = claim
        self._record_audit("delivery", "claim", "delivery_receipt", delivery_key)
        return claim

    def finish_delivery(
        self,
        delivery_key: str,
        claim_token: str,
        *,
        delivered_at: datetime,
        transport_message_id: str | None,
        latency_seconds: float | None,
        artifact_paths: tuple[str, ...] = (),
    ) -> DeliveryReceipt:
        current = self.delivery_claims.get(delivery_key)
        if current is None or current.state != "claimed" or current.claim_token != claim_token:
            raise ValueError("delivery completion requires the active claim token")
        receipt = DeliveryReceipt(
            render_id=current.render_id,
            channel=current.channel,
            delivered_at=delivered_at,
            attempt=current.attempt,
            latency_seconds=latency_seconds,
            delivery_key=delivery_key,
            event_id=current.event_id,
            transport_message_id=transport_message_id,
            artifact_paths=artifact_paths,
        )
        self.delivery_claims[delivery_key] = current.model_copy(
            update={
                "state": "delivered",
                "claim_token": None,
                "lease_until": None,
                "finished_at": delivered_at,
                "retryable": False,
                "receipt": receipt,
            }
        )
        self._record_audit("delivery", "delivered", "delivery_receipt", delivery_key)
        return receipt

    def prepare_delivery(
        self, delivery_key: str, claim_token: str, manifest: DeliveryManifest
    ) -> None:
        current = self.delivery_claims.get(delivery_key)
        if current is None or current.state != "claimed" or current.claim_token != claim_token:
            raise ValueError("delivery preparation requires the active claim token")
        if manifest.delivery_key != delivery_key or manifest.render_id != current.render_id:
            raise ValueError("delivery manifest does not match its claim")
        self.delivery_claims[delivery_key] = current.model_copy(update={"manifest": manifest})
        self._record_audit("delivery", "manifest", "delivery_receipt", delivery_key)

    def mark_delivery_accepted(
        self,
        delivery_key: str,
        claim_token: str,
        *,
        transport_message_id: str,
        accepted_at: datetime,
    ) -> None:
        current = self.delivery_claims.get(delivery_key)
        if current is None or current.state != "claimed" or current.claim_token != claim_token:
            raise ValueError("delivery acceptance requires the active claim token")
        self.delivery_claims[delivery_key] = current.model_copy(
            update={
                "transport_message_id": transport_message_id,
                "accepted_at": accepted_at,
            }
        )
        self._record_audit("delivery", "accepted", "delivery_receipt", delivery_key)

    def fail_delivery(
        self, delivery_key: str, claim_token: str, *, reason: str, retryable: bool, now: datetime
    ) -> None:
        current = self.delivery_claims.get(delivery_key)
        if current is None or current.state != "claimed" or current.claim_token != claim_token:
            raise ValueError("delivery failure requires the active claim token")
        self.delivery_claims[delivery_key] = current.model_copy(
            update={
                "state": "failed",
                "claim_token": None,
                "lease_until": None,
                "finished_at": now,
                "failure": reason,
                "retryable": retryable,
            }
        )
        self._record_audit("delivery", "failed", "delivery_receipt", delivery_key)

    def delivery_receipt(self, delivery_key: str) -> DeliveryReceipt | None:
        current = self.delivery_claims.get(delivery_key)
        return None if current is None else current.receipt

    def delivery_claims_for_recovery(self, *, channel: str, now: datetime) -> list[DeliveryClaim]:
        return [
            claim
            for claim in self.delivery_claims.values()
            if claim.channel == channel
            and claim.state == "claimed"
            and (
                claim.accepted_at is not None
                or claim.lease_until is None
                or claim.lease_until < now
            )
        ]

    def release_delivery(
        self, delivery_key: str, claim_token: str, *, reason: str, now: datetime
    ) -> None:
        current = self.delivery_claims.get(delivery_key)
        if current is None or current.state != "claimed" or current.claim_token != claim_token:
            raise ValueError("delivery release requires the active claim token")
        self.delivery_claims[delivery_key] = current.model_copy(
            update={
                "state": "failed",
                "claim_token": None,
                "lease_until": None,
                "finished_at": now,
                "failure": reason,
                "retryable": True,
                "transport_message_id": None,
                "accepted_at": None,
            }
        )
        self._record_audit("delivery", "released", "delivery_receipt", delivery_key)

    def list_uncertain_deliveries(self) -> list[DeliveryClaim]:
        return [
            claim
            for claim in self.delivery_claims.values()
            if claim.state == "failed" and claim.retryable is False
        ]

    def resolve_delivery(self, delivery_key: str, *, sent: bool, note: str = "") -> DeliveryClaim:
        """Settle an uncertain send. Refuses anything that isn't currently uncertain
        (``state == 'failed' and retryable is False``), matching the Postgres store."""
        claim = self.delivery_claims.get(delivery_key)
        if claim is None:
            raise KeyError(delivery_key)
        if not (claim.state == "failed" and claim.retryable is False):
            raise ValueError(
                f"{delivery_key} is not an uncertain send (state={claim.state}); nothing changed"
            )
        now = datetime.now(tz=UTC)
        if sent:
            confirmation_note = note or "operator confirmed delivered"
            at = (claim.receipt.delivered_at if claim.receipt else None) or claim.accepted_at or now
            receipt = DeliveryReceipt(
                render_id=claim.render_id,
                channel=claim.channel,
                delivered_at=at,
                attempt=claim.attempt,
                latency_seconds=None,
                delivery_key=delivery_key,
                event_id=claim.event_id,
                transport_message_id=claim.transport_message_id,
                artifact_paths=(),
            )
            updated = claim.model_copy(
                update={
                    "state": "delivered",
                    "claim_token": None,
                    "lease_until": None,
                    "finished_at": now,
                    "failure": confirmation_note,
                    "retryable": False,
                    "receipt": receipt,
                }
            )
            self.delivery_claims[delivery_key] = updated
            if self.render_status(claim.render_id) in {
                RenderStatus.review_passed,
                RenderStatus.review_passed_fallback,
            }:
                self.transition(claim.render_id, RenderStatus.delivered, by="delivery")
            if claim.manifest and hasattr(self, "record_appearance"):
                records_appearance = self.render_doc(claim.render_id).kind is not RenderKind.alert
                if records_appearance:
                    for hh in claim.manifest.households:
                        try:
                            self.record_appearance(hh, claim.render_id, at)
                        except Exception as exc:
                            if exc.__class__.__name__ != "AppearanceImmutable":
                                raise
            self._record_audit("delivery", "resolve_sent", "delivery_receipt", delivery_key)
            return updated
        else:
            not_sent_note = note or "operator marked not sent; retryable"
            updated = claim.model_copy(
                update={
                    "state": "failed",
                    "claim_token": None,
                    "lease_until": None,
                    "failure": not_sent_note,
                    "retryable": True,
                }
            )
            self.delivery_claims[delivery_key] = updated
            self._record_audit("delivery", "resolve_not_sent", "delivery_receipt", delivery_key)
            return updated

    def delivery_artifacts(self, render_id: RenderId, *, channel: str) -> tuple[str, ...]:
        for claim in self.delivery_claims.values():
            if claim.render_id == render_id and claim.channel == channel and claim.receipt:
                return claim.receipt.artifact_paths
        return ()

    def transition(
        self,
        render_id: RenderId,
        to: RenderStatus,
        by: str,
        *,
        code_gate_passed: bool = False,
        fallback_checksum: str | None = None,
    ) -> None:
        doc, current = self.renders[render_id]
        validate_review_transition(doc, to, by, self.review_verdict(render_id), fallback_checksum)
        allowed = RENDER_TRANSITIONS[current]
        # The one sanctioned fast-lane bypass is still a passed gate: generic review is
        # skipped for latency, never the deterministic alert assertion itself.
        alert_code_path = (
            doc.kind is RenderKind.alert
            and current is RenderStatus.draft
            and to is RenderStatus.review_passed
            and by == ALERT_CODE_GATE_ACTOR
            and code_gate_passed
        )
        if to not in allowed and not alert_code_path:
            raise IllegalRenderTransition(
                f"{current} -> {to} is not a legal render transition; nothing surfaces without "
                "review_passed (Tech §6)"
            )
        self.renders[render_id] = (doc, to)
        if to is RenderStatus.review_pending and render_id in self.render_review_verdicts:
            self.render_review_history.setdefault(render_id, []).append(
                self.render_review_verdicts.pop(render_id)
            )
        if alert_code_path:
            self.render_gate_proofs[render_id] = RenderGateProof(
                render_id=render_id,
                evaluation_run_id=doc.evaluation_run_id,
                gate_kind=ALERT_CODE_GATE_KIND,
                gate_version=ALERT_CODE_GATE_VERSION,
                passed=True,
                checked_at=_now(),
            )
        self._record_audit(by, f"transition:{to}", "render", render_id)

    def render_status(self, render_id: RenderId) -> RenderStatus:
        return self.renders[render_id][1]

    def latest_digest_render_status(self) -> RenderStatus | None:
        for document, status in reversed(list(self.renders.values())):
            if document.kind is RenderKind.digest:
                return status
        return None

    def record_review_verdict(self, render_id: RenderId, record: ReviewVerdictRecord) -> None:
        doc, status = self.renders[render_id]
        validate_review_record(doc, status, self.review_verdict(render_id), record)
        self.render_review_verdicts[render_id] = record

    def review_verdict(self, render_id: RenderId) -> ReviewVerdictRecord | None:
        if render_id not in self.renders:
            raise KeyError(render_id)
        return self.render_review_verdicts.get(render_id)

    def render_doc(self, render_id: RenderId) -> RenderDoc:
        return self.renders[render_id][0]

    def alert_gate_proof(self, render_id: RenderId) -> RenderGateProof | None:
        return self.render_gate_proofs.get(render_id)

    def delivered_digest(self, period: DateRange | RenderPeriod | str) -> RenderId | None:
        from mip_contracts.render import RenderPeriod

        typed_period = (
            RenderPeriod.from_date(period.end) if isinstance(period, DateRange) else period
        )
        title = (
            f"Member Intelligence Digest — {period.start.isoformat()} to {period.end.isoformat()}"
            if isinstance(period, DateRange)
            else period
        )
        for render_id, (doc, status) in reversed(list(self.renders.items())):
            if (
                doc.kind is RenderKind.digest
                and status
                in {RenderStatus.delivered, RenderStatus.actioned, RenderStatus.dismissed}
                and (
                    (doc.period == typed_period or (doc.period is None and doc.title == title))
                    if isinstance(period, DateRange)
                    else (
                        doc.period == typed_period
                        if isinstance(typed_period, RenderPeriod)
                        else doc.period is None and doc.title == title
                    )
                )
            ):
                return render_id
        return None

    def record_render_rejection(self, render_id: RenderId, reasons: list[str]) -> None:
        if render_id not in self.renders:
            raise KeyError(render_id)
        self.render_rejections[render_id] = (list(reasons), _now())
