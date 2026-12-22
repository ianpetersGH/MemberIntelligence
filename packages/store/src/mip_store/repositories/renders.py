# ruff: noqa: F401, F403, F405, F811
"""Render and delivery repository."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from mip_contracts.render_integrity import validate_review_record, validate_review_transition
from mip_contracts.render_review import ReviewVerdictRecord
from mip_contracts.timeutil import require_aware

from ._base import *  # noqa: F401,F403

if TYPE_CHECKING:
    from ..postgres import PostgresStore
    from ._base import _PostgresBase
else:
    _PostgresBase = object


class RendersRepo(_PostgresBase):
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
        render_id = RenderId(self._next_id("render_id_seq", "render"))
        with self._write(actor):
            self._conn.execute(
                """
                INSERT INTO render (render_id, kind, person_id, household_id, event_id, doc)
                VALUES (%s,%s::render_kind,%s,%s,%s,%s)
                """,
                (
                    render_id,
                    doc.kind.value,
                    doc.person_id,
                    doc.household,
                    doc.event_id,
                    Jsonb(doc.model_copy(update={"render_id": render_id}).model_dump(mode="json")),
                ),
            )
            if doc.evaluation_run_id is not None:
                self._conn.execute(
                    "UPDATE render SET evaluation_run_id=%s WHERE render_id=%s",
                    (doc.evaluation_run_id, render_id),
                )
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
        token = str(uuid4())
        lease_until = now + timedelta(seconds=lease_seconds)
        with self._write("delivery"):
            render = self._fetchone(
                "SELECT person_id, household_id FROM render WHERE render_id = %s", (render_id,)
            )
            if render is None:
                raise KeyError(render_id)
            self._conn.execute(
                """
                INSERT INTO delivery_receipt
                    (delivery_key, render_id, channel, event_id, state, attempt, updated_at)
                VALUES (%s,%s,%s,%s,'pending',0,%s)
                ON CONFLICT (delivery_key) DO NOTHING
                """,
                (delivery_key, render_id, channel, event_id, now),
            )
            delivered = self._fetchone(
                "SELECT * FROM delivery_receipt WHERE delivery_key = %s AND state = 'delivered'",
                (delivery_key,),
            )
            if delivered is not None:
                return self._delivery_claim_from_row(delivered)
            row = self._fetchone(
                """
                UPDATE delivery_receipt
                   SET state = 'claimed', claim_token = %s, lease_until = %s,
                       attempt = attempt + 1, claimed_at = %s, updated_at = %s,
                       failure = '', retryable = TRUE
                 WHERE delivery_key = %s
                   AND (state = 'pending'
                        OR (state = 'failed' AND (retryable IS NULL OR retryable = TRUE))
                        OR (state = 'claimed' AND lease_until < %s))
                RETURNING *
                """,
                (token, lease_until, now, now, delivery_key, now),
            )
        return None if row is None else self._delivery_claim_from_row(row)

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
        with self._write("delivery"):
            row = self._fetchone(
                """
                UPDATE delivery_receipt
                   SET state = 'delivered', claim_token = NULL, lease_until = NULL,
                       delivered_at = %s, finished_at = %s,
                       transport_message_id = %s, latency_seconds = %s,
                       artifact_paths = %s, body_ref = %s,
                       retryable = FALSE, updated_at = %s
                 WHERE delivery_key = %s AND state = 'claimed' AND claim_token = %s
                RETURNING *
                """,
                (
                    delivered_at,
                    delivered_at,
                    transport_message_id,
                    latency_seconds,
                    Jsonb(list(artifact_paths)),
                    artifact_paths[0] if artifact_paths else None,
                    delivered_at,
                    delivery_key,
                    claim_token,
                ),
            )
        if row is None:
            raise ValueError("delivery completion requires the active claim token")
        return self._delivery_receipt_from_row(row)

    def prepare_delivery(
        self, delivery_key: str, claim_token: str, manifest: DeliveryManifest
    ) -> None:
        if manifest.delivery_key != delivery_key:
            raise ValueError("delivery manifest does not match its claim")
        with self._write("delivery"):
            result = self._conn.execute(
                """UPDATE delivery_receipt SET manifest=%s, updated_at=now()
                   WHERE delivery_key=%s AND state='claimed' AND claim_token=%s""",
                (Jsonb(manifest.model_dump(mode="json")), delivery_key, claim_token),
            )
        if result.rowcount != 1:
            raise ValueError("delivery preparation requires the active claim token")

    def mark_delivery_accepted(
        self,
        delivery_key: str,
        claim_token: str,
        *,
        transport_message_id: str,
        accepted_at: datetime,
    ) -> None:
        with self._write("delivery"):
            result = self._conn.execute(
                """UPDATE delivery_receipt
                      SET transport_message_id=%s, accepted_at=%s, updated_at=%s
                    WHERE delivery_key=%s AND state='claimed' AND claim_token=%s""",
                (transport_message_id, accepted_at, accepted_at, delivery_key, claim_token),
            )
        if result.rowcount != 1:
            raise ValueError("delivery acceptance requires the active claim token")

    def fail_delivery(
        self, delivery_key: str, claim_token: str, *, reason: str, retryable: bool, now: datetime
    ) -> None:
        with self._write("delivery"):
            result = self._conn.execute(
                """
                UPDATE delivery_receipt
                   SET state = 'failed', claim_token = NULL, lease_until = NULL,
                       finished_at = %s, failure = %s, retryable = %s, updated_at = %s
                 WHERE delivery_key = %s AND state = 'claimed' AND claim_token = %s
                """,
                (now, reason, retryable, now, delivery_key, claim_token),
            )
        if result.rowcount != 1:
            raise ValueError("delivery failure requires the active claim token")

    def delivery_receipt(self, delivery_key: str) -> DeliveryReceipt | None:
        row = self._fetchone(
            "SELECT * FROM delivery_receipt WHERE delivery_key = %s AND state = 'delivered'",
            (delivery_key,),
        )
        return None if row is None else self._delivery_receipt_from_row(row)

    def delivery_claims_for_recovery(self, *, channel: str, now: datetime) -> list[DeliveryClaim]:
        rows = self._fetchall(
            """SELECT * FROM delivery_receipt
                WHERE channel=%s AND state='claimed'
                  AND (accepted_at IS NOT NULL OR lease_until IS NULL OR lease_until < %s)
                ORDER BY claimed_at, delivery_key""",
            (channel, now),
        )
        return [self._delivery_claim_from_row(row) for row in rows]

    def release_delivery(
        self, delivery_key: str, claim_token: str, *, reason: str, now: datetime
    ) -> None:
        with self._write("delivery"):
            result = self._conn.execute(
                """UPDATE delivery_receipt
                      SET state='failed', claim_token=NULL, lease_until=NULL,
                          finished_at=%s, failure=%s, retryable=TRUE,
                          transport_message_id=NULL, accepted_at=NULL, updated_at=%s
                    WHERE delivery_key=%s AND state='claimed' AND claim_token=%s""",
                (now, reason, now, delivery_key, claim_token),
            )
        if result.rowcount != 1:
            raise ValueError("delivery release requires the active claim token")

    def list_uncertain_deliveries(self) -> list[DeliveryClaim]:
        rows = self._fetchall(
            """SELECT * FROM delivery_receipt
                WHERE state = 'failed' AND retryable IS FALSE
                ORDER BY finished_at DESC NULLS LAST, updated_at DESC"""
        )
        return [self._delivery_claim_from_row(row) for row in rows]

    def resolve_delivery(self, delivery_key: str, *, sent: bool, note: str = "") -> DeliveryClaim:
        """Settle an uncertain send. Refuses anything that isn't currently uncertain
        (``state = 'failed' AND retryable IS FALSE``); that check lives in the ``UPDATE``'s
        own ``WHERE`` clause so the check and the write are one atomic step."""
        now = datetime.now(tz=UTC)
        with self._write("delivery"):
            row = self._fetchone(
                "SELECT * FROM delivery_receipt WHERE delivery_key = %s", (delivery_key,)
            )
            if row is None:
                raise KeyError(delivery_key)
            if sent:
                confirmation_note = note or "operator confirmed delivered"
                updated = self._fetchone(
                    """
                    UPDATE delivery_receipt
                       SET state = 'delivered', claim_token = NULL, lease_until = NULL,
                           delivered_at = COALESCE(delivered_at, %s), finished_at = %s,
                           failure = %s, retryable = FALSE, updated_at = %s
                     WHERE delivery_key = %s AND state = 'failed' AND retryable IS FALSE
                    RETURNING *
                    """,
                    (now, now, confirmation_note, now, delivery_key),
                )
                if updated is None:
                    raise ValueError(
                        f"{delivery_key} is not an uncertain send (state={row['state']}); "
                        "nothing changed"
                    )
                render_id = RenderId(row["render_id"])
                if self.render_status(render_id) in {
                    RenderStatus.review_passed,
                    RenderStatus.review_passed_fallback,
                }:
                    self.transition(render_id, RenderStatus.delivered, by="delivery")
                if row.get("manifest"):
                    manifest = DeliveryManifest.model_validate(row["manifest"])
                    records_appearance = self.render_doc(render_id).kind is not RenderKind.alert
                    if records_appearance:
                        record_fn = getattr(self, "record_appearance", None)
                        if callable(record_fn):
                            for hh in manifest.households:
                                try:
                                    record_fn(hh, render_id, updated["delivered_at"])
                                except Exception as exc:
                                    if exc.__class__.__name__ != "AppearanceImmutable":
                                        raise
                return self._delivery_claim_from_row(updated)
            else:
                not_sent_note = note or "operator marked not sent; retryable"
                updated = self._fetchone(
                    """
                    UPDATE delivery_receipt
                       SET state = 'failed', claim_token = NULL, lease_until = NULL,
                           failure = %s, retryable = TRUE, updated_at = %s
                     WHERE delivery_key = %s AND state = 'failed' AND retryable IS FALSE
                    RETURNING *
                    """,
                    (not_sent_note, now, delivery_key),
                )
                if updated is None:
                    raise ValueError(
                        f"{delivery_key} is not an uncertain send (state={row['state']}); "
                        "nothing changed"
                    )
                return self._delivery_claim_from_row(updated)

    def delivery_artifacts(self, render_id: RenderId, *, channel: str) -> tuple[str, ...]:
        row = self._fetchone(
            """SELECT artifact_paths FROM delivery_receipt
                WHERE render_id=%s AND channel=%s AND state='delivered'
                ORDER BY finished_at DESC NULLS LAST LIMIT 1""",
            (render_id, channel),
        )
        return tuple(row["artifact_paths"] or ()) if row else ()

    def transition(
        self,
        render_id: RenderId,
        to: RenderStatus,
        by: str,
        *,
        code_gate_passed: bool = False,
        fallback_checksum: str | None = None,
    ) -> None:
        """Enforce the ordinary review path and the one code-gated alert bypass."""
        row = self._fetchone(
            "SELECT kind, status, person_id, household_id FROM render WHERE render_id = %s",
            (render_id,),
        )
        if row is None:
            raise KeyError(render_id)
        current = RenderStatus(row["status"])
        validate_review_transition(
            self.render_doc(render_id), to, by, self.review_verdict(render_id), fallback_checksum
        )
        allowed = RENDER_TRANSITIONS[current]
        alert_code_path = (
            RenderKind(row["kind"]) is RenderKind.alert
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
        now = _now()
        with self._write(by):
            self._conn.execute(
                """
                UPDATE render
                   SET status = %s::render_status,
                       review_verdict_history = CASE WHEN %s = 'review_pending' AND review_verdict IS NOT NULL
                           THEN review_verdict_history || jsonb_build_array(review_verdict) ELSE review_verdict_history END,
                       review_verdict = CASE WHEN %s = 'review_pending' THEN NULL ELSE review_verdict END,
                       reviewed_by = CASE WHEN %s IN ('review_passed','review_pending','review_passed_fallback','review_held')
                                          THEN %s ELSE reviewed_by END,
                       reviewed_at = CASE WHEN %s IN ('review_passed','review_pending','review_passed_fallback','review_held')
                                          THEN %s ELSE reviewed_at END,
                       delivered_at = CASE WHEN %s = 'delivered' THEN %s ELSE delivered_at END
                 WHERE render_id = %s
                """,
                (
                    to.value,
                    to.value,
                    to.value,
                    to.value,
                    by,
                    to.value,
                    now,
                    to.value,
                    now,
                    render_id,
                ),
            )
            if alert_code_path:
                self._conn.execute(
                    """
                    INSERT INTO render_gate_proof
                        (render_id, gate_kind, gate_version, passed, checked_at, evaluation_run_id)
                    SELECT %s,%s,%s,TRUE,%s,evaluation_run_id FROM render WHERE render_id=%s
                    ON CONFLICT (render_id) DO NOTHING
                    """,
                    (render_id, ALERT_CODE_GATE_KIND, ALERT_CODE_GATE_VERSION, now, render_id),
                )

    def render_status(self, render_id: RenderId) -> RenderStatus:
        row = self._fetchone("SELECT status FROM render WHERE render_id = %s", (render_id,))
        if row is None:
            raise KeyError(render_id)
        return RenderStatus(row["status"])

    def latest_digest_render_status(self) -> RenderStatus | None:
        """Return the newest digest's actual render status, including held/fallback states."""
        row = self._fetchone(
            """SELECT status FROM render WHERE kind = 'digest'
               ORDER BY created_at DESC, render_id DESC LIMIT 1"""
        )
        return None if row is None else RenderStatus(row["status"])

    def record_review_verdict(self, render_id: RenderId, record: ReviewVerdictRecord) -> None:
        with self._write("gates"):
            row = self._fetchone(
                "SELECT doc, status, review_verdict FROM render WHERE render_id=%s FOR UPDATE",
                (render_id,),
            )
            if row is None:
                raise KeyError(render_id)
            existing = (
                ReviewVerdictRecord.model_validate(row["review_verdict"])
                if row["review_verdict"]
                else None
            )
            validate_review_record(
                RenderDoc.model_validate(row["doc"]), RenderStatus(row["status"]), existing, record
            )
            if existing != record:
                self._conn.execute(
                    "UPDATE render SET review_verdict=%s WHERE render_id=%s",
                    (Jsonb(record.model_dump(mode="json")), render_id),
                )

    def review_verdict(self, render_id: RenderId) -> ReviewVerdictRecord | None:
        row = self._fetchone("SELECT review_verdict FROM render WHERE render_id=%s", (render_id,))
        if row is None:
            raise KeyError(render_id)
        return (
            ReviewVerdictRecord.model_validate(row["review_verdict"])
            if row["review_verdict"]
            else None
        )

    def render_doc(self, render_id: RenderId) -> RenderDoc:
        row = self._fetchone("SELECT doc FROM render WHERE render_id = %s", (render_id,))
        if row is None:
            raise KeyError(render_id)
        return RenderDoc.model_validate(row["doc"])

    def alert_gate_proof(self, render_id: RenderId) -> RenderGateProof | None:
        row = self._fetchone(
            "SELECT * FROM render_gate_proof WHERE render_id = %s AND passed", (render_id,)
        )
        if row is None:
            return None
        return RenderGateProof(
            render_id=RenderId(row["render_id"]),
            evaluation_run_id=(
                EvaluationRunId(row["evaluation_run_id"]) if row.get("evaluation_run_id") else None
            ),
            gate_kind=row["gate_kind"],
            gate_version=row["gate_version"],
            passed=row["passed"],
            checked_at=row["checked_at"],
        )

    def delivered_digest(self, period: DateRange | RenderPeriod | str) -> RenderId | None:
        """Return the existing delivered render for one weekly period, if any."""
        from mip_contracts.render import RenderPeriod

        if isinstance(period, DateRange):
            typed_period = str(RenderPeriod.from_date(period.end))
            title = (
                "Member Intelligence Digest — "
                f"{period.start.isoformat()} to {period.end.isoformat()}"
            )
            identity_sql = """
                ((doc ? 'period' AND doc->>'period' = %s)
                 OR (NOT (doc ? 'period') AND doc->>'title' = %s))
            """
            params: tuple[Any, ...] = (typed_period, title)
        elif isinstance(period, RenderPeriod):
            identity_sql = "doc ? 'period' AND doc->>'period' = %s"
            params = (str(period),)
        else:
            identity_sql = "NOT (doc ? 'period') AND doc->>'title' = %s"
            params = (period,)
        row = self._fetchone(
            f"""
            SELECT render_id
              FROM render
             WHERE kind = 'digest'
               AND status IN ('delivered', 'actioned', 'dismissed')
               AND {identity_sql}
             ORDER BY delivered_at DESC NULLS LAST, created_at DESC
             LIMIT 1
            """,  # nosec B608
            params,
        )
        return None if row is None else RenderId(row["render_id"])

    def record_render_rejection(self, render_id: RenderId, reasons: list[str]) -> None:
        if self._fetchone("SELECT 1 FROM render WHERE render_id = %s", (render_id,)) is None:
            raise KeyError(render_id)
        with self._write("gates"):
            self._conn.execute(
                "UPDATE render SET review_reasons = %s WHERE render_id = %s",
                (Jsonb(list(reasons)), render_id),
            )

    def set_body_ref(self, render_id: RenderId, body_ref: str) -> None:
        """Where the rendered artefact landed — ``delivery`` writes the path here."""
        with self._write("delivery"):
            self._conn.execute(
                "UPDATE render SET body_ref = %s WHERE render_id = %s", (body_ref, render_id)
            )
