"""Pure, versioned Phase-8.3 entry detectors over canonical event revisions."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Iterable, cast

from mip_contracts.entry import CandidateEvent
from mip_contracts.enums import EntryKind
from mip_contracts.first_party import (
    AgeEligibility,
    CandidateAdmission,
    CanonicalBookingPartyObservation,
    CanonicalCRMLead,
    CanonicalCRMPipelineEvent,
    CanonicalEventRevision,
    CanonicalFamilyRelationshipObservation,
    CanonicalPOSCustomer,
    CanonicalPOSLineItem,
    CanonicalPOSReversal,
    CanonicalPOSTransaction,
    CanonicalRosterEvent,
    CanonicalStay,
    DetectorDecision,
    DetectorDecisionState,
    DetectorKind,
    DetectorPolicyVersion,
    DetectorReasonInputs,
    DetectorRule,
    OriginClass,
    PipelineClass,
    RosterClass,
    RosterStatus,
    StayState,
    TransactionState,
    canonical_json,
    detector_policy_checksum,
)
from mip_contracts.ids import EventId, HouseholdId, PersonId
from mip_contracts.source_chassis import EvidenceScope

DETECTOR_REGISTRY: tuple[DetectorKind, ...] = (
    DetectorKind.inbound_lead,
    DetectorKind.tied_passholder,
    DetectorKind.premium_ticket,
    DetectorKind.season_pass,
    DetectorKind.lodging,
    DetectorKind.lapsed_reactivated,
    DetectorKind.succession,
)


def _hash(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def _subject_for(revision: CanonicalEventRevision) -> str | None:
    body = revision.body
    for field in (
        "subject_node_id",
        "purchaser_subject_node_id",
        "beneficiary_subject_node_id",
        "booker_subject_node_id",
    ):
        value = getattr(body, field, None)
        if value:
            return str(value)
    return None


def _safety_revisions(
    subject: str, revisions: tuple[CanonicalEventRevision, ...]
) -> tuple[CanonicalEventRevision, ...]:
    latest: dict[str, CanonicalEventRevision] = {}
    for row in revisions:
        if _subject_for(row) != subject or not isinstance(
            row.body, (CanonicalRosterEvent, CanonicalPOSCustomer)
        ):
            continue
        key = row.body.event_kind.value
        old = latest.get(key)
        order = (
            row.effective_at,
            row.observed_at or row.effective_at,
            row.applied_at,
            row.revision_id,
        )
        if old is None or order > (
            old.effective_at,
            old.observed_at or old.effective_at,
            old.applied_at,
            old.revision_id,
        ):
            latest[key] = row
    return tuple(latest[key] for key in sorted(latest))


def _decision(
    *,
    rule: DetectorRule,
    policy: DetectorPolicyVersion,
    subject: str,
    revisions: Iterable[CanonicalEventRevision],
    cutoff: datetime,
    state: DetectorDecisionState,
    net_minor_units: int | None = None,
    net_quantity: int | None = None,
    party_size: int | None = None,
    count: int | None = None,
    premium_minor_units: int | None = None,
    total_minor_units: int | None = None,
    premium_mix: float | None = None,
    cadence_days: int | None = None,
    history_complete: bool = True,
    decided_at: datetime,
    prior_decision_id: str | None = None,
    invalidating_revision_id: str | None = None,
    parent_subject_node_id: str | None = None,
    relationship_revision_id: str | None = None,
) -> DetectorDecision:
    evidence = tuple(
        sorted(
            revisions,
            key=lambda row: (
                row.effective_at,
                row.observed_at or row.effective_at,
                row.applied_at,
                row.revision_id,
            ),
        )
    )
    reason = DetectorReasonInputs(
        detector=rule.detector,
        revision_ids=tuple(row.revision_id for row in evidence),
        subject_node_id=subject,
        net_minor_units=net_minor_units,
        net_quantity=net_quantity,
        party_size=party_size,
        count=count,
        premium_minor_units=premium_minor_units,
        total_minor_units=total_minor_units,
        premium_mix=premium_mix,
        cadence_days=cadence_days,
        history_window_days=rule.history_window_days,
        lapse_interval_days=rule.lapse_interval_days,
        first_at=min((row.effective_at for row in evidence), default=None),
        last_at=max((row.effective_at for row in evidence), default=None),
        history_complete=history_complete,
        threshold_minor_units=rule.threshold_minor_units,
        currency=rule.currency,
        parent_subject_node_id=parent_subject_node_id,
        relationship_revision_id=relationship_revision_id,
        eligibility_mapping_ref=rule.eligibility_mapping_ref,
    )
    reason_checksum = _hash(reason.model_dump(mode="json"))
    mapping_checksums = tuple(
        sorted({row.provenance.approved_mapping_checksum for row in evidence})
    )
    identity = [
        rule.detector.value,
        subject,
        cutoff.isoformat(),
        policy.policy_checksum,
        list(mapping_checksums),
        reason_checksum,
        state.value,
    ]
    return DetectorDecision(
        decision_id="detector-decision-" + _hash(identity),
        detector=rule.detector,
        state=state,
        subject_node_id=subject,
        evidence_scope=evidence[0].provenance.evidence_scope,
        origin_class=evidence[0].provenance.origin_class,
        policy_version=policy.version,
        policy_checksum=policy.policy_checksum,
        applied_config_checksum=policy.applied_config_checksum,
        reason_inputs=reason,
        reason_input_checksum=reason_checksum,
        mapping_checksums=mapping_checksums,
        cutoff=cutoff,
        strength=rule.entry_strength,
        prior_decision_id=prior_decision_id,
        invalidating_revision_id=invalidating_revision_id,
        decided_at=decided_at,
    )


def _transaction_net(
    transaction: CanonicalEventRevision,
    lines: tuple[CanonicalEventRevision, ...],
    reversals: tuple[CanonicalEventRevision, ...],
) -> tuple[int | None, tuple[CanonicalEventRevision, ...]]:
    body = transaction.body
    assert isinstance(body, CanonicalPOSTransaction)
    relevant = [transaction, *lines]
    if body.transaction_state in {TransactionState.refunded, TransactionState.voided}:
        return 0, tuple(relevant)
    deductions = 0
    for revision in reversals:
        reversal = revision.body
        assert isinstance(reversal, CanonicalPOSReversal)
        if reversal.currency != body.currency:
            continue
        if reversal.target_transaction_event_id == transaction.event_id or any(
            reversal.target_line_item_event_id == line.event_id for line in lines
        ):
            deductions += reversal.reversed_minor_units
            relevant.append(revision)
    if body.transaction_state is TransactionState.partially_refunded and deductions == 0:
        return None, tuple(relevant)
    line_total = sum(cast(CanonicalPOSLineItem, line.body).net_minor_units for line in lines)
    return max(0, line_total - deductions), tuple(relevant)


class FirstPartyDetectorEngine:
    """Evaluate all configured detectors without I/O, ranking, or implicit defaults."""

    def __init__(self, policy: DetectorPolicyVersion) -> None:
        if detector_policy_checksum(policy) != policy.policy_checksum:
            raise ValueError("detector policy checksum does not match content")
        configured = {rule.detector for rule in policy.rules}
        if not configured.issubset(DETECTOR_REGISTRY):
            raise ValueError("detector policy contains an unregistered detector")
        self.policy = policy

    def evaluate(
        self,
        revisions: tuple[CanonicalEventRevision, ...],
        *,
        cutoff: datetime,
        decided_at: datetime,
        prior_decisions: tuple[DetectorDecision, ...] = (),
        provisional_households: dict[str, str] | None = None,
        admit_production: bool = False,
    ) -> tuple[tuple[DetectorDecision, ...], tuple[CandidateAdmission, ...]]:
        selected: dict[str, CanonicalEventRevision] = {}
        for row in revisions:
            observed = row.observed_at or row.effective_at
            if (
                row.effective_at > cutoff
                or observed > cutoff
                or row.applied_at > cutoff
                or row.provenance.mapping_approved_at > cutoff
                or row.provenance.binding_approved_at > cutoff
            ):
                continue
            old = selected.get(row.event_id)
            key = (row.effective_at, observed, row.applied_at, row.revision_id)
            if old is None:
                selected[row.event_id] = row
                continue
            old_observed = old.observed_at or old.effective_at
            if key > (old.effective_at, old_observed, old.applied_at, old.revision_id):
                selected[row.event_id] = row
        current = tuple(selected.values())
        transactions = {
            row.event_id: row for row in current if isinstance(row.body, CanonicalPOSTransaction)
        }
        lines_by_tx: dict[str, list[CanonicalEventRevision]] = defaultdict(list)
        reversals = tuple(row for row in current if isinstance(row.body, CanonicalPOSReversal))
        for row in current:
            if isinstance(row.body, CanonicalPOSLineItem):
                lines_by_tx[row.body.transaction_event_id].append(row)
        decisions: list[DetectorDecision] = []
        for rule in self.policy.rules:
            candidates = self._evaluate_rule(
                rule, current, transactions, lines_by_tx, reversals, cutoff, decided_at
            )
            decisions.extend(candidates)
        decisions = self._apply_withdrawals(decisions, prior_decisions, decided_at)
        admissions: list[CandidateAdmission] = []
        households = provisional_households or {}
        if admit_production:
            strength_order = {
                detector: index for index, detector in enumerate(self.policy.stronger_entry_order)
            }
            by_subject: dict[str, list[DetectorDecision]] = defaultdict(list)
            for decision in decisions:
                if decision.state is DetectorDecisionState.eligible:
                    by_subject[decision.subject_node_id].append(decision)
            previous_by_subject: dict[str, DetectorDecision] = {}
            for previous in prior_decisions:
                if previous.state is not DetectorDecisionState.eligible:
                    continue
                previous_decision = previous_by_subject.get(previous.subject_node_id)
                if previous_decision is None or previous.decided_at > previous_decision.decided_at:
                    previous_by_subject[previous.subject_node_id] = previous
            for subject, eligible_rows in by_subject.items():
                decision = max(eligible_rows, key=lambda row: strength_order[row.detector])
                if (
                    decision.evidence_scope is not EvidenceScope.production
                    or decision.origin_class is not OriginClass.live
                ):
                    raise ValueError(
                        "fixture/shadow decisions can never become production admissions"
                    )
                prior_admission = previous_by_subject.get(subject)
                if (
                    prior_admission is not None
                    and prior_admission.decision_id != decision.decision_id
                ):
                    previous_rule = next(
                        rule
                        for rule in self.policy.rules
                        if rule.detector is prior_admission.detector
                    )
                    under_cooldown = cutoff.timestamp() < (
                        prior_admission.cutoff.timestamp() + previous_rule.cooldown_seconds
                    )
                    not_stronger = (
                        strength_order[decision.detector]
                        <= strength_order[prior_admission.detector]
                    )
                    if under_cooldown and not_stronger:
                        continue
                household = households.get(decision.subject_node_id)
                if household is None:
                    continue
                admissions.append(
                    CandidateAdmission(
                        effect_id="candidate-admission-"
                        + _hash([decision.decision_id, "eligible"]),
                        decision_id=decision.decision_id,
                        subject_node_id=decision.subject_node_id,
                        provisional_household_id=household,
                        evidence_scope=decision.evidence_scope,
                        origin_class=decision.origin_class,
                        applied_config_checksum=decision.applied_config_checksum,
                        candidate_event=CandidateEvent(
                            household=HouseholdId(household),
                            person=PersonId(
                                household.replace("first-party-household-", "first-party-person-")
                            ),
                            kind=EntryKind(decision.detector.value),
                            strength=decision.strength,
                            evidence_ref=EventId(
                                "candidate-admission-" + _hash([decision.decision_id, "eligible"])
                            ),
                            fired_at=decision.cutoff,
                            cooldown_until=decision.cutoff
                            + timedelta(
                                seconds=next(
                                    rule.cooldown_seconds
                                    for rule in self.policy.rules
                                    if rule.detector is decision.detector
                                )
                            ),
                            first_party_trigger=True,
                            surfaced_by=(
                                (
                                    "Member-parent "
                                    f"{decision.reason_inputs.parent_subject_node_id} via "
                                    f"{decision.reason_inputs.relationship_revision_id}"
                                )
                                if decision.detector is DetectorKind.succession
                                else (
                                    f"First-party {decision.detector.value}: {decision.decision_id}"
                                )
                            ),
                        ),
                        state="eligible",
                        admitted_at=decision.cutoff,
                    )
                )
            for decision in decisions:
                if decision.state is not DetectorDecisionState.withdrawn:
                    continue
                if (
                    decision.evidence_scope is not EvidenceScope.production
                    or decision.origin_class is not OriginClass.live
                    or decision.prior_decision_id is None
                ):
                    continue
                household = households.get(decision.subject_node_id)
                if household is None:
                    continue
                target = "candidate-admission-" + _hash([decision.prior_decision_id, "eligible"])
                effect = "candidate-admission-" + _hash([decision.decision_id, "withdrawn", target])
                admissions.append(
                    CandidateAdmission(
                        effect_id=effect,
                        decision_id=decision.decision_id,
                        subject_node_id=decision.subject_node_id,
                        provisional_household_id=household,
                        evidence_scope=decision.evidence_scope,
                        origin_class=decision.origin_class,
                        applied_config_checksum=decision.applied_config_checksum,
                        candidate_event=CandidateEvent(
                            household=HouseholdId(household),
                            person=PersonId(
                                household.replace("first-party-household-", "first-party-person-")
                            ),
                            kind=EntryKind(decision.detector.value),
                            strength=decision.strength,
                            evidence_ref=EventId(effect),
                            fired_at=decision.cutoff,
                            cooldown_until=decision.cutoff,
                            first_party_trigger=True,
                            surfaced_by=(
                                f"First-party {decision.detector.value} withdrawal: "
                                f"{decision.decision_id}"
                            ),
                        ),
                        state="withdrawn",
                        withdraws_effect_id=target,
                        admitted_at=decision.cutoff,
                        withdrawn_at=decision.cutoff,
                    )
                )
        return tuple(decisions), tuple(admissions)

    def _safe_state(
        self,
        subject: str,
        current: tuple[CanonicalEventRevision, ...],
        positive: tuple[CanonicalEventRevision, ...],
    ) -> DetectorDecisionState:
        del subject, current
        return DetectorDecisionState.eligible if positive else DetectorDecisionState.inert

    def _evaluate_rule(
        self, rule, current, transactions, lines_by_tx, reversals, cutoff, decided_at
    ):
        window_start = cutoff - timedelta(days=rule.history_window_days)
        required = set(rule.required_event_kinds)
        approved = set(rule.approved_binding_ids)

        def semantic(row: CanonicalEventRevision) -> bool:
            return (
                row.body.event_kind in required
                and row.provenance.binding_id in approved
                and window_start <= row.effective_at <= cutoff
            )

        semantic_rows = tuple(row for row in current if semantic(row))

        def complete(rows: Iterable[CanonicalEventRevision]) -> bool:
            rows = tuple(rows)
            return bool(rows) and all(row.provenance.history_complete for row in rows)

        if rule.detector is DetectorKind.inbound_lead:
            result = []
            for row in semantic_rows:
                if not isinstance(row.body, CanonicalCRMLead):
                    continue
                subject = row.body.subject_node_id
                safety_revisions = _safety_revisions(subject, current)
                result.append(
                    _decision(
                        rule=rule,
                        policy=self.policy,
                        subject=subject,
                        revisions=(row, *safety_revisions),
                        cutoff=cutoff,
                        state=DetectorDecisionState.eligible,
                        history_complete=complete((row,)),
                        decided_at=decided_at,
                    )
                )
            return result
        if rule.detector in {
            DetectorKind.premium_ticket,
            DetectorKind.season_pass,
            DetectorKind.tied_passholder,
        }:
            grouped: dict[str, list[CanonicalEventRevision]] = defaultdict(list)
            for tx_id, lines in lines_by_tx.items():
                tx = transactions.get(tx_id)
                if tx is None or not semantic(tx):
                    continue
                semantic_lines = tuple(line for line in lines if semantic(line))
                tx_reversals = tuple(
                    row
                    for row in reversals
                    if semantic(row)
                    and (
                        row.body.target_transaction_event_id == tx_id
                        or any(
                            row.body.target_line_item_event_id == line.event_id
                            for line in semantic_lines
                        )
                    )
                )
                _, evidence = _transaction_net(tx, semantic_lines, tx_reversals)
                for line in semantic_lines:
                    body = line.body
                    assert isinstance(body, CanonicalPOSLineItem)
                    subject = body.beneficiary_subject_node_id or tx.body.purchaser_subject_node_id
                    grouped[subject].extend(evidence)
                    if body.product_class not in rule.admitted_product_classes:
                        continue
                    if rule.detector in {
                        DetectorKind.premium_ticket,
                        DetectorKind.season_pass,
                    }:
                        grouped[subject].extend(evidence)
                    elif rule.detector is DetectorKind.tied_passholder:
                        party_rows = tuple(
                            row
                            for row in semantic_rows
                            if isinstance(row.body, CanonicalBookingPartyObservation)
                            and row.body.transaction_event_id == tx_id
                        )
                        member_rows = tuple(
                            roster
                            for party in party_rows
                            for roster in semantic_rows
                            if isinstance(roster.body, CanonicalRosterEvent)
                            and roster.body.subject_node_id == party.body.subject_node_id
                            and roster.body.roster_class is RosterClass.member
                            and roster.body.roster_status is RosterStatus.active
                        )
                        customer_rows = tuple(
                            customer
                            for customer in semantic_rows
                            if isinstance(customer.body, CanonicalPOSCustomer)
                            and customer.body.subject_node_id == subject
                        )
                        adult_nonmember = (
                            customer_rows
                            and all(
                                customer.body.age_eligibility is AgeEligibility.adult
                                for customer in customer_rows
                            )
                            and not any(
                                isinstance(roster.body, CanonicalRosterEvent)
                                and roster.body.subject_node_id == subject
                                and roster.body.roster_status is RosterStatus.active
                                and roster.body.roster_class is RosterClass.member
                                for roster in current
                            )
                        )
                        if party_rows and member_rows and adult_nonmember:
                            grouped[subject].extend(
                                (*evidence, *party_rows, *member_rows, *customer_rows)
                            )
            result = []
            for subject, evidence_rows in grouped.items():
                unique = tuple({row.revision_id: row for row in evidence_rows}.values())
                tx_rows = tuple(
                    row for row in unique if isinstance(row.body, CanonicalPOSTransaction)
                )
                line_rows = tuple(
                    row for row in unique if isinstance(row.body, CanonicalPOSLineItem)
                )
                admitted_lines = tuple(
                    row
                    for row in line_rows
                    if row.body.product_class in rule.admitted_product_classes
                    and (rule.currency is None or row.body.currency == rule.currency)
                )
                gross_total = sum(row.body.net_minor_units for row in line_rows)
                gross_premium = sum(row.body.net_minor_units for row in admitted_lines)
                reversal_rows = tuple(
                    row for row in unique if isinstance(row.body, CanonicalPOSReversal)
                )
                deductions = sum(row.body.reversed_minor_units for row in reversal_rows)
                admitted_ids = {row.event_id for row in admitted_lines}
                ambiguous_allocation = any(
                    row.body.target_transaction_event_id is not None
                    and len(admitted_lines) != len(line_rows)
                    for row in reversal_rows
                )
                premium_deductions = sum(
                    row.body.reversed_minor_units
                    for row in reversal_rows
                    if row.body.target_transaction_event_id is not None
                    or row.body.target_line_item_event_id in admitted_ids
                )
                total = max(0, gross_total - deductions)
                premium = max(0, gross_premium - premium_deductions)
                tx_state_positive = bool(tx_rows) and all(
                    row.body.transaction_state
                    in {TransactionState.settled, TransactionState.partially_refunded}
                    for row in tx_rows
                )
                partial_without_reversal = (
                    any(
                        row.body.transaction_state is TransactionState.partially_refunded
                        for row in tx_rows
                    )
                    and deductions == 0
                )
                net = premium
                party_size = tx_rows[0].body.party_size if tx_rows else None
                normalized = net
                if rule.normalization_rule == "per_person" and party_size:
                    normalized = net // party_size
                mix = premium / total if total else 0.0
                dates = sorted(row.effective_at for row in admitted_lines)
                cadence = (dates[-1] - dates[0]).days if len(dates) > 1 else 0
                history_complete = complete(unique)
                eligible = (
                    tx_state_positive
                    and not partial_without_reversal
                    and net > 0
                    and len(admitted_lines) >= rule.minimum_count
                    and (
                        rule.threshold_minor_units is None
                        or normalized >= rule.threshold_minor_units
                    )
                    and (rule.premium_mix_minimum is None or mix >= rule.premium_mix_minimum)
                    and (rule.minimum_cadence_days is None or cadence >= rule.minimum_cadence_days)
                    and (
                        rule.detector is not DetectorKind.tied_passholder
                        or (
                            any(
                                isinstance(row.body, CanonicalBookingPartyObservation)
                                for row in unique
                            )
                            and any(
                                isinstance(row.body, CanonicalRosterEvent)
                                and row.body.roster_class is RosterClass.member
                                and row.body.roster_status is RosterStatus.active
                                for row in unique
                            )
                            and any(
                                isinstance(row.body, CanonicalPOSCustomer)
                                and row.body.age_eligibility is AgeEligibility.adult
                                for row in unique
                            )
                        )
                    )
                )
                if (
                    (rule.complete_history_required and not history_complete)
                    or partial_without_reversal
                    or ambiguous_allocation
                    or (
                        rule.detector is DetectorKind.premium_ticket
                        and rule.normalization_rule == "per_person"
                        and party_size is None
                    )
                ):
                    state = DetectorDecisionState.held
                else:
                    state = self._safe_state(subject, current, unique if eligible else ())
                result.append(
                    _decision(
                        rule=rule,
                        policy=self.policy,
                        subject=subject,
                        revisions=unique,
                        cutoff=cutoff,
                        state=state,
                        net_minor_units=net,
                        net_quantity=sum(row.body.quantity for row in admitted_lines),
                        party_size=party_size,
                        count=len(admitted_lines),
                        premium_minor_units=premium,
                        total_minor_units=total,
                        premium_mix=mix,
                        cadence_days=cadence,
                        history_complete=history_complete,
                        decided_at=decided_at,
                    )
                )
            return result
        if rule.detector is DetectorKind.lodging:
            grouped = defaultdict(list)
            for row in semantic_rows:
                if isinstance(row.body, CanonicalStay) and row.body.booker_subject_node_id:
                    grouped[row.body.booker_subject_node_id].append(row)
            result = []
            for subject, rows in grouped.items():
                positive = tuple(
                    row
                    for row in rows
                    if row.body.stay_state is StayState.completed
                    and (row.body.net_minor_units or 0) > 0
                    and (rule.currency is None or row.body.currency == rule.currency)
                )
                net = sum(row.body.net_minor_units or 0 for row in positive)
                eligible = len(positive) >= rule.minimum_count and (
                    rule.threshold_minor_units is None or net >= rule.threshold_minor_units
                )
                history_complete = complete(rows)
                result.append(
                    _decision(
                        rule=rule,
                        policy=self.policy,
                        subject=subject,
                        revisions=tuple(rows),
                        cutoff=cutoff,
                        state=(
                            DetectorDecisionState.held
                            if rule.complete_history_required and not history_complete
                            else self._safe_state(subject, current, positive if eligible else ())
                        ),
                        net_minor_units=net,
                        count=len(positive),
                        history_complete=history_complete,
                        decided_at=decided_at,
                    )
                )
            return result
        if rule.detector is DetectorKind.lapsed_reactivated:
            pipelines = defaultdict(list)
            activity = defaultdict(list)
            for row in semantic_rows:
                if isinstance(row.body, CanonicalCRMPipelineEvent):
                    if row.body.pipeline_class in rule.admitted_pipeline_classes:
                        pipelines[row.body.subject_node_id].append(row)
                elif (
                    isinstance(row.body, CanonicalStay)
                    and row.body.booker_subject_node_id
                    and row.body.stay_state is StayState.completed
                    and (row.body.net_minor_units or 0) > 0
                    and (rule.currency is None or row.body.currency == rule.currency)
                ):
                    activity[row.body.booker_subject_node_id].append(row)
                elif isinstance(
                    row.body, CanonicalPOSTransaction
                ) and row.body.transaction_state in {
                    TransactionState.settled,
                    TransactionState.partially_refunded,
                }:
                    tx_lines = tuple(
                        line for line in lines_by_tx.get(row.event_id, ()) if semantic(line)
                    )
                    tx_reversals = tuple(reversal for reversal in reversals if semantic(reversal))
                    net, evidence = _transaction_net(row, tx_lines, tx_reversals)
                    if net is not None and net > 0:
                        activity[row.body.purchaser_subject_node_id].extend(evidence)
            result = []
            for subject, pipeline_rows in pipelines.items():
                lapsed = tuple(
                    row for row in pipeline_rows if row.body.pipeline_class is PipelineClass.lapsed
                )
                later = tuple(
                    row
                    for row in activity[subject]
                    if any(
                        row.effective_at > lapse.effective_at
                        and (
                            rule.lapse_interval_days is None
                            or row.effective_at
                            <= lapse.effective_at + timedelta(days=rule.lapse_interval_days)
                        )
                        for lapse in lapsed
                    )
                )
                evidence = lapsed + later
                if evidence:
                    history_complete = complete(evidence)
                    result.append(
                        _decision(
                            rule=rule,
                            policy=self.policy,
                            subject=subject,
                            revisions=evidence,
                            cutoff=cutoff,
                            state=(
                                DetectorDecisionState.held
                                if rule.complete_history_required and not history_complete
                                else self._safe_state(
                                    subject, current, evidence if lapsed and later else ()
                                )
                            ),
                            count=len(later),
                            history_complete=history_complete,
                            decided_at=decided_at,
                        )
                    )
            return result
        if rule.detector is DetectorKind.succession:
            # Production carries no mapping by default. Both a reviewed mapping reference
            # and at least one explicit eligible band/product are required to turn this on.
            if rule.eligibility_mapping_ref is None or not (
                rule.eligibility_age_bands or rule.eligibility_product_classes
            ):
                return []
            relationship_rows = tuple(
                row
                for row in semantic_rows
                if isinstance(row.body, CanonicalFamilyRelationshipObservation)
            )
            roster_rows = tuple(
                row for row in semantic_rows if isinstance(row.body, CanonicalRosterEvent)
            )
            current_roster = {row.body.subject_node_id: row for row in roster_rows}
            result = []
            for relationship in relationship_rows:
                body = relationship.body
                parent_roster = current_roster.get(body.subject_node_id)
                child_roster = current_roster.get(body.related_subject_node_id)
                evidence: list[CanonicalEventRevision] = [relationship]
                if parent_roster is not None:
                    evidence.append(parent_roster)
                if child_roster is not None:
                    evidence.append(child_roster)
                product_rows = tuple(
                    row
                    for row in semantic_rows
                    if isinstance(row.body, CanonicalPOSLineItem)
                    and row.body.beneficiary_subject_node_id == body.related_subject_node_id
                    and row.body.product_class in rule.eligibility_product_classes
                )
                evidence.extend(product_rows)
                parent_is_member = bool(
                    parent_roster
                    and parent_roster.body.roster_class is RosterClass.member
                    and parent_roster.body.roster_status is RosterStatus.active
                )
                adult = body.related_age_eligibility is AgeEligibility.adult
                explicit_life_stage = bool(
                    child_roster
                    and child_roster.body.age_eligibility is AgeEligibility.adult
                    and child_roster.body.age_band in rule.eligibility_age_bands
                ) or bool(product_rows)
                same_source_spine = all(
                    row.provenance.source_id == relationship.provenance.source_id
                    for row in evidence
                )
                if not same_source_spine:
                    state = DetectorDecisionState.held
                elif not adult or not parent_is_member or not explicit_life_stage:
                    state = DetectorDecisionState.inert
                else:
                    state = self._safe_state(
                        body.related_subject_node_id,
                        current,
                        tuple(evidence) if adult else (),
                    )
                result.append(
                    _decision(
                        rule=rule,
                        policy=self.policy,
                        subject=body.related_subject_node_id,
                        revisions=tuple(evidence),
                        cutoff=cutoff,
                        state=state,
                        count=1 if state is DetectorDecisionState.eligible else 0,
                        history_complete=complete(evidence),
                        decided_at=decided_at,
                        parent_subject_node_id=body.subject_node_id,
                        relationship_revision_id=relationship.revision_id,
                    )
                )
            return result
        return []

    def _apply_withdrawals(self, decisions, prior, decided_at):
        latest = {}
        withdrawn_ids = {
            row.prior_decision_id for row in prior if row.state is DetectorDecisionState.withdrawn
        }
        for row in prior:
            if row.state is not DetectorDecisionState.eligible or row.decision_id in withdrawn_ids:
                continue
            key = (row.detector, row.subject_node_id)
            old = latest.get(key)
            if old is None or (row.decided_at, row.decision_id) > (
                old.decided_at,
                old.decision_id,
            ):
                latest[key] = row
        result = []
        for row in decisions:
            previous = latest.get((row.detector, row.subject_node_id))
            if previous is not None and row.state is not DetectorDecisionState.eligible:
                withdrawn = row.model_copy(
                    update={
                        "state": DetectorDecisionState.withdrawn,
                        "prior_decision_id": previous.decision_id,
                        "invalidating_revision_id": row.reason_inputs.revision_ids[-1]
                        if row.reason_inputs.revision_ids
                        else None,
                        "decided_at": decided_at,
                    }
                )
                result.append(
                    withdrawn.model_copy(
                        update={
                            "decision_id": "detector-decision-"
                            + _hash(
                                [
                                    withdrawn.detector.value,
                                    withdrawn.subject_node_id,
                                    withdrawn.cutoff.isoformat(),
                                    withdrawn.policy_checksum,
                                    list(withdrawn.mapping_checksums),
                                    withdrawn.reason_input_checksum,
                                    "withdrawn",
                                    previous.decision_id,
                                ]
                            )
                        }
                    )
                )
            else:
                result.append(row)
        return result


__all__ = ["DETECTOR_REGISTRY", "FirstPartyDetectorEngine"]
