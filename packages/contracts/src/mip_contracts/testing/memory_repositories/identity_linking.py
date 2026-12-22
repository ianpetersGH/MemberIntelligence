"""In-memory Phase 8.15 identity-link repository."""

from __future__ import annotations

from datetime import UTC, datetime
from threading import RLock
from typing import TYPE_CHECKING, Any

from mip_contracts.identity_linking import (
    IdentityLinkBatchKey,
    IdentityLinkBatchReceipt,
    IdentityLinkBatchState,
    IdentityLinkEvidenceClass,
    IdentityLinkHold,
    IdentityLinkPage,
    IdentityLinkProposal,
    IdentityLinkRecord,
    IdentityLinkResolution,
    IdentityLinkStrength,
    IdentityLinkTokenKind,
    identity_link_checksum,
)

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


_STRENGTH_RANK = {
    IdentityLinkStrength.authoritative: 5,
    IdentityLinkStrength.strong: 4,
    IdentityLinkStrength.moderate: 3,
    IdentityLinkStrength.ambiguous: 2,
    IdentityLinkStrength.insufficient: 1,
}


class IdentityLinkingRepo(_InMemoryBase):
    def _identity_link_state(self) -> None:
        if hasattr(self, "_identity_link_records"):
            return
        self._identity_link_records: dict[str, IdentityLinkRecord] = {}
        self._identity_link_token_index: dict[
            tuple[str, object, object, object, str, str | None], set[str]
        ] = {}
        self._identity_link_batches: dict[str, IdentityLinkBatchReceipt] = {}
        self._identity_link_proposals: dict[str, IdentityLinkProposal] = {}
        self._identity_link_holds: dict[str, IdentityLinkHold] = {}
        self._identity_link_resolutions: dict[str, IdentityLinkResolution] = {}
        self._identity_link_outcomes: dict[tuple[str, str], Any] = {}
        self._identity_link_lock = RLock()

    def put_identity_link_records(self, records: tuple[IdentityLinkRecord, ...]) -> None:
        self._identity_link_state()
        with self._identity_link_lock:
            for record in records:
                subject = self.first_party_subject(record.subject_node_id)
                revision = self.canonical_revision(record.canonical_revision_id)
                if subject is None or revision is None:
                    raise ValueError("identity link record requires exact canonical provenance")
                if (
                    subject.source_id != record.source_id
                    or subject.evidence_scope is not record.evidence_scope
                    or subject.origin_class is not record.origin_class
                    or revision.provenance.source_id != record.source_id
                    or revision.provenance.evidence_scope is not record.evidence_scope
                    or revision.provenance.origin_class is not record.origin_class
                ):
                    raise ValueError("identity link record canonical provenance mismatch")
                old = self._identity_link_records.get(record.record_id)
                if old is not None and old != record:
                    raise ValueError("identity link record ID collision")
                self._identity_link_records[record.record_id] = record
                for token in record.tokens:
                    index_key = (
                        record.source_id,
                        record.evidence_scope,
                        record.origin_class,
                        token.kind,
                        token.token_hash,
                        token.authority_ref,
                    )
                    self._identity_link_token_index.setdefault(index_key, set()).add(
                        record.record_id
                    )

    def identity_link_record(self, record_id: str) -> IdentityLinkRecord | None:
        self._identity_link_state()
        return self._identity_link_records.get(record_id)

    def identity_link_snapshot_checksum(self, key: IdentityLinkBatchKey) -> str:
        self._identity_link_state()
        rows = [
            record.content_checksum
            for record in self._identity_link_records.values()
            if record.source_id in {key.left_source_id, key.right_source_id}
            and record.evidence_scope is key.evidence_scope
            and record.origin_class is key.origin_class
            and record.effective_at <= key.cutoff
            and record.observed_at <= key.cutoff
        ]
        return identity_link_checksum(sorted(rows))

    def claim_identity_link_batch(
        self, receipt: IdentityLinkBatchReceipt
    ) -> IdentityLinkBatchReceipt | None:
        self._identity_link_state()
        if self.identity_link_snapshot_checksum(receipt.key) != receipt.key.input_snapshot_checksum:
            raise ValueError("identity link input snapshot checksum mismatch")
        with self._identity_link_lock:
            old = self._identity_link_batches.get(receipt.batch_id)
            if old is None:
                self._identity_link_batches[receipt.batch_id] = receipt
                return receipt
            if old.key != receipt.key:
                raise ValueError("identity link batch ID collision")
            if old.state is IdentityLinkBatchState.complete:
                return old
            now = datetime.now(tz=UTC)
            if old.lease_expires_at is not None and old.lease_expires_at > now:
                if old.claim_token == receipt.claim_token:
                    return old
                return None
            recovered = old.model_copy(
                update={
                    "claim_token": receipt.claim_token,
                    "attempt": old.attempt + 1,
                    "lease_expires_at": receipt.lease_expires_at,
                }
            )
            self._identity_link_batches[receipt.batch_id] = recovered
            return recovered

    def identity_link_batch(self, batch_id: str) -> IdentityLinkBatchReceipt | None:
        self._identity_link_state()
        return self._identity_link_batches.get(batch_id)

    def identity_link_record_page(
        self, key: IdentityLinkBatchKey, cursor: str | None, limit: int
    ) -> tuple[IdentityLinkRecord, ...]:
        self._identity_link_state()
        rows = sorted(
            (
                record
                for record in self._identity_link_records.values()
                if record.source_id == key.left_source_id
                and record.evidence_scope is key.evidence_scope
                and record.origin_class is key.origin_class
                and record.effective_at <= key.cutoff
                and record.observed_at <= key.cutoff
                and (cursor is None or record.record_id > cursor)
            ),
            key=lambda record: record.record_id,
        )
        return tuple(rows[:limit])

    @staticmethod
    def _candidate_score(left: IdentityLinkRecord, right: IdentityLinkRecord) -> tuple[int, int]:
        right_tokens = {
            (token.kind, token.token_hash, token.authority_ref) for token in right.tokens
        }
        matched = [
            token
            for token in left.tokens
            if (token.kind, token.token_hash, token.authority_ref) in right_tokens
        ]
        authoritative = any(
            token.kind is IdentityLinkTokenKind.stable_shared_key for token in matched
        )
        return (1 if authoritative else 0, len(matched))

    def identity_link_candidates(
        self, record: IdentityLinkRecord, key: IdentityLinkBatchKey, limit: int
    ) -> tuple[IdentityLinkRecord, ...]:
        self._identity_link_state()
        # Fixed-size top-K: corpus size affects work, not retained per-run candidate memory.
        best: dict[str, tuple[tuple[int, int], IdentityLinkRecord]] = {}
        for token in record.tokens:
            index_key = (
                key.right_source_id,
                key.evidence_scope,
                key.origin_class,
                token.kind,
                token.token_hash,
                token.authority_ref,
            )
            for candidate_id in self._identity_link_token_index.get(index_key, ()):
                candidate = self._identity_link_records[candidate_id]
                if candidate.effective_at > key.cutoff or candidate.observed_at > key.cutoff:
                    continue
                score = self._candidate_score(record, candidate)
                best[candidate.record_id] = (score, candidate)
                if len(best) > limit:
                    worst = min(best, key=lambda value: (best[value][0], value))
                    del best[worst]
        return tuple(
            row[1]
            for row in sorted(
                best.values(), key=lambda item: (item[0], item[1].record_id), reverse=True
            )
        )

    def identity_link_authority_unique(
        self,
        left: IdentityLinkRecord,
        right: IdentityLinkRecord,
        key: IdentityLinkBatchKey,
    ) -> bool:
        self._identity_link_state()
        right_stable = {
            (token.token_hash, token.authority_ref)
            for token in right.tokens
            if token.kind is IdentityLinkTokenKind.stable_shared_key
        }
        shared = [
            (token.token_hash, token.authority_ref)
            for token in left.tokens
            if token.kind is IdentityLinkTokenKind.stable_shared_key
            and (token.token_hash, token.authority_ref) in right_stable
        ]
        for token_hash, authority_ref in shared:
            counts: dict[str, int] = {}
            for source_id in (key.left_source_id, key.right_source_id):
                index_key = (
                    source_id,
                    key.evidence_scope,
                    key.origin_class,
                    IdentityLinkTokenKind.stable_shared_key,
                    token_hash,
                    authority_ref,
                )
                counts[source_id] = sum(
                    self._identity_link_records[record_id].effective_at <= key.cutoff
                    and self._identity_link_records[record_id].observed_at <= key.cutoff
                    for record_id in self._identity_link_token_index.get(index_key, ())
                )
            if counts == {key.left_source_id: 1, key.right_source_id: 1}:
                return True
        return False

    def commit_identity_link_page(
        self, batch_id: str, claim_token: str, page: IdentityLinkPage
    ) -> IdentityLinkBatchReceipt:
        self._identity_link_state()
        with self._identity_link_lock:
            receipt = self._identity_link_batches.get(batch_id)
            if (
                receipt is None
                or receipt.state is not IdentityLinkBatchState.running
                or receipt.claim_token != claim_token
            ):
                raise ValueError("unknown identity link batch claim")
            proposal_ids = {proposal.proposal_id for proposal in page.proposals}
            for proposal in page.proposals:
                if proposal.batch_id != batch_id:
                    raise ValueError("identity link proposal belongs to another batch")
                left = self._identity_link_records.get(proposal.left_record_id)
                right = self._identity_link_records.get(proposal.right_record_id)
                if left is None or right is None:
                    raise ValueError("identity link proposal record is absent")
                if proposal.state.value == "linked" and not self.identity_link_authority_unique(
                    left, right, receipt.key
                ):
                    raise ValueError("automatic identity link lacks unique stable-key authority")
                old = self._identity_link_proposals.get(proposal.proposal_id)
                if old is not None and old != proposal:
                    raise ValueError("identity link proposal ID collision")
            for hold in page.holds:
                if (
                    hold.proposal_id not in proposal_ids
                    and hold.proposal_id not in self._identity_link_proposals
                ):
                    raise ValueError("identity link hold proposal is absent")
                old = self._identity_link_holds.get(hold.hold_id)
                if old is not None and old != hold:
                    raise ValueError("identity link hold ID collision")
            for outcome in page.outcomes:
                if outcome.batch_id != batch_id:
                    raise ValueError("identity link outcome belongs to another batch")
                old = self._identity_link_outcomes.get((batch_id, outcome.left_record_id))
                if old is not None and old != outcome:
                    raise ValueError("identity link outcome collision")
            self._identity_link_proposals.update(
                {proposal.proposal_id: proposal for proposal in page.proposals}
            )
            self._identity_link_holds.update({hold.hold_id: hold for hold in page.holds})
            self._identity_link_outcomes.update(
                {(batch_id, outcome.left_record_id): outcome for outcome in page.outcomes}
            )
            outcomes = [
                outcome
                for (owner, _), outcome in self._identity_link_outcomes.items()
                if owner == batch_id
            ]
            updates: dict[str, Any] = {
                "cursor": page.next_cursor,
                "processed_count": len(outcomes),
                "linked_count": sum(row.state.value == "linked" for row in outcomes),
                "held_count": sum(row.state.value == "held" for row in outcomes),
                "unlinkable_count": sum(row.state.value == "unlinkable" for row in outcomes),
                "peak_page_records": max(receipt.peak_page_records, len(page.outcomes)),
                "peak_candidates_per_record": max(
                    receipt.peak_candidates_per_record, page.peak_candidates_per_record
                ),
            }
            if page.terminal:
                updates.update(
                    {
                        "state": IdentityLinkBatchState.complete,
                        "claim_token": None,
                        "lease_expires_at": None,
                        "completed_at": datetime.now(tz=UTC),
                    }
                )
            updated = receipt.model_copy(update=updates)
            self._identity_link_batches[batch_id] = updated
            return updated

    def identity_link_proposals(self, batch_id: str) -> tuple[IdentityLinkProposal, ...]:
        self._identity_link_state()
        return tuple(
            sorted(
                (row for row in self._identity_link_proposals.values() if row.batch_id == batch_id),
                key=lambda row: row.proposal_id,
            )
        )

    def identity_link_records_for_batch(
        self, key: IdentityLinkBatchKey
    ) -> tuple[IdentityLinkRecord, ...]:
        self._identity_link_state()
        return tuple(
            sorted(
                (
                    row
                    for row in self._identity_link_records.values()
                    if row.source_id in {key.left_source_id, key.right_source_id}
                    and row.evidence_scope is key.evidence_scope
                    and row.origin_class is key.origin_class
                    and row.effective_at <= key.cutoff
                    and row.observed_at <= key.cutoff
                ),
                key=lambda row: row.record_id,
            )
        )

    def open_identity_link_holds(
        self,
        evidence_class: IdentityLinkEvidenceClass | None = None,
        *,
        after: str | None = None,
        limit: int = 100,
    ) -> tuple[IdentityLinkHold, ...]:
        self._identity_link_state()
        rows = sorted(
            (
                hold
                for hold in self._identity_link_holds.values()
                if hold.hold_id not in self._identity_link_resolutions
                and (evidence_class is None or hold.evidence_class is evidence_class)
            ),
            key=lambda hold: (
                -hold.class_rank,
                -_STRENGTH_RANK[hold.strength],
                hold.created_at,
                hold.hold_id,
            ),
        )
        if after is not None:
            try:
                rows = rows[
                    1 + next(index for index, row in enumerate(rows) if row.hold_id == after) :
                ]
            except StopIteration:
                rows = []
        return tuple(rows[:limit])

    def identity_link_hold_bucket_counts(self) -> dict[IdentityLinkEvidenceClass, int]:
        self._identity_link_state()
        return {
            evidence_class: sum(
                hold.evidence_class is evidence_class
                and hold.hold_id not in self._identity_link_resolutions
                for hold in self._identity_link_holds.values()
            )
            for evidence_class in IdentityLinkEvidenceClass
        }

    def resolve_identity_link_hold(
        self, resolution: IdentityLinkResolution
    ) -> IdentityLinkResolution:
        self._identity_link_state()
        with self._identity_link_lock:
            if resolution.hold_id not in self._identity_link_holds:
                raise ValueError("unknown identity link hold")
            old = self._identity_link_resolutions.get(resolution.hold_id)
            if old is not None and old != resolution:
                raise ValueError("identity link hold is already resolved")
            self._identity_link_resolutions[resolution.hold_id] = resolution
            return resolution

    def bulk_resolve_identity_link_holds(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise ValueError("ambiguous identity link holds cannot be bulk-resolved")

    def sample_identity_link_holds(
        self, evidence_class: IdentityLinkEvidenceClass, *, seed: str, limit: int
    ) -> tuple[IdentityLinkHold, ...]:
        self._identity_link_state()
        if limit < 1 or limit > 1_000:
            raise ValueError("identity link sample limit must be between 1 and 1000")
        rows = list(self.open_identity_link_holds(evidence_class, limit=1_000_000))
        rows.sort(key=lambda row: identity_link_checksum([seed, evidence_class.value, row.hold_id]))
        return tuple(rows[:limit])


__all__ = ["IdentityLinkingRepo"]
