"""Bounded Phase 8.15 cross-source candidate linking.

Classification is intentionally conservative: opaque fuzzy tokens can rank a hold but only a
unique reviewed stable key can create an automatic link.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta

from mip_contracts.identity_linking import (
    EVIDENCE_CLASS_RANK,
    IdentityLinkAuthority,
    IdentityLinkBatchKey,
    IdentityLinkBatchReceipt,
    IdentityLinkBatchState,
    IdentityLinkClassMetrics,
    IdentityLinkEvidence,
    IdentityLinkEvidenceClass,
    IdentityLinkHold,
    IdentityLinkMetrics,
    IdentityLinkOutcomeState,
    IdentityLinkPage,
    IdentityLinkProposal,
    IdentityLinkRecord,
    IdentityLinkRecordOutcome,
    IdentityLinkStore,
    IdentityLinkStrength,
    IdentityLinkToken,
    IdentityLinkTokenKind,
    SyntheticIdentityTruth,
    build_identity_link_evidence,
    build_identity_link_proposal,
    identity_link_id,
)


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _token_map(record: IdentityLinkRecord) -> dict[IdentityLinkTokenKind, set[str]]:
    values: dict[IdentityLinkTokenKind, set[str]] = defaultdict(set)
    for token in record.tokens:
        values[token.kind].add(token.token_hash)
    return values


def _matching_tokens(
    left: IdentityLinkRecord, right: IdentityLinkRecord
) -> tuple[IdentityLinkToken, ...]:
    right_values = {(token.kind, token.token_hash): token for token in right.tokens}
    return tuple(
        sorted(
            (
                token
                for token in left.tokens
                if (token.kind, token.token_hash) in right_values
                and (
                    token.kind is not IdentityLinkTokenKind.stable_shared_key
                    or token.authority_ref
                    == right_values[(token.kind, token.token_hash)].authority_ref
                )
            ),
            key=lambda item: (item.kind.value, item.token_hash),
        )
    )


def classify_identity_link(
    left: IdentityLinkRecord,
    right: IdentityLinkRecord,
    *,
    policy_checksum: str,
    stable_key_unique: bool,
) -> IdentityLinkEvidence | None:
    """Classify one candidate pair without turning proposal evidence into authority."""
    if (
        left.evidence_scope is not right.evidence_scope
        or left.origin_class is not right.origin_class
        or left.source_id == right.source_id
    ):
        return None
    matched = _matching_tokens(left, right)
    if not matched:
        return None
    kinds = {token.kind for token in matched}
    left_values = _token_map(left)
    right_values = _token_map(right)
    stable = IdentityLinkTokenKind.stable_shared_key in kinds
    email = IdentityLinkTokenKind.email in kinds
    phone = IdentityLinkTokenKind.phone in kinds
    name = IdentityLinkTokenKind.name in kinds
    municipality = IdentityLinkTokenKind.municipality in kinds
    household = IdentityLinkTokenKind.household in kinds
    season = IdentityLinkTokenKind.season in kinds

    if stable and stable_key_unique:
        evidence_class = IdentityLinkEvidenceClass.stable_shared_key
        strength = IdentityLinkStrength.authoritative
    elif stable:
        evidence_class = IdentityLinkEvidenceClass.duplicate_guest
        strength = IdentityLinkStrength.ambiguous
    elif (
        name
        and (email or phone)
        and (
            bool(left_values[IdentityLinkTokenKind.season])
            and bool(right_values[IdentityLinkTokenKind.season])
            and not season
        )
    ):
        evidence_class = IdentityLinkEvidenceClass.seasonal_remint
        strength = IdentityLinkStrength.moderate
    elif email and phone or (phone and name and household):
        evidence_class = IdentityLinkEvidenceClass.exact_contact
        strength = IdentityLinkStrength.strong
    elif household and not name and (email or phone):
        evidence_class = IdentityLinkEvidenceClass.name_change_household
        strength = IdentityLinkStrength.strong
    elif name and not household and (email or phone):
        evidence_class = IdentityLinkEvidenceClass.household_reshuffle
        strength = IdentityLinkStrength.moderate
    elif email and not household:
        evidence_class = IdentityLinkEvidenceClass.shared_family_contact
        # A contact shared across subjects is useful review evidence, but is explicitly
        # demoted below exact-contact evidence and can never become merge authority.
        strength = IdentityLinkStrength.moderate
    elif name and municipality:
        evidence_class = IdentityLinkEvidenceClass.same_name_catchment
        strength = IdentityLinkStrength.ambiguous
    elif email or phone or name or household:
        evidence_class = IdentityLinkEvidenceClass.insufficient
        strength = IdentityLinkStrength.insufficient
    else:
        return None
    return build_identity_link_evidence(
        evidence_class=evidence_class,
        strength=strength,
        matched_tokens=matched,
        policy_checksum=policy_checksum,
    )


class IdentityLinkBatchRunner:
    """Run or resume one leased batch while retaining only one bounded page."""

    def __init__(
        self,
        store: IdentityLinkStore,
        *,
        clock: Callable[[], datetime] = _now,
        lease_seconds: int = 300,
    ) -> None:
        self.store = store
        self.clock = clock
        self.lease_seconds = lease_seconds

    def new_receipt(
        self,
        key: IdentityLinkBatchKey,
        *,
        page_size: int,
        candidate_limit: int,
        claim_token: str,
    ) -> IdentityLinkBatchReceipt:
        now = self.clock()
        return IdentityLinkBatchReceipt(
            batch_id=identity_link_id("batch", key.model_dump(mode="json")),
            key=key,
            state=IdentityLinkBatchState.running,
            claim_token=claim_token,
            page_size=page_size,
            candidate_limit=candidate_limit,
            started_at=now,
            lease_expires_at=now + timedelta(seconds=self.lease_seconds),
        )

    def run(
        self,
        receipt: IdentityLinkBatchReceipt,
        *,
        max_pages: int | None = None,
    ) -> IdentityLinkBatchReceipt | None:
        claimed = self.store.claim_identity_link_batch(receipt)
        if claimed is None or claimed.state is IdentityLinkBatchState.complete:
            return claimed
        pages = 0
        while max_pages is None or pages < max_pages:
            records = self.store.identity_link_record_page(
                claimed.key, claimed.cursor, claimed.page_size
            )
            if not records:
                page = IdentityLinkPage(
                    proposals=(),
                    holds=(),
                    outcomes=(),
                    next_cursor=claimed.cursor,
                    terminal=True,
                    peak_candidates_per_record=0,
                )
            else:
                page = self._classify_page(claimed, records)
            assert claimed.claim_token is not None
            claimed = self.store.commit_identity_link_page(
                claimed.batch_id, claimed.claim_token, page
            )
            pages += 1
            if claimed.state is IdentityLinkBatchState.complete:
                return claimed
        return claimed

    def _classify_page(
        self,
        receipt: IdentityLinkBatchReceipt,
        records: tuple[IdentityLinkRecord, ...],
    ) -> IdentityLinkPage:
        proposals: list[IdentityLinkProposal] = []
        holds: list[IdentityLinkHold] = []
        outcomes: list[IdentityLinkRecordOutcome] = []
        peak_candidates = 0
        at = receipt.started_at
        for left in records:
            candidates = self.store.identity_link_candidates(
                left, receipt.key, receipt.candidate_limit + 1
            )
            peak_candidates = max(peak_candidates, len(candidates))
            pair_rows: list[tuple[IdentityLinkRecord, IdentityLinkEvidence]] = []
            for right in candidates[: receipt.candidate_limit]:
                evidence = classify_identity_link(
                    left,
                    right,
                    policy_checksum=receipt.key.policy_checksum,
                    stable_key_unique=self.store.identity_link_authority_unique(
                        left, right, receipt.key
                    ),
                )
                if evidence is not None:
                    pair_rows.append((right, evidence))
            authoritative = [
                row
                for row in pair_rows
                if row[1].evidence_class is IdentityLinkEvidenceClass.stable_shared_key
            ]
            if len(authoritative) == 1:
                pair_rows = authoritative
            record_proposals: list[IdentityLinkProposal] = []
            for right, evidence in pair_rows:
                linked = evidence.evidence_class is IdentityLinkEvidenceClass.stable_shared_key
                proposal = build_identity_link_proposal(
                    batch_id=receipt.batch_id,
                    left_record_id=left.record_id,
                    right_record_id=right.record_id,
                    evidence=evidence,
                    state=(
                        IdentityLinkOutcomeState.linked if linked else IdentityLinkOutcomeState.held
                    ),
                    authority=(IdentityLinkAuthority.stable_shared_key if linked else None),
                    created_at=at,
                )
                proposals.append(proposal)
                record_proposals.append(proposal)
                if not linked:
                    holds.append(
                        IdentityLinkHold(
                            hold_id=identity_link_id("hold", {"proposal_id": proposal.proposal_id}),
                            proposal_id=proposal.proposal_id,
                            evidence_class=evidence.evidence_class,
                            strength=evidence.strength,
                            class_rank=EVIDENCE_CLASS_RANK[evidence.evidence_class],
                            created_at=at,
                        )
                    )
            if any(row.state is IdentityLinkOutcomeState.linked for row in record_proposals):
                state = IdentityLinkOutcomeState.linked
            elif record_proposals:
                state = IdentityLinkOutcomeState.held
            else:
                state = IdentityLinkOutcomeState.unlinkable
            outcomes.append(
                IdentityLinkRecordOutcome(
                    batch_id=receipt.batch_id,
                    left_record_id=left.record_id,
                    state=state,
                    proposal_ids=tuple(row.proposal_id for row in record_proposals),
                    recorded_at=at,
                )
            )
        return IdentityLinkPage(
            proposals=tuple(proposals),
            holds=tuple(holds),
            outcomes=tuple(outcomes),
            next_cursor=records[-1].record_id,
            terminal=len(records) < receipt.page_size,
            peak_candidates_per_record=min(peak_candidates, receipt.candidate_limit + 1),
        )


def calculate_identity_link_metrics(
    receipt: IdentityLinkBatchReceipt,
    proposals: Iterable[IdentityLinkProposal],
    records: Iterable[IdentityLinkRecord],
    truth: Iterable[SyntheticIdentityTruth] = (),
) -> IdentityLinkMetrics:
    """Compute exact fixture metrics; truth IDs never enter proposals or decisions."""
    proposal_rows = tuple(proposals)
    record_rows = tuple(records)
    truth_by_record = {row.record_id: row for row in truth}
    counts: dict[IdentityLinkEvidenceClass, list[int]] = {
        evidence_class: [0, 0, 0] for evidence_class in IdentityLinkEvidenceClass
    }
    predicted_by_left: dict[str, set[IdentityLinkEvidenceClass]] = defaultdict(set)
    for proposal in proposal_rows:
        evidence_class = proposal.evidence.evidence_class
        predicted_by_left[proposal.left_record_id].add(evidence_class)
        left_truth = truth_by_record.get(proposal.left_record_id)
        right_truth = truth_by_record.get(proposal.right_record_id)
        if left_truth is not None and right_truth is not None:
            counts[evidence_class][
                0 if left_truth.truth_entity_id == right_truth.truth_entity_id else 1
            ] += 1
    for record in record_rows:
        expected = truth_by_record.get(record.record_id)
        if (
            expected is not None
            and expected.expected_class is not None
            and expected.expected_class not in predicted_by_left.get(record.record_id, set())
        ):
            counts[expected.expected_class][2] += 1
    per_class: list[IdentityLinkClassMetrics] = []
    for evidence_class in IdentityLinkEvidenceClass:
        tp, fp, fn = counts[evidence_class]
        per_class.append(
            IdentityLinkClassMetrics(
                evidence_class=evidence_class,
                true_positive=tp,
                false_positive=fp,
                false_negative=fn,
                precision=(tp / (tp + fp) if tp + fp else None),
                recall=(tp / (tp + fn) if tp + fn else None),
            )
        )
    denominator = receipt.processed_count
    return IdentityLinkMetrics(
        batch_id=receipt.batch_id,
        total=denominator,
        linked=receipt.linked_count,
        held=receipt.held_count,
        unlinkable=receipt.unlinkable_count,
        link_rate=receipt.linked_count / denominator if denominator else 0,
        hold_rate=receipt.held_count / denominator if denominator else 0,
        unlinkable_rate=receipt.unlinkable_count / denominator if denominator else 0,
        per_class=tuple(per_class),
    )


__all__ = [
    "IdentityLinkBatchRunner",
    "calculate_identity_link_metrics",
    "classify_identity_link",
]
