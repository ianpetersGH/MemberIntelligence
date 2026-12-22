"""Attended, immutable, sequential bootstrap research batches (Issue #369)."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from mip_contracts.bootstrap_research import (
    BootstrapAttemptOutcome,
    BootstrapBatchKind,
    BootstrapResearchAttemptResult,
    BootstrapResearchBatch,
    BootstrapResearchBatchProfile,
    RerunReason,
)
from mip_contracts.enums import CallSite, IdentityStatus, RunOutcome
from mip_contracts.ids import HouseholdId, Money, PersonId, ProfileId
from mip_contracts.person_profile import ProfileResearchPosture
from mip_contracts.research_anchor import anchor_digest, effective_anchors
from mip_contracts.source_chassis import canonical_json

from .entrypoints import load_entrypoint

SELECTION_SCHEMA_VERSION: Literal["bootstrap-research-selection-v1"] = (
    "bootstrap-research-selection-v1"
)
PILOT_BATCH_SIZE = 5
EXPANSION_BATCH_SIZE = 10
MIN_INITIAL_BATCH_SIZE = 1


class BootstrapResearchCandidate(BaseModel):
    """PII-bearing private worksheet row; the durable batch stores only opaque IDs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_profile_key: str = Field(min_length=1)
    household_id: HouseholdId
    person_id: PersonId
    profile_id: ProfileId
    display_name: str = Field(min_length=1)
    seasonal_membership: bool
    new_member: bool
    business_owner: bool
    selected: bool = False
    selection_reason: str | None = None

    @model_validator(mode="after")
    def _selection_has_a_reason(self) -> BootstrapResearchCandidate:
        has_reason = bool(self.selection_reason and self.selection_reason.strip())
        if self.selected != has_reason:
            raise ValueError("selected candidates require a reason; unselected candidates do not")
        return self


class BootstrapResearchSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["bootstrap-research-selection-v1"] = SELECTION_SCHEMA_VERSION
    manifest_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_content_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    candidate_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    candidates: tuple[BootstrapResearchCandidate, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _candidates_are_unique(self) -> BootstrapResearchSelection:
        ids = [row.profile_id for row in self.candidates]
        keys = [row.source_profile_key for row in self.candidates]
        if len(ids) != len(set(ids)) or len(keys) != len(set(keys)):
            raise ValueError("bootstrap research selection contains duplicate candidates")
        return self


class BootstrapBatchStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    batch_id: str
    batch_size: int
    attempts: int
    completed: int
    pending: int
    running: int
    outcomes: dict[str, int]
    review_states: dict[str, int]
    marginal_spend: Money
    ready_for_expansion: bool


class BootstrapBatchReadiness(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ready: bool
    batch_id: str
    batch_size: int
    checks: dict[str, bool]
    blockers: tuple[str, ...]


def _candidate_document(row: BootstrapResearchCandidate) -> dict[str, object]:
    return row.model_dump(mode="json", exclude={"selected", "selection_reason"})


def _candidate_checksum(rows: tuple[BootstrapResearchCandidate, ...]) -> str:
    document = [_candidate_document(row) for row in rows]
    return hashlib.sha256(canonical_json(document).encode()).hexdigest()


def build_selection(manifest: Any) -> BootstrapResearchSelection:
    """Create a private, editable selection worksheet from an approved roster manifest."""

    if str(manifest.review_status) != "approved":
        raise ValueError("bootstrap research selection requires an approved roster manifest")
    rows = tuple(
        sorted(
            (
                BootstrapResearchCandidate(
                    source_profile_key=profile.source_profile_key,
                    household_id=household.household_id,
                    person_id=profile.person_id,
                    profile_id=profile.profile_id,
                    display_name=profile.display_name,
                    seasonal_membership=household.seasonal_membership,
                    new_member=household.new_member,
                    business_owner=household.business_owner,
                )
                for household in manifest.households
                for profile in household.profiles
            ),
            key=lambda row: row.source_profile_key,
        )
    )
    return BootstrapResearchSelection(
        manifest_checksum=manifest.manifest_checksum,
        source_content_checksum=manifest.source_content_checksum,
        candidate_checksum=_candidate_checksum(rows),
        candidates=rows,
    )


def load_selection(payload: bytes) -> BootstrapResearchSelection:
    try:
        return BootstrapResearchSelection.model_validate_json(payload)
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError("invalid bootstrap research selection worksheet") from exc


def _batch_checksum_document(batch: BootstrapResearchBatch) -> dict[str, object]:
    document = batch.model_dump(mode="json", exclude={"batch_id", "batch_checksum"})
    if batch.kind is BootstrapBatchKind.initial:
        # S2.3 added ``anchor_digest`` for rerun batches after initial batches had already
        # been sealed in production. Pydantic materialises the new optional field as null
        # when it loads those old JSON files; omit exactly that null-only addition so their
        # immutable pre-S2 checksums remain valid. Rerun digests stay checksum-bound below.
        profiles = document.get("profiles")
        if isinstance(profiles, list):
            for profile in profiles:
                if isinstance(profile, dict) and profile.get("anchor_digest") is None:
                    profile.pop("anchor_digest")
        # These fields were introduced for rerun identity and must not perturb
        # already-sealed initial manifests.
        document.pop("reason", None)
        document.pop("generation", None)
    elif batch.reason is None:
        # Pre-E07 rerun manifests had neither field.  Keep them verifiable while
        # all new plans include both fields in their checksum-bound identity.
        document.pop("reason", None)
        document.pop("generation", None)
    return document


def _batch_checksum(batch: BootstrapResearchBatch) -> str:
    return hashlib.sha256(canonical_json(_batch_checksum_document(batch)).encode()).hexdigest()


def _transitional_initial_batch_checksum(batch: BootstrapResearchBatch) -> str:
    """Checksum briefly emitted by S2.3 before legacy initial batches were re-admitted."""
    document = batch.model_dump(mode="json", exclude={"batch_id", "batch_checksum"})
    document.pop("reason", None)
    document.pop("generation", None)
    return hashlib.sha256(canonical_json(document).encode()).hexdigest()


def verify_batch(batch: BootstrapResearchBatch) -> BootstrapResearchBatch:
    accepted_checksums = {_batch_checksum(batch)}
    if batch.kind is BootstrapBatchKind.initial:
        # S2.3 was briefly able to seal an initial batch with the newly materialised
        # ``anchor_digest: null`` shape. It is semantically identical to the pre-S2 omitted
        # field, so accept both already-sealed forms while planning only the stable legacy
        # form. Rerun batches never enter this compatibility branch.
        accepted_checksums.add(_transitional_initial_batch_checksum(batch))
    if batch.batch_checksum not in accepted_checksums:
        raise ValueError("bootstrap research batch checksum does not match its content")
    if batch.batch_id != f"bootstrap-batch-{batch.batch_checksum[:24]}":
        raise ValueError("bootstrap research batch ID does not match its content")
    return batch


def load_batch(payload: bytes) -> BootstrapResearchBatch:
    try:
        return verify_batch(BootstrapResearchBatch.model_validate_json(payload))
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError("invalid bootstrap research batch") from exc


def plan_batch(
    manifest: Any,
    selection: BootstrapResearchSelection,
    *,
    planned_by: str,
    decision_ref: str,
    size: int = PILOT_BATCH_SIZE,
    kind: BootstrapBatchKind = BootstrapBatchKind.initial,
) -> BootstrapResearchBatch:
    """Seal 1-10 initial selections, or a legacy-sized rerun, as opaque IDs."""

    if kind is BootstrapBatchKind.initial:
        if not (MIN_INITIAL_BATCH_SIZE <= size <= EXPANSION_BATCH_SIZE):
            raise ValueError("initial bootstrap research batch size must be between 1 and 10")
    elif size not in {PILOT_BATCH_SIZE, EXPANSION_BATCH_SIZE}:
        raise ValueError("bootstrap research batch size must be exactly 5 or 10")
    if str(manifest.review_status) != "approved":
        raise ValueError("bootstrap research planning requires an approved roster manifest")
    expected = build_selection(manifest)
    if selection.manifest_checksum != expected.manifest_checksum:
        raise ValueError("selection worksheet belongs to a different roster manifest")
    if selection.source_content_checksum != expected.source_content_checksum:
        raise ValueError("selection worksheet belongs to different roster content")
    if selection.candidate_checksum != expected.candidate_checksum:
        raise ValueError("selection worksheet candidate checksum is invalid")
    if [_candidate_document(row) for row in selection.candidates] != [
        _candidate_document(row) for row in expected.candidates
    ]:
        raise ValueError("selection worksheet candidates do not exactly match the manifest")
    chosen = tuple(row for row in selection.candidates if row.selected)
    if len(chosen) != size:
        raise ValueError(f"bootstrap research batch requires exactly {size} selected profiles")
    if not planned_by.strip() or not decision_ref.strip():
        raise ValueError("bootstrap research planning requires operator and decision reference")
    provisional = BootstrapResearchBatch(
        batch_id="bootstrap-batch-" + "0" * 24,
        batch_checksum="0" * 64,
        kind=kind,
        source_manifest_checksum=manifest.manifest_checksum,
        source_content_checksum=manifest.source_content_checksum,
        planned_by=planned_by.strip(),
        decision_ref=decision_ref.strip(),
        profiles=tuple(
            BootstrapResearchBatchProfile(
                ordinal=index,
                household_id=row.household_id,
                person_id=row.person_id,
                profile_id=row.profile_id,
            )
            for index, row in enumerate(chosen, start=1)
        ),
    )
    checksum = _batch_checksum(provisional)
    return provisional.model_copy(
        update={
            "batch_checksum": checksum,
            "batch_id": f"bootstrap-batch-{checksum[:24]}",
        }
    )


def plan_rerun_batch(
    store: Any,
    profile_ids: Sequence[ProfileId | str],
    *,
    planned_by: str,
    decision_ref: str,
    reason: RerunReason = RerunReason.new_anchor,
    generation: int = 0,
) -> BootstrapResearchBatch:
    """Seal between 1 and 50 parked identities with a hint for attended re-research (Spec §10).

    Verifies each profile is live, non-superseded, at posture ambiguous or thin with latest R2
    AMBIGUOUS or NOT_FOUND, carries effective anchors, and has no attempt currently in flight.
    Only ``new_anchor`` requires a new effective anchor after the last attempt; all reasons
    are checksum-bound with the generation, so replaying exact input cannot buy another run.
    """
    if not (1 <= len(profile_ids) <= 50):
        raise ValueError("rerun batch size must be between 1 and 50 profiles")
    if len(set(profile_ids)) != len(profile_ids):
        raise ValueError("duplicate profiles in rerun batch")
    if not planned_by.strip() or not decision_ref.strip():
        raise ValueError("bootstrap research planning requires operator and decision reference")
    # This function is also used as a library surface.  Normalize at the boundary so an
    # unvalidated string cannot bypass the ``new_anchor`` guard through the identity check
    # below (``"new_anchor" is RerunReason.new_anchor`` is false).
    reason = RerunReason(reason)
    if generation < 0:
        raise ValueError("rerun generation must be non-negative")

    verified_profiles = []
    pairs = []
    for p_id_raw in profile_ids:
        p_id = ProfileId(str(p_id_raw))
        profile = store.profile(p_id)
        if profile is None:
            raise ValueError(f"profile {p_id} does not exist")
        current = store.profile_for_person(profile.household_id, profile.person_id)
        if current is None or current.profile_id != profile.profile_id:
            raise ValueError(f"profile {p_id} is no longer live on its person")
        if store.supersession_for(profile.profile_id) is not None:
            raise ValueError(f"profile {p_id} is superseded")
        if profile.research_posture not in {
            ProfileResearchPosture.ambiguous,
            ProfileResearchPosture.thin,
        }:
            raise ValueError(
                f"profile {p_id} is at posture {profile.research_posture.value}; must be ambiguous or thin"
            )
        latest_r2 = store.latest_profile_run(profile.profile_id, CallSite.R2)
        if latest_r2 is None or latest_r2.identity_status not in {
            IdentityStatus.AMBIGUOUS,
            IdentityStatus.NOT_FOUND,
        }:
            raise ValueError(f"profile {p_id} latest R2 run is not AMBIGUOUS or NOT_FOUND")
        anchor_rows = store.research_anchors_for_profile(profile.profile_id)
        effective = effective_anchors(anchor_rows)
        if not effective:
            raise ValueError(f"profile {p_id} has no effective anchors")
        last_attempt = profile.last_research_attempt_at
        has_new_anchor = last_attempt is None or any(
            a.recorded_at > last_attempt for a in effective.values()
        )
        if reason is RerunReason.new_anchor and not has_new_anchor:
            raise ValueError(f"profile {p_id} has no effective anchor recorded after last attempt")
        if store.in_flight_bootstrap_research_attempt(profile.profile_id):
            raise ValueError(f"profile {p_id} has an in-flight bootstrap research attempt")
        digest = anchor_digest(effective)
        verified_profiles.append(profile)
        pairs.append((str(p_id), digest))

    sorted_profile_ids = sorted(str(p.profile_id) for p in verified_profiles)
    source_manifest_checksum = hashlib.sha256(
        canonical_json(sorted_profile_ids).encode()
    ).hexdigest()
    sorted_pairs = sorted(pairs)
    source_content_checksum = hashlib.sha256(canonical_json(sorted_pairs).encode()).hexdigest()

    provisional = BootstrapResearchBatch(
        batch_id="bootstrap-batch-" + "0" * 24,
        batch_checksum="0" * 64,
        kind=BootstrapBatchKind.rerun,
        source_manifest_checksum=source_manifest_checksum,
        source_content_checksum=source_content_checksum,
        planned_by=planned_by.strip(),
        decision_ref=decision_ref.strip(),
        reason=reason,
        generation=generation,
        profiles=tuple(
            BootstrapResearchBatchProfile(
                ordinal=index,
                household_id=profile.household_id,
                person_id=profile.person_id,
                profile_id=profile.profile_id,
                anchor_digest=dict(pairs)[str(profile.profile_id)],
            )
            for index, profile in enumerate(verified_profiles, start=1)
        ),
    )
    checksum = _batch_checksum(provisional)
    return provisional.model_copy(
        update={
            "batch_checksum": checksum,
            "batch_id": f"bootstrap-batch-{checksum[:24]}",
        }
    )


def _run_during_attempt(run: Any, started_at: datetime) -> bool:
    at = run.completed_at or run.started_at
    return at is not None and at >= started_at


def _classify(
    result: Any, *, started_at: datetime, completed_at: datetime
) -> BootstrapResearchAttemptResult:
    r1, r2 = result.r1, result.r2
    recovered = sum(
        (
            Money(run.cost)
            for run, cached in ((r1, result.r1_cached), (r2, result.r2_cached))
            if cached and _run_during_attempt(run, started_at)
        ),
        Money(0),
    )
    observed_spend = result.marginal_spend + recovered
    if r1.outcome is RunOutcome.error or r2.outcome is RunOutcome.error:
        outcome = BootstrapAttemptOutcome.failed
        failure_type = "research_run_error"
    elif result.r1_cached and result.r2_cached and observed_spend == 0:
        outcome = BootstrapAttemptOutcome.cached
        failure_type = None
    elif r2.outcome in {RunOutcome.refused, RunOutcome.exhausted}:
        outcome = BootstrapAttemptOutcome.refused
        failure_type = None
    else:
        outcome = {
            IdentityStatus.CONFIRMED: BootstrapAttemptOutcome.confirmed,
            IdentityStatus.AMBIGUOUS: BootstrapAttemptOutcome.ambiguous,
            IdentityStatus.NOT_FOUND: BootstrapAttemptOutcome.not_found,
        }[r2.identity_status]
        failure_type = None
    return BootstrapResearchAttemptResult(
        outcome=outcome,
        identity_status=r2.identity_status,
        r1_run_id=r1.run_id,
        r2_run_id=r2.run_id,
        r1_cached=result.r1_cached,
        r2_cached=result.r2_cached,
        marginal_spend=observed_spend,
        review_state=r2.review_state,
        review_reasons=tuple(reason.display() for reason in r2.review_reasons),
        failure_type=failure_type,
        completed_at=completed_at,
    )


def _failed_result(
    store: Any,
    profile_id: Any,
    *,
    started_at: datetime,
    completed_at: datetime,
    failure: str,
) -> BootstrapResearchAttemptResult:
    recent = []
    for call_site in (CallSite.R1, CallSite.R2):
        run = store.latest_profile_run(profile_id, call_site)
        if run is not None and _run_during_attempt(run, started_at):
            recent.append(run)
    by_site = {run.call_site: run for run in recent}
    return BootstrapResearchAttemptResult(
        outcome=BootstrapAttemptOutcome.failed,
        r1_run_id=(by_site[CallSite.R1].run_id if CallSite.R1 in by_site else None),
        r2_run_id=(by_site[CallSite.R2].run_id if CallSite.R2 in by_site else None),
        marginal_spend=sum((Money(run.cost) for run in recent), Money(0)),
        failure_type=failure,
        completed_at=completed_at,
    )


def _load_durable_bootstrap_spend(composition: Any, *, at: datetime) -> None:
    """Seed a fresh process's ordinary monthly budget book exactly once."""

    if getattr(composition, "_bootstrap_spend_loaded", False):
        return
    since = at.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    record = getattr(composition.budgets, "record_spend_for", None)
    if callable(record):
        for household, spend in composition.store.bootstrap_research_spend(since=since).items():
            record(household, "research_deep", spend)
    composition._bootstrap_spend_loaded = True


def batch_status(store: Any, batch: BootstrapResearchBatch) -> BootstrapBatchStatus:
    attempts = store.bootstrap_research_attempts(batch.batch_id)
    latest = {}
    for attempt in attempts:
        latest[attempt.profile_id] = attempt
    results = [attempt.result for attempt in attempts if attempt.result is not None]
    latest_results = [attempt.result for attempt in latest.values() if attempt.result is not None]
    outcomes = Counter(result.outcome.value for result in latest_results)
    review_states = Counter(
        result.review_state.value for result in latest_results if result.review_state is not None
    )
    running = sum(attempt.result is None for attempt in latest.values())
    completed = len(latest_results)
    ready_for_expansion = (
        len(batch.profiles) == PILOT_BATCH_SIZE
        and completed == len(batch.profiles)
        and set(outcomes)
        <= {
            BootstrapAttemptOutcome.confirmed.value,
            BootstrapAttemptOutcome.cached.value,
        }
        and review_states == {"passed": len(batch.profiles)}
        and not running
    )
    return BootstrapBatchStatus(
        batch_id=batch.batch_id,
        batch_size=len(batch.profiles),
        attempts=len(attempts),
        completed=completed,
        pending=len(batch.profiles) - len(latest),
        running=running,
        outcomes=dict(sorted(outcomes.items())),
        review_states=dict(sorted(review_states.items())),
        marginal_spend=sum((result.marginal_spend for result in results), Money(0)),
        ready_for_expansion=ready_for_expansion,
    )


def batch_readiness(
    store: Any,
    manifest: Any,
    receipt: Any,
    batch: BootstrapResearchBatch,
) -> BootstrapBatchReadiness:
    """Perform only local/checksum/database reads; never construct an LLM or write."""

    size = len(batch.profiles)
    size_is_supported = (
        MIN_INITIAL_BATCH_SIZE <= size <= EXPANSION_BATCH_SIZE
        if batch.kind is BootstrapBatchKind.initial
        else size in {PILOT_BATCH_SIZE, EXPANSION_BATCH_SIZE}
    )
    checks = {
        "batch_checksum_valid": True,
        "roster_manifest_approved": str(manifest.review_status) == "approved",
        "batch_matches_manifest": (
            batch.source_manifest_checksum == manifest.manifest_checksum
            and batch.source_content_checksum == manifest.source_content_checksum
        ),
        "import_receipt_matches": (
            str(receipt.status) == "complete"
            and receipt.manifest_checksum == manifest.manifest_checksum
            and receipt.source_content_checksum == manifest.source_content_checksum
        ),
        "batch_size_is_supported": size_is_supported,
        "all_profiles_live": True,
        "no_profiles_superseded": True,
        "all_profiles_not_yet_researched": True,
        "batch_not_previously_changed": True,
    }
    stored = store.bootstrap_research_batch(batch.batch_id)
    checks["batch_not_previously_changed"] = stored is None or stored == batch
    for row in batch.profiles:
        profile = store.profile_for_person(row.household_id, row.person_id)
        if profile is None or profile.profile_id != row.profile_id:
            checks["all_profiles_live"] = False
            continue
        if store.supersession_for(row.profile_id) is not None:
            checks["no_profiles_superseded"] = False
        if (
            batch.kind is BootstrapBatchKind.initial
            and profile.research_posture is not ProfileResearchPosture.not_yet_researched
            and stored != batch
        ):
            checks["all_profiles_not_yet_researched"] = False
    blockers = tuple(name for name, passed in checks.items() if not passed)
    return BootstrapBatchReadiness(
        ready=not blockers,
        batch_id=batch.batch_id,
        batch_size=len(batch.profiles),
        checks=checks,
        blockers=blockers,
    )


def _current_anchor_digest(store: Any, profile_id: ProfileId) -> str | None:
    rows = store.research_anchors_for_profile(profile_id)
    return anchor_digest(effective_anchors(rows))


def _changed_anchor_profiles(store: Any, batch: BootstrapResearchBatch) -> tuple[ProfileId, ...]:
    return tuple(
        row.profile_id
        for row in batch.profiles
        if _current_anchor_digest(store, row.profile_id) != row.anchor_digest
    )


ProfileExecutor = Callable[..., Any]


def run_batch(
    composition: Any,
    batch: BootstrapResearchBatch,
    *,
    retry_failed: bool = False,
    max_profiles: int | None = None,
    executor: ProfileExecutor | None = None,
    now: Callable[[], datetime] | None = None,
) -> BootstrapBatchStatus:
    """Register then run in manifest order; completed rows are skipped on every replay."""
    if max_profiles is not None and max_profiles < 1:
        raise ValueError("--max-profiles must be positive")
    store = composition.store
    clock = now or (lambda: datetime.now(tz=UTC))
    with store.lock_bootstrap_batch(batch.batch_id):
        if batch.kind is BootstrapBatchKind.rerun:
            changed = _changed_anchor_profiles(store, batch)
            if changed:
                joined = ", ".join(str(profile_id) for profile_id in changed)
                raise ValueError(
                    f"rerun batch anchor state changed for profiles: {joined}; plan a new batch"
                )
        _load_durable_bootstrap_spend(composition, at=clock())
        store.register_bootstrap_research_batch(batch)
        execute = executor or load_entrypoint("mip_research.bootstrap_batch:run_bootstrap_profile")
        executed = 0
        for row in batch.profiles:
            if max_profiles is not None and executed >= max_profiles:
                break
            attempt = store.start_bootstrap_research_attempt(
                batch.batch_id,
                row.profile_id,
                started_at=clock(),
                retry_failed=retry_failed,
            )
            if attempt.result is not None:
                if attempt.result.outcome is BootstrapAttemptOutcome.failed:
                    break
                continue
            profile = store.profile_for_person(row.household_id, row.person_id)
            if profile is None or profile.profile_id != row.profile_id:
                terminal = BootstrapResearchAttemptResult(
                    outcome=BootstrapAttemptOutcome.failed,
                    failure_type="identity_spine_changed",
                    completed_at=clock(),
                )
            elif store.supersession_for(row.profile_id) is not None:
                terminal = BootstrapResearchAttemptResult(
                    outcome=BootstrapAttemptOutcome.failed,
                    failure_type="profile_superseded",
                    completed_at=clock(),
                )
            elif (
                batch.kind is BootstrapBatchKind.rerun
                and _current_anchor_digest(store, row.profile_id) != row.anchor_digest
            ):
                terminal = BootstrapResearchAttemptResult(
                    outcome=BootstrapAttemptOutcome.failed,
                    failure_type="anchor_state_changed",
                    completed_at=clock(),
                )
            else:
                try:
                    result = execute(
                        store=store,
                        config=composition.config,
                        llm=composition.llm,
                        gates=composition.gates,
                        budgets=composition.budgets,
                        profile=profile,
                        now=clock(),
                        expected_anchor_digest=(
                            row.anchor_digest if batch.kind is BootstrapBatchKind.rerun else None
                        ),
                    )
                    terminal = _classify(
                        result, started_at=attempt.started_at, completed_at=clock()
                    )
                except Exception as exc:  # durable class only; never persist provider text/PII
                    failure_type = type(exc).__name__
                    if (
                        batch.kind is BootstrapBatchKind.rerun
                        and _current_anchor_digest(store, row.profile_id) != row.anchor_digest
                    ):
                        failure_type = "anchor_state_changed"
                    terminal = _failed_result(
                        store,
                        row.profile_id,
                        started_at=attempt.started_at,
                        completed_at=clock(),
                        failure=failure_type,
                    )
            store.complete_bootstrap_research_attempt(attempt.attempt_id, terminal)
            executed += 1
            if terminal.outcome is BootstrapAttemptOutcome.failed:
                break
        return batch_status(store, batch)


__all__ = [
    "EXPANSION_BATCH_SIZE",
    "PILOT_BATCH_SIZE",
    "BootstrapBatchReadiness",
    "BootstrapBatchStatus",
    "BootstrapResearchCandidate",
    "BootstrapResearchSelection",
    "batch_readiness",
    "batch_status",
    "build_selection",
    "load_batch",
    "load_selection",
    "plan_batch",
    "plan_rerun_batch",
    "run_batch",
    "verify_batch",
]
