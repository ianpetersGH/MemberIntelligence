"""PostgreSQL repository for bounded Phase 8.15 identity linking."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from mip_contracts.identity_linking import (
    IdentityLinkBatchKey,
    IdentityLinkBatchReceipt,
    IdentityLinkEvidenceClass,
    IdentityLinkHold,
    IdentityLinkPage,
    IdentityLinkProposal,
    IdentityLinkRecord,
    IdentityLinkResolution,
)
from mip_contracts.source_chassis import canonical_json

if TYPE_CHECKING:
    from ._base import _PostgresBase
else:
    _PostgresBase = object


def _model(model: type[Any], document: dict[str, Any]) -> Any:
    return model.model_validate_json(json.dumps(document, default=str))


def _batch_fingerprint(key: IdentityLinkBatchKey) -> str:
    return hashlib.sha256(canonical_json(key.model_dump(mode="json")).encode()).hexdigest()


class IdentityLinkingRepo(_PostgresBase):
    def put_identity_link_records(self, records: tuple[IdentityLinkRecord, ...]) -> None:
        self._fetchone(
            "SELECT public.identity_link_put_records('public',%s) AS inserted",
            (Jsonb([row.model_dump(mode="json") for row in records]),),
        )

    def identity_link_record(self, record_id: str) -> IdentityLinkRecord | None:
        row = self._fetchone(
            "SELECT record_json FROM public.identity_link_record WHERE record_id=%s",
            (record_id,),
        )
        return _model(IdentityLinkRecord, row["record_json"]) if row else None

    def identity_link_snapshot_checksum(self, key: IdentityLinkBatchKey) -> str:
        row = self._fetchone(
            """SELECT encode(sha256(convert_to(source_canonical_json(
                   coalesce(jsonb_agg(content_checksum ORDER BY content_checksum), '[]'::jsonb)
                 ),'UTF8')),'hex') AS checksum
               FROM public.identity_link_record
              WHERE source_id IN (%s,%s) AND evidence_scope=%s::public.evidence_scope
                AND origin_class=%s::public.first_party_origin_class AND effective_at<=%s
                AND (record_json->>'observed_at')::timestamptz<=%s""",
            (
                key.left_source_id,
                key.right_source_id,
                key.evidence_scope.value,
                key.origin_class.value,
                key.cutoff,
                key.cutoff,
            ),
        )
        assert row is not None
        return str(row["checksum"])

    def claim_identity_link_batch(
        self, receipt: IdentityLinkBatchReceipt
    ) -> IdentityLinkBatchReceipt | None:
        if receipt.claim_token is None:
            raise ValueError("identity link claim token is required")
        row = self._fetchone(
            "SELECT public.identity_link_claim_batch('public',%s,%s) AS document",
            (Jsonb(receipt.model_dump(mode="json")), receipt.claim_token),
        )
        assert row is not None
        stored = _model(IdentityLinkBatchReceipt, row["document"])
        if stored.state.value == "running" and stored.claim_token != receipt.claim_token:
            return None
        return stored

    def identity_link_batch(self, batch_id: str) -> IdentityLinkBatchReceipt | None:
        row = self._fetchone(
            "SELECT receipt_json FROM public.identity_link_batch WHERE batch_id=%s", (batch_id,)
        )
        return _model(IdentityLinkBatchReceipt, row["receipt_json"]) if row else None

    def identity_link_record_page(
        self, key: IdentityLinkBatchKey, cursor: str | None, limit: int
    ) -> tuple[IdentityLinkRecord, ...]:
        if limit < 1 or limit > 10_000:
            raise ValueError("identity link page limit must be between 1 and 10000")
        rows = self._fetchall(
            """SELECT record_json FROM public.identity_link_record
                WHERE source_id=%s AND evidence_scope=%s::public.evidence_scope
                  AND origin_class=%s::public.first_party_origin_class AND effective_at<=%s
                  AND (record_json->>'observed_at')::timestamptz<=%s
                  AND (%s::text IS NULL OR record_id>%s::text)
                ORDER BY record_id LIMIT %s""",
            (
                key.left_source_id,
                key.evidence_scope.value,
                key.origin_class.value,
                key.cutoff,
                key.cutoff,
                cursor,
                cursor,
                limit,
            ),
        )
        return tuple(_model(IdentityLinkRecord, row["record_json"]) for row in rows)

    def identity_link_candidates(
        self, record: IdentityLinkRecord, key: IdentityLinkBatchKey, limit: int
    ) -> tuple[IdentityLinkRecord, ...]:
        if limit < 1 or limit > 1_000:
            raise ValueError("identity link candidate limit must be between 1 and 1000")
        rows = self._fetchall(
            """WITH matched AS (
                 SELECT candidate.record_id,
                        count(*) FILTER (WHERE token.kind='stable_shared_key') AS authority_hits,
                        count(*) AS token_hits
                   FROM public.identity_link_token requested
                   JOIN public.identity_link_token token
                     ON token.kind=requested.kind AND token.token_hash=requested.token_hash
                   JOIN public.identity_link_record candidate ON candidate.record_id=token.record_id
                  WHERE requested.record_id=%s AND candidate.source_id=%s
                    AND candidate.evidence_scope=%s::public.evidence_scope
                    AND candidate.origin_class=%s::public.first_party_origin_class
                    AND candidate.effective_at<=%s
                    AND (candidate.record_json->>'observed_at')::timestamptz<=%s
                  GROUP BY candidate.record_id
               )
               SELECT record.record_json FROM matched
               JOIN public.identity_link_record record USING (record_id)
               ORDER BY authority_hits DESC,token_hits DESC,record.record_id LIMIT %s""",
            (
                record.record_id,
                key.right_source_id,
                key.evidence_scope.value,
                key.origin_class.value,
                key.cutoff,
                key.cutoff,
                limit,
            ),
        )
        return tuple(_model(IdentityLinkRecord, row["record_json"]) for row in rows)

    def identity_link_authority_unique(
        self,
        left: IdentityLinkRecord,
        right: IdentityLinkRecord,
        key: IdentityLinkBatchKey,
    ) -> bool:
        row = self._fetchone(
            """WITH shared AS (
                 SELECT l.token_hash,l.authority_ref
                 FROM public.identity_link_token l JOIN public.identity_link_token r
                   ON r.kind=l.kind AND r.token_hash=l.token_hash
                  AND r.authority_ref=l.authority_ref
                 WHERE l.record_id=%s AND r.record_id=%s
                   AND l.kind='stable_shared_key' AND l.authoritative AND r.authoritative
               )
               SELECT count(*)=1 AND bool_and(
                 (SELECT count(*) FROM public.identity_link_token token
                   JOIN public.identity_link_record record USING(record_id)
                  WHERE token.kind='stable_shared_key' AND token.token_hash=shared.token_hash
                    AND token.authority_ref=shared.authority_ref
                    AND record.source_id=%s
                    AND record.evidence_scope=%s::public.evidence_scope
                    AND record.origin_class=%s::public.first_party_origin_class
                    AND record.effective_at<=%s
                    AND (record.record_json->>'observed_at')::timestamptz<=%s)=1
                 AND
                 (SELECT count(*) FROM public.identity_link_token token
                   JOIN public.identity_link_record record USING(record_id)
                  WHERE token.kind='stable_shared_key' AND token.token_hash=shared.token_hash
                    AND token.authority_ref=shared.authority_ref
                    AND record.source_id=%s
                    AND record.evidence_scope=%s::public.evidence_scope
                    AND record.origin_class=%s::public.first_party_origin_class
                    AND record.effective_at<=%s
                    AND (record.record_json->>'observed_at')::timestamptz<=%s)=1
               ) AS allowed FROM shared""",
            (
                left.record_id,
                right.record_id,
                key.left_source_id,
                key.evidence_scope.value,
                key.origin_class.value,
                key.cutoff,
                key.cutoff,
                key.right_source_id,
                key.evidence_scope.value,
                key.origin_class.value,
                key.cutoff,
                key.cutoff,
            ),
        )
        return bool(row and row["allowed"])

    def commit_identity_link_page(
        self, batch_id: str, claim_token: str, page: IdentityLinkPage
    ) -> IdentityLinkBatchReceipt:
        row = self._fetchone(
            "SELECT public.identity_link_commit_page('public',%s,%s,%s) AS document",
            (batch_id, claim_token, Jsonb(page.model_dump(mode="json"))),
        )
        assert row is not None
        return _model(IdentityLinkBatchReceipt, row["document"])

    def identity_link_proposals(self, batch_id: str) -> tuple[IdentityLinkProposal, ...]:
        rows = self._fetchall(
            "SELECT proposal_json FROM public.identity_link_proposal WHERE batch_id=%s ORDER BY proposal_id",
            (batch_id,),
        )
        return tuple(_model(IdentityLinkProposal, row["proposal_json"]) for row in rows)

    def identity_link_records_for_batch(
        self, key: IdentityLinkBatchKey
    ) -> tuple[IdentityLinkRecord, ...]:
        rows = self._fetchall(
            """SELECT record_json FROM public.identity_link_record
                WHERE source_id IN (%s,%s) AND evidence_scope=%s::public.evidence_scope
                  AND origin_class=%s::public.first_party_origin_class AND effective_at<=%s
                  AND (record_json->>'observed_at')::timestamptz<=%s
                ORDER BY record_id""",
            (
                key.left_source_id,
                key.right_source_id,
                key.evidence_scope.value,
                key.origin_class.value,
                key.cutoff,
                key.cutoff,
            ),
        )
        return tuple(_model(IdentityLinkRecord, row["record_json"]) for row in rows)

    def open_identity_link_holds(
        self,
        evidence_class: IdentityLinkEvidenceClass | None = None,
        *,
        after: str | None = None,
        limit: int = 100,
    ) -> tuple[IdentityLinkHold, ...]:
        if limit < 1 or limit > 1_000:
            raise ValueError("identity link hold limit must be between 1 and 1000")
        rows = self._fetchall(
            """WITH eligible AS (
                 SELECT hold_json,hold_id,class_rank,created_at,
                        CASE hold_json->>'strength'
                          WHEN 'authoritative' THEN 5 WHEN 'strong' THEN 4
                          WHEN 'moderate' THEN 3 WHEN 'ambiguous' THEN 2 ELSE 1
                        END AS strength_rank
                   FROM public.identity_link_hold hold
                  WHERE (%s::text IS NULL
                         OR evidence_class=%s::public.identity_link_evidence_class)
                    AND NOT EXISTS (
                      SELECT 1 FROM public.identity_link_resolution resolution
                       WHERE resolution.hold_id=hold.hold_id)
               ), ordered AS (
                 SELECT hold_json,hold_id,row_number() OVER (
                          ORDER BY class_rank DESC,strength_rank DESC,created_at,hold_id
                        ) AS position
                   FROM eligible
               )
               SELECT hold_json FROM ordered
                WHERE %s::text IS NULL OR position>(
                  SELECT position FROM ordered WHERE hold_id=%s::text)
                ORDER BY position LIMIT %s""",
            (
                evidence_class.value if evidence_class else None,
                evidence_class.value if evidence_class else None,
                after,
                after,
                limit,
            ),
        )
        return tuple(_model(IdentityLinkHold, row["hold_json"]) for row in rows)

    def identity_link_hold_bucket_counts(self) -> dict[IdentityLinkEvidenceClass, int]:
        rows = self._fetchall(
            """SELECT hold.evidence_class,count(*) AS total FROM public.identity_link_hold hold
                WHERE NOT EXISTS (SELECT 1 FROM public.identity_link_resolution resolution
                                   WHERE resolution.hold_id=hold.hold_id)
                GROUP BY hold.evidence_class"""
        )
        return {IdentityLinkEvidenceClass(row["evidence_class"]): row["total"] for row in rows}

    def resolve_identity_link_hold(
        self, resolution: IdentityLinkResolution
    ) -> IdentityLinkResolution:
        row = self._fetchone(
            "SELECT public.identity_link_resolve_hold('public',%s) AS document",
            (Jsonb(resolution.model_dump(mode="json")),),
        )
        assert row is not None
        return _model(IdentityLinkResolution, row["document"])

    def bulk_resolve_identity_link_holds(self, *args: Any, **kwargs: Any) -> None:
        raise ValueError("ambiguous identity link hold classes cannot be bulk-resolved")

    def sample_identity_link_holds(
        self, evidence_class: IdentityLinkEvidenceClass, *, seed: str, limit: int
    ) -> tuple[IdentityLinkHold, ...]:
        if limit < 1 or limit > 1_000:
            raise ValueError("identity link sample limit must be between 1 and 1000")
        rows = self._fetchall(
            """SELECT hold_json FROM public.identity_link_hold hold
                WHERE evidence_class=%s::public.identity_link_evidence_class
                  AND NOT EXISTS (SELECT 1 FROM public.identity_link_resolution resolution
                                   WHERE resolution.hold_id=hold.hold_id)
                ORDER BY encode(sha256(convert_to(source_canonical_json(
                  jsonb_build_array(%s::text,evidence_class::text,hold_id)),'UTF8')),'hex'),hold_id
                LIMIT %s""",
            (evidence_class.value, seed, limit),
        )
        return tuple(_model(IdentityLinkHold, row["hold_json"]) for row in rows)


__all__ = ["IdentityLinkingRepo"]
