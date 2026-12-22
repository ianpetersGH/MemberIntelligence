"""Read-only retrieval-to-primary promotion bridge (issue #525 S3.4).

The retrieval leg is a sealed input: this module has no retrieval write method and no
provider/service import.  The primary leg persists audit runs, anchors, rerun batches, and
promotion receipts in one caller-visible transaction.  It never applies a research outcome,
so a Parallel result cannot change profile posture.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Callable, ContextManager, Protocol

from mip_contracts.bootstrap_research import BootstrapAttemptOutcome, BootstrapBatchKind
from mip_contracts.enums import (
    CallSite,
    DateStatus,
    IdentityStatus,
    ReviewState,
    RunKind,
    RunOutcome,
)
from mip_contracts.evidence_admission import ADMISSION_STANDARD_V1
from mip_contracts.ids import (
    ClaimId,
    Money,
    ProfileId,
    RetrievalBatchId,
    RetrievalCallId,
    RunId,
)
from mip_contracts.person_profile import ProfileResearchPosture
from mip_contracts.research import ResearchClaim, ResearchRunRecord
from mip_contracts.research_anchor import (
    AnchorOrigin,
    ResearchAnchor,
    derive_anchor_id,
)
from mip_contracts.retrieval import (
    AdmittedRetrievalResult,
    RetrievalArtifactRole,
    RetrievalBatch,
    RetrievalCall,
    RetrievalCallResult,
    RetrievalCallStatus,
)
from mip_contracts.retrieval_promotion import (
    RetrievalPromotion,
    derive_retrieval_promotion_id,
)
from mip_contracts.retrieval_retention import RETRIEVAL_ADMITTED_NAMESPACE

from .bootstrap_research import plan_rerun_batch
from .entrypoints import load_entrypoint

_RETRIEVAL_EPOCH_DATE = date(1970, 1, 1)
_TIER_PRODUCTS = {"cheap": "lite", "standard": "base", "deep": "pro"}


class RetrievalPromotionReader(Protocol):
    """The content-minimized, snapshot-only retrieval surface used by this bridge."""

    def read_only_transaction(self) -> ContextManager[Any]: ...

    def batch(self, batch_id: RetrievalBatchId) -> RetrievalBatch | None: ...

    def batch_calls(self, batch_id: RetrievalBatchId) -> tuple[RetrievalCall, ...]: ...

    def call_result(self, call_id: RetrievalCallId) -> RetrievalCallResult | None: ...

    def quarantine_count(self, call_id: RetrievalCallId) -> int: ...


@dataclass(frozen=True)
class ProfileRetrievalRuns:
    """All terminal retrieval material for one opaque profile identity."""

    profile_id: ProfileId
    calls: tuple[RetrievalCall, ...]
    interpretations: tuple[Any, ...]
    failed_calls: tuple[RetrievalCall, ...]
    union: Any
    computed_cost: Money
    quarantine_count: int = 0


@dataclass(frozen=True)
class PromotionProfileResult:
    profile_id: str
    disposition: str
    reasons: tuple[str, ...]
    anchor_ids: tuple[str, ...]
    retrieval_run_id: str | None
    rerun_batch_id: str | None
    quarantine_count: int
    already_promoted: bool = False


@dataclass(frozen=True)
class RetrievalPromotionResult:
    retrieval_batch_id: str
    profiles: tuple[PromotionProfileResult, ...]
    rerun_batches: tuple[Any, ...]
    dry_run: bool

    def as_dict(self) -> dict[str, Any]:
        counts = Counter(row.disposition for row in self.profiles)
        return {
            "retrieval_batch_id": self.retrieval_batch_id,
            "dry_run": self.dry_run,
            "dispositions": dict(sorted(counts.items())),
            "already_promoted": sum(row.already_promoted for row in self.profiles),
            "quarantines": sum(row.quarantine_count for row in self.profiles),
            "rerun_batches": [
                {"batch_id": batch.batch_id, "profiles": len(batch.profiles)}
                for batch in self.rerun_batches
            ],
            "profiles": [asdict(row) for row in self.profiles],
        }


@dataclass(frozen=True)
class EvidencePromotionProfileResult:
    profile_id: str
    promotion_id: str
    status: str
    evidence_record_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class EvidencePromotionResult:
    profiles: tuple[EvidencePromotionProfileResult, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "statuses": dict(sorted(Counter(row.status for row in self.profiles).items())),
            "evidence_records": sum(len(row.evidence_record_ids) for row in self.profiles),
            "profiles": [asdict(row) for row in self.profiles],
        }


def derive_retrieval_run_id(batch_id: str, profile_id: str) -> RunId:
    material = json.dumps(
        ["retrieval", str(batch_id), str(profile_id)], separators=(",", ":")
    ).encode()
    return RunId(f"run-{hashlib.sha256(material).hexdigest()[:12]}")


def _admitted_path(vault: Any, call: RetrievalCall, reference: Any) -> Path:
    if reference.role is not RetrievalArtifactRole.admitted:
        raise ValueError("retrieval promotion encountered a non-admitted artifact reference")
    expected_id = f"admitted-{call.call_id}-{reference.checksum[:12]}"
    if reference.artifact_id != expected_id:
        raise ValueError("retrieval admitted artifact identity does not match its sealed call")
    root = getattr(vault, "root", None)
    if root is None:
        raise ValueError("retrieval promotion vault must expose its dedicated root")
    return (
        Path(root)
        / RETRIEVAL_ADMITTED_NAMESPACE
        / _RETRIEVAL_EPOCH_DATE.isoformat()
        / f"{reference.checksum[:12]}.enc"
    )


def _read_admitted(vault: Any, call: RetrievalCall, reference: Any) -> AdmittedRetrievalResult:
    payload = vault.read(_admitted_path(vault, call, reference))
    if len(payload) != reference.byte_size:
        raise ValueError("retrieval admitted artifact byte size mismatch")
    if hashlib.sha256(payload).hexdigest() != reference.checksum:
        raise ValueError("retrieval admitted artifact checksum mismatch")
    try:
        return AdmittedRetrievalResult.model_validate_json(payload)
    except ValueError as exc:
        raise ValueError("retrieval admitted artifact violates its sealed contract") from exc


def read_batch_for_promotion(
    *, retrieval_store: RetrievalPromotionReader, retrieval_vault: Any, batch_id: str
) -> tuple[ProfileRetrievalRuns, ...]:
    """Read and authenticate one finished batch without opening a raw artifact."""
    try:
        transaction = retrieval_store.read_only_transaction
    except AttributeError as exc:
        raise ValueError("retrieval promotion requires a store with read_only_transaction") from exc
    if not callable(transaction):
        raise ValueError("retrieval promotion requires a store with read_only_transaction")
    with transaction():
        batch = retrieval_store.batch(RetrievalBatchId(batch_id))
        if batch is None:
            raise ValueError("retrieval promotion batch is unknown")
        if not batch.is_sealed():
            raise ValueError("retrieval batch is not sealed")
        calls = tuple(retrieval_store.batch_calls(RetrievalBatchId(batch_id)))
        if len(calls) != batch.total_calls:
            raise ValueError("retrieval batch call count does not match its sealed ledger")
        uncertain = tuple(
            call
            for call in calls
            if call.status
            not in {
                RetrievalCallStatus.completed,
                RetrievalCallStatus.failed,
                RetrievalCallStatus.cancelled,
            }
        )
        if uncertain:
            raise ValueError(
                "retrieval batch has an unfinished or outcome-unknown call; "
                "run `mip retrieval reconcile` first"
            )

        interpret = load_entrypoint(
            "mip_research.retrieval_interpretation:interpret_person_research_run"
        )
        union_runs = load_entrypoint(
            "mip_research.retrieval_interpretation:union_person_research_runs"
        )
        grouped: dict[str, list[RetrievalCall]] = {}
        for call in calls:
            if call.batch_id != batch.batch_id:
                raise ValueError("retrieval call belongs to a different batch")
            grouped.setdefault(call.subject_ref, []).append(call)

        profiles: list[ProfileRetrievalRuns] = []
        for subject_ref in sorted(grouped):
            ordered = tuple(
                sorted(grouped[subject_ref], key=lambda row: (row.repeat_ordinal, str(row.call_id)))
            )
            ordinals = [row.repeat_ordinal for row in ordered]
            if len(ordinals) != len(set(ordinals)):
                raise ValueError("retrieval profile has duplicate repeat ordinals")
            if any(row.provider_name != "parallel" for row in ordered):
                raise ValueError("retrieval promotion accepts only sealed Parallel calls")
            interpretations: list[Any] = []
            failed: list[RetrievalCall] = []
            cost = Money(0)
            quarantine_count = 0
            for call in ordered:
                result = retrieval_store.call_result(call.call_id)
                if result is None:
                    raise ValueError("terminal retrieval call lacks a persisted result row")
                if result.call_id != call.call_id or result.outcome is not call.status:
                    raise ValueError("retrieval call and terminal result disagree")
                cost += result.usage.computed_cost
                quarantine_count += retrieval_store.quarantine_count(call.call_id)
                if call.status is not RetrievalCallStatus.completed:
                    failed.append(call)
                    continue
                if not result.admitted_artifacts:
                    raise ValueError("completed retrieval call lacks an admitted result")
                admitted_results = tuple(
                    _read_admitted(retrieval_vault, call, reference)
                    for reference in result.admitted_artifacts
                )
                if len(admitted_results) != 1:
                    raise ValueError("completed retrieval call has multiple admitted results")
                interpretations.append(interpret(call.request, admitted_results[0]))
            profiles.append(
                ProfileRetrievalRuns(
                    profile_id=ProfileId(subject_ref),
                    calls=ordered,
                    interpretations=tuple(interpretations),
                    failed_calls=tuple(failed),
                    union=union_runs(interpretations),
                    computed_cost=cost,
                    quarantine_count=quarantine_count,
                )
            )
        return tuple(profiles)


def _ambiguous_candidates(row: ProfileRetrievalRuns) -> list[str]:
    values: list[str] = []
    seen: set[str] = set()
    for interpretation in row.interpretations:
        if interpretation.identity_status is not IdentityStatus.AMBIGUOUS:
            continue
        output = interpretation.result.structured_output
        candidates = output.get("ambiguous_candidates", ()) if isinstance(output, dict) else ()
        if not isinstance(candidates, (tuple, list)):
            continue
        for candidate in candidates:
            if isinstance(candidate, str) and candidate not in seen:
                seen.add(candidate)
                values.append(candidate)
    return values


def _claims(row: ProfileRetrievalRuns, run_id: RunId) -> list[ResearchClaim]:
    values: list[ResearchClaim] = []
    seen: set[tuple[str, str]] = set()
    for interpretation in row.union.confirmations:
        output = interpretation.result.structured_output
        raw_claims = output.get("claims", ()) if isinstance(output, dict) else ()
        for raw in raw_claims if isinstance(raw_claims, (tuple, list)) else ():
            if not isinstance(raw, dict):
                continue
            key = (str(raw.get("claim", "")), str(raw.get("source_url", "")))
            if key in seen:
                continue
            seen.add(key)
            source_date_raw = raw.get("source_date")
            dated = source_date_raw != "undated"
            claim_data = dict(raw)
            if claim_data.get("category") != "education":
                claim_data.pop("education", None)
            claim_data.update(
                {
                    "claim_id": ClaimId(f"{run_id}-c{len(values) + 1}"),
                    "run_id": run_id,
                    "source_date": date.fromisoformat(str(source_date_raw)) if dated else None,
                    "date_status": DateStatus.dated if dated else DateStatus.undated,
                }
            )
            values.append(ResearchClaim.model_validate(claim_data))
    return values


#: The request builder stamps its own version into the idempotency key
#: (``mip-person-research-v{version}-{digest}``). Reading it there is the only way to tell
#: request versions apart. Request 2.2 uses output schema v3, which admits the
#: street-address anchor (ADR-0029).
_REQUEST_KEY_VERSION = re.compile(r"^mip-person-research-v(\d+(?:\.\d+)?)-[0-9a-f]{64}$")


def _request_version(call: RetrievalCall) -> str:
    keyed = _REQUEST_KEY_VERSION.match(str(call.request.idempotency_key or ""))
    if keyed:
        return keyed.group(1)
    schema_version = str(call.request.schema_version or "")
    if schema_version == "4":
        return "2.3"
    if schema_version == "3":
        return "2.2"
    if schema_version == "1":
        return "1"
    if schema_version == "2":
        checksum = str(call.request.schema_checksum or "")
        if checksum == "59b67c8be398e9529af63db362e467820964821f72d19dad52fddf8ecba060e9":
            return "2"
        return "2.1"
    return schema_version


def build_retrieval_run(
    row: ProfileRetrievalRuns,
    *,
    profile: Any,
    parent_run_id: RunId | None,
    completed_at: datetime,
) -> ResearchRunRecord:
    """Materialize the non-routing Parallel audit row for one applicable profile."""
    run_id = derive_retrieval_run_id(str(row.calls[0].batch_id), str(profile.profile_id))
    confirmed = row.union.is_confirmed
    candidates = _ambiguous_candidates(row)
    if confirmed:
        identity = IdentityStatus.CONFIRMED
    elif any(
        interpretation.identity_status is IdentityStatus.AMBIGUOUS
        for interpretation in row.interpretations
    ):
        identity = IdentityStatus.AMBIGUOUS
    else:
        identity = IdentityStatus.NOT_FOUND
    claims = _claims(row, run_id) if confirmed else []
    first = row.union.confirmations[0] if confirmed else None
    output = first.result.structured_output if first is not None else None
    output = output if isinstance(output, dict) else {}
    version = _request_version(row.calls[0])
    if version not in {"1", "2", "2.1", "2.2", "2.3"}:
        raise ValueError(
            "retrieval promotion requires person-research request v1, v2, v2.1, v2.2, or v2.3"
        )
    tiers = {call.request.tier.value for call in row.calls}
    if len(tiers) != 1:
        raise ValueError("retrieval profile calls disagree on the sealed vendor product")
    tier = next(iter(tiers))
    return ResearchRunRecord(
        run_id=run_id,
        household_id=profile.household_id,
        person_id=profile.person_id,
        profile_id=profile.profile_id,
        call_site=CallSite.RETRIEVAL,
        prompt_version=f"retrieval-request-v{version}",
        model=None,
        gateway="parallel",
        search_engine=f"parallel/task/{_TIER_PRODUCTS[tier]}",
        identity_status=identity,
        identity_anchors_used=list(row.union.identity_anchors_used),
        ambiguous_candidates=candidates if identity is IdentityStatus.AMBIGUOUS else [],
        claims=claims,
        claims_returned=len(claims),
        outcome=RunOutcome.completed,
        searches_used=len(row.interpretations),
        tokens_in=0,
        tokens_out=0,
        cost=row.computed_cost,
        run_kind=RunKind.single,
        parent_run_id=parent_run_id,
        cache_key=(
            f"{profile.household_id}|profile:{profile.profile_id}|RETRIEVAL|"
            f"retrieval-request-v{version}|parallel|{row.calls[0].batch_id}"
        ),
        narrative="",
        unknowns=list(output.get("unknowns", ())),
        contradictions=list(output.get("contradictions", ())),
        sources_checked_but_empty=list(output.get("sources_checked_but_empty", ())),
        review_state=ReviewState.pending,
        started_at=completed_at,
        completed_at=completed_at,
    )


def _failed_reasons(row: ProfileRetrievalRuns) -> tuple[str, ...]:
    return tuple(f"call {call.call_id}: {call.status.value}" for call in row.failed_calls)


def promote_retrieval_batch(
    *,
    store: Any,
    retrieval_store: Any,
    retrieval_vault: Any,
    batch_id: str,
    operator: str,
    decision_ref: str,
    dry_run: bool = False,
    now: Callable[[], datetime] | None = None,
) -> RetrievalPromotionResult:
    """Promote one fully validated retrieval batch in one primary-store transaction."""
    if not operator.strip() or not decision_ref.strip():
        raise ValueError("retrieval promotion requires operator and decision reference")
    rows = read_batch_for_promotion(
        retrieval_store=retrieval_store, retrieval_vault=retrieval_vault, batch_id=batch_id
    )
    derive = load_entrypoint("mip_research.retrieval_anchors:derive_anchors")
    independent_origins = load_entrypoint(
        "mip_research.retrieval_anchors:independent_source_origins"
    )
    independent_origin_pairs = load_entrypoint(
        "mip_research.retrieval_anchors:independent_source_origin_pairs"
    )
    promoted_at = (now or (lambda: datetime.now(tz=UTC)))()
    if promoted_at.tzinfo is None:
        raise ValueError("retrieval promotion timestamp must be timezone-aware")

    prepared: list[dict[str, Any]] = []
    for row in rows:
        profile = store.profile(row.profile_id)
        if profile is None:
            raise ValueError(f"retrieval profile {row.profile_id} does not exist")
        existing = store.retrieval_promotion_for(batch_id, row.profile_id)
        if existing is not None:
            prepared.append({"row": row, "profile": profile, "existing": existing})
            continue
        parent = store.latest_profile_run(profile.profile_id, CallSite.R2)
        if profile.research_posture is ProfileResearchPosture.confirmed or (
            parent is not None and parent.identity_status is IdentityStatus.CONFIRMED
        ):
            disposition = "already_confirmed"
            derived_anchors: tuple[Any, ...] = ()
            reasons: tuple[str, ...] = ()
        else:
            derived_anchors, disposition_value, reasons = derive(row.union)
            disposition = disposition_value.value
            origins = independent_origins(row.union)
            origin_pairs = independent_origin_pairs(row.union)
            if (
                disposition == "anchored"
                and len({anchor.anchor_class for anchor in derived_anchors}) >= 2
                and len(origins) >= 2
            ):
                disposition = "independently_confirmed"
                reasons = (
                    *reasons,
                    "independent source origin pair: "
                    + "; ".join(f"{left} <> {right}" for left, right in sorted(origin_pairs)),
                )
        reasons = (*reasons, *_failed_reasons(row))
        anchors = tuple(
            ResearchAnchor(
                anchor_id=derive_anchor_id(
                    str(profile.profile_id),
                    item.anchor_class,
                    item.value.strip().lower(),
                    batch_id,
                ),
                household_id=profile.household_id,
                person_id=profile.person_id,
                profile_id=profile.profile_id,
                anchor_class=item.anchor_class,
                anchor_value=item.value,
                origin=AnchorOrigin.retrieval,
                origin_ref=batch_id,
                source_url=item.source_url,
                source_date=item.source_date,
                recorded_by=operator.strip(),
                recorded_at=promoted_at,
            )
            for item in derived_anchors
        )
        run = (
            None
            if disposition == "already_confirmed"
            else build_retrieval_run(
                row,
                profile=profile,
                parent_run_id=parent.run_id if parent is not None else None,
                completed_at=promoted_at,
            )
        )
        prepared.append(
            {
                "row": row,
                "profile": profile,
                "existing": None,
                "disposition": disposition,
                "reasons": tuple(reasons),
                "anchors": anchors,
                "run": run,
            }
        )

    if dry_run:
        return RetrievalPromotionResult(
            retrieval_batch_id=batch_id,
            profiles=tuple(
                PromotionProfileResult(
                    profile_id=str(item["profile"].profile_id),
                    disposition=(
                        item["existing"].disposition
                        if item["existing"] is not None
                        else item["disposition"]
                    ),
                    reasons=(
                        item["existing"].reasons
                        if item["existing"] is not None
                        else item["reasons"]
                    ),
                    anchor_ids=tuple(
                        item["existing"].anchor_ids
                        if item["existing"] is not None
                        else (anchor.anchor_id for anchor in item["anchors"])
                    ),
                    retrieval_run_id=(
                        str(item["existing"].retrieval_run_id)
                        if item["existing"] is not None
                        and item["existing"].retrieval_run_id is not None
                        else str(item["run"].run_id)
                        if item.get("run") is not None
                        else None
                    ),
                    rerun_batch_id=(
                        item["existing"].rerun_batch_id if item["existing"] is not None else None
                    ),
                    quarantine_count=item["row"].quarantine_count,
                    already_promoted=item["existing"] is not None,
                )
                for item in prepared
            ),
            rerun_batches=(),
            dry_run=True,
        )

    fresh = [item for item in prepared if item["existing"] is None]
    batches: list[Any] = []
    batch_for_profile: dict[str, str] = {}
    with store.transaction():
        for item in fresh:
            for anchor in item["anchors"]:
                store.append_research_anchor(anchor)
            if item["run"] is not None:
                if store.get_run(item["run"].run_id) is not None:
                    raise ValueError("retrieval run identity exists without its promotion receipt")
                store.persist(item["run"])

        anchored_ids = sorted(
            str(item["profile"].profile_id) for item in fresh if item["disposition"] == "anchored"
        )
        for offset in range(0, len(anchored_ids), 50):
            batch = plan_rerun_batch(
                store,
                anchored_ids[offset : offset + 50],
                planned_by=operator,
                decision_ref=decision_ref,
            )
            stored_batch = store.register_bootstrap_research_batch(batch)
            batches.append(stored_batch)
            batch_for_profile.update(
                {
                    str(profile.profile_id): stored_batch.batch_id
                    for profile in stored_batch.profiles
                }
            )

        for item in fresh:
            profile = item["profile"]
            promotion = RetrievalPromotion(
                promotion_id=derive_retrieval_promotion_id(batch_id, str(profile.profile_id)),
                retrieval_batch_id=batch_id,
                retrieval_call_ids=tuple(str(call.call_id) for call in item["row"].calls),
                household_id=profile.household_id,
                person_id=profile.person_id,
                profile_id=profile.profile_id,
                disposition=item["disposition"],
                reasons=item["reasons"],
                anchor_ids=tuple(anchor.anchor_id for anchor in item["anchors"]),
                retrieval_run_id=(item["run"].run_id if item["run"] is not None else None),
                rerun_batch_id=batch_for_profile.get(str(profile.profile_id)),
                promoted_at=promoted_at,
            )
            item["existing"] = store.append_retrieval_promotion(promotion)

    results = []
    for item in prepared:
        promotion = item["existing"]
        assert promotion is not None
        results.append(
            PromotionProfileResult(
                profile_id=str(promotion.profile_id),
                disposition=promotion.disposition,
                reasons=promotion.reasons,
                anchor_ids=promotion.anchor_ids,
                retrieval_run_id=(
                    str(promotion.retrieval_run_id)
                    if promotion.retrieval_run_id is not None
                    else None
                ),
                rerun_batch_id=promotion.rerun_batch_id,
                quarantine_count=item["row"].quarantine_count,
                already_promoted=item not in fresh,
            )
        )
    return RetrievalPromotionResult(
        retrieval_batch_id=batch_id,
        profiles=tuple(results),
        rerun_batches=tuple(batches),
        dry_run=False,
    )


def promotions_report(store: Any, batch_id: str) -> dict[str, Any]:
    """Return the PII-free read model for ``mip resume promotions``."""
    rows = store.retrieval_promotions_for_batch(batch_id)
    dispositions = Counter(row.disposition for row in rows)
    reasons = Counter(reason for row in rows for reason in row.reasons)
    anchor_classes: Counter[str] = Counter()
    for row in rows:
        ids = set(row.anchor_ids)
        for anchor in store.research_anchors_for_profile(row.profile_id):
            if anchor.anchor_id in ids:
                anchor_classes[anchor.anchor_class.value] += 1
    return {
        "retrieval_batch_id": batch_id,
        "profiles": len(rows),
        "dispositions": dict(sorted(dispositions.items())),
        "reasons": dict(sorted(reasons.items())),
        "anchors_by_class": dict(sorted(anchor_classes.items())),
        "evidence_promoted_profiles": sum(row.evidence_promoted_at is not None for row in rows),
        "evidence_records": sum(len(row.evidence_record_ids) for row in rows),
    }


def _eligible_retrieval_evidence(
    store: Any, promotion: RetrievalPromotion
) -> tuple[Any, ResearchRunRecord]:
    """Bind evidence to either the exact rerun or independent retrieval confirmation."""
    if promotion.disposition not in {"anchored", "independently_confirmed"}:
        raise ValueError("retrieval evidence promotion requires an eligible disposition")
    if promotion.retrieval_run_id is None:
        raise ValueError("eligible retrieval promotion lacks its retrieval run link")

    profile = store.profile(promotion.profile_id)
    if profile is None:
        raise ValueError("retrieval evidence promotion profile is no longer live")
    if (
        profile.household_id != promotion.household_id
        or profile.person_id != promotion.person_id
        or (
            promotion.disposition == "anchored"
            and profile.research_posture is not ProfileResearchPosture.confirmed
        )
    ):
        raise ValueError("retrieval evidence promotion requires the same confirmed profile")

    retrieval_run = store.get_run(promotion.retrieval_run_id)
    if retrieval_run is None or retrieval_run.call_site is not CallSite.RETRIEVAL:
        raise ValueError("retrieval promotion does not resolve to its RETRIEVAL run")
    if (
        retrieval_run.profile_id != promotion.profile_id
        or retrieval_run.household_id != promotion.household_id
        or retrieval_run.person_id != promotion.person_id
        or retrieval_run.identity_status is not IdentityStatus.CONFIRMED
    ):
        raise ValueError("retrieval run does not match the confirmed promotion owner")

    if promotion.disposition == "independently_confirmed":
        if promotion.rerun_batch_id is not None:
            raise ValueError("independent retrieval promotion must not link a rerun batch")
        return profile, retrieval_run

    assert promotion.rerun_batch_id is not None
    batch = store.bootstrap_research_batch(promotion.rerun_batch_id)
    if batch is None or batch.kind is not BootstrapBatchKind.rerun:
        raise ValueError("retrieval promotion does not link a registered rerun batch")
    members = [row for row in batch.profiles if row.profile_id == promotion.profile_id]
    if len(members) != 1:
        raise ValueError("retrieval promotion profile is not in its linked rerun batch")
    member = members[0]
    if member.household_id != promotion.household_id or member.person_id != promotion.person_id:
        raise ValueError("linked rerun batch member does not match the promotion owner")

    terminal = [
        attempt
        for attempt in store.bootstrap_research_attempts(batch.batch_id)
        if attempt.profile_id == promotion.profile_id and attempt.result is not None
    ]
    if not terminal:
        raise ValueError("linked rerun batch has no terminal attempt for the profile")
    attempt = max(terminal, key=lambda row: row.attempt_number)
    result = attempt.result
    assert result is not None
    if result.outcome is not BootstrapAttemptOutcome.confirmed or result.r2_run_id is None:
        raise ValueError("linked rerun batch latest terminal attempt is not confirmed")

    confirmed_run = store.get_run(result.r2_run_id)
    if confirmed_run is None or confirmed_run.call_site is not CallSite.R2:
        raise ValueError("linked rerun attempt does not resolve to its exact R2 run")
    if (
        confirmed_run.profile_id != promotion.profile_id
        or confirmed_run.household_id != promotion.household_id
        or confirmed_run.person_id != promotion.person_id
        or confirmed_run.identity_status is not IdentityStatus.CONFIRMED
    ):
        raise ValueError("linked rerun attempt R2 does not match the confirmed profile")
    if confirmed_run.parent_run_id != retrieval_run.parent_run_id:
        raise ValueError("linked rerun R2 does not share the retrieval run's prior-R2 lineage")
    if (
        retrieval_run.completed_at is None
        or confirmed_run.completed_at is None
        or confirmed_run.completed_at <= retrieval_run.completed_at
        or result.completed_at <= retrieval_run.completed_at
    ):
        raise ValueError("linked rerun confirmation does not postdate the retrieval run")
    return profile, retrieval_run


def promote_retrieval_evidence_for_profile(
    *,
    store: Any,
    config: Any,
    llm: Any,
    gates: Any,
    promotion: RetrievalPromotion,
    now: Callable[[], datetime] | None = None,
) -> EvidencePromotionProfileResult:
    """Review, admit, and receipt one eligible profile in one primary transaction."""
    promoted_at = (now or (lambda: datetime.now(tz=UTC)))()
    if promoted_at.tzinfo is None:
        raise ValueError("retrieval evidence promotion timestamp must be timezone-aware")
    with store.transaction():
        current = store.retrieval_promotion_for(promotion.retrieval_batch_id, promotion.profile_id)
        if current is None or current.promotion_id != promotion.promotion_id:
            raise ValueError("retrieval promotion receipt changed before evidence promotion")
        if current.evidence_promoted_at is not None:
            return EvidencePromotionProfileResult(
                profile_id=str(current.profile_id),
                promotion_id=current.promotion_id,
                status="already_promoted",
                evidence_record_ids=current.evidence_record_ids,
            )
        profile, retrieval_run = _eligible_retrieval_evidence(store, current)
        pass_type = load_entrypoint("mip_research.service:ResearchPass")
        research_pass = pass_type(
            household=current.household_id,
            profile=profile,
            store=store,
            llm=llm,
            gates=gates,
            config=config,
            call_site=CallSite.RETRIEVAL,
        )
        outcome = research_pass.admit_run_evidence(
            retrieval_run.run_id, standard=ADMISSION_STANDARD_V1
        )
        record_ids = tuple(str(record_id) for _, record_id in outcome.report.evidence_attached)
        stored = store.record_evidence_promotion(
            current.promotion_id,
            promoted_at=promoted_at,
            evidence_record_ids=record_ids,
        )
    return EvidencePromotionProfileResult(
        profile_id=str(stored.profile_id),
        promotion_id=stored.promotion_id,
        status="promoted" if outcome.verdict.passed else "review_rejected",
        evidence_record_ids=stored.evidence_record_ids,
    )


def promote_retrieval_evidence(
    *,
    store: Any,
    config: Any,
    llm: Any,
    gates: Any,
    retrieval_batch_id: str | None = None,
    rerun_batch_id: str | None = None,
    now: Callable[[], datetime] | None = None,
) -> EvidencePromotionResult:
    """Promote every currently eligible ledger row selected by exactly one batch key."""
    if (retrieval_batch_id is None) == (rerun_batch_id is None):
        raise ValueError("select exactly one retrieval batch or rerun batch")
    rows = (
        store.retrieval_promotions_for_batch(retrieval_batch_id)
        if retrieval_batch_id is not None
        else store.retrieval_promotions_for_rerun_batch(rerun_batch_id)
    )
    results: list[EvidencePromotionProfileResult] = []
    for row in rows:
        profile = store.profile(row.profile_id)
        if row.evidence_promoted_at is not None:
            results.append(
                EvidencePromotionProfileResult(
                    profile_id=str(row.profile_id),
                    promotion_id=row.promotion_id,
                    status="already_promoted",
                    evidence_record_ids=row.evidence_record_ids,
                )
            )
        elif (
            row.disposition not in {"anchored", "independently_confirmed"}
            or profile is None
            or (
                row.disposition == "anchored"
                and profile.research_posture is not ProfileResearchPosture.confirmed
            )
        ):
            results.append(
                EvidencePromotionProfileResult(
                    profile_id=str(row.profile_id),
                    promotion_id=row.promotion_id,
                    status="not_eligible",
                )
            )
        else:
            try:
                _eligible_retrieval_evidence(store, row)
            except ValueError:
                results.append(
                    EvidencePromotionProfileResult(
                        profile_id=str(row.profile_id),
                        promotion_id=row.promotion_id,
                        status="not_eligible",
                    )
                )
            else:
                results.append(
                    promote_retrieval_evidence_for_profile(
                        store=store,
                        config=config,
                        llm=llm,
                        gates=gates,
                        promotion=row,
                        now=now,
                    )
                )
    return EvidencePromotionResult(profiles=tuple(results))


def open_retrieval_reader() -> tuple[Any, Any]:
    """Compose only the dedicated read-only store and encrypted vault reader."""
    store_type = load_entrypoint("mip_store.retrieval_postgres:PostgresRetrievalStore")
    vault_type = load_entrypoint("mip_ingest.vault:Vault")

    root = os.getenv("MIP_RETRIEVAL_VAULT_ROOT", "").strip()
    if not root:
        raise ValueError("MIP_RETRIEVAL_VAULT_ROOT is required for retrieval promotion")
    return store_type.connect_read_only(), vault_type(root)


__all__ = [
    "EvidencePromotionProfileResult",
    "EvidencePromotionResult",
    "ProfileRetrievalRuns",
    "PromotionProfileResult",
    "RetrievalPromotionResult",
    "build_retrieval_run",
    "derive_retrieval_run_id",
    "open_retrieval_reader",
    "promote_retrieval_batch",
    "promote_retrieval_evidence",
    "promote_retrieval_evidence_for_profile",
    "promotions_report",
    "read_batch_for_promotion",
]
