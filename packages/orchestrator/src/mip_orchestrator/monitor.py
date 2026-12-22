"""Credential-gated orchestration for the current-provider monitor.

The monitor is a watch-feed instance, but it is not an RSS feed.  Its poller executes a
bounded set of already-configured research probes and projects only source-backed results
through watch's monitor normalizer/router.  Every external construction happens beneath
the feed's activation context; durable cycle and per-household schedule rows make replay
idempotent after a process death.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from mip_contracts.activation import RequirementPredicateResult
from mip_contracts.adoption import CandidateSubjectKind
from mip_contracts.config import AppConfig, WatchFeedConfig
from mip_contracts.enums import (
    AnchorKind,
    CallSite,
    DevelopmentClass,
    IdentityStatus,
    MonitorRoute,
    RequirementPredicateKind,
)
from mip_contracts.ids import Money, ProfileId, RunId
from mip_contracts.research import ResearchSeed
from mip_contracts.retrieval import RetrievalRequest
from mip_contracts.route_comparison import RouteArm, RoutePolicyPayload
from mip_contracts.timeutil import require_aware
from mip_contracts.watch import (
    FeedPoller,
    MonitorCycleReceipt,
    MonitorObservation,
    MonitorProbe,
    MonitorProbeFailure,
    MonitorProbeResult,
    MonitorRoutePolicy,
    MonitorSubject,
    MonitorSubjectResultCheckpoint,
    MonitorSubjectSchedule,
    RawHit,
    anchor_is_stale,
)

from .activation import AuthorizedPoller, CapabilityContext, CapabilityScopedStore
from .entrypoints import load_entrypoint

MONITOR_STAGE = "monitor"
ROUTE_SUBJECT_KEY = "research_route/person_research"

_MONITOR_ROUTE_BY_ADOPTED_ARM = {
    RouteArm.A_direct_only: MonitorRoute.R4,
    RouteArm.B_parallel_base_x2: MonitorRoute.RETRIEVAL,
    RouteArm.C_parallel_pro_x2: MonitorRoute.RETRIEVAL,
    RouteArm.D_cascade_direct_then_base: MonitorRoute.R4_THEN_RETRIEVAL,
    RouteArm.E_cascade_direct_then_pro: MonitorRoute.R4_THEN_RETRIEVAL,
}


def _recorded_route_payload(
    payload_ref: str, config_path: Path | None
) -> RoutePolicyPayload | None:
    """Resolve #430's checked, content-addressed handoff without inventing route state."""

    root = config_path.resolve().parent if config_path is not None else Path.cwd()
    evidence_dir = root / "specs" / "evidence" / "issue-430"
    for path in sorted(evidence_dir.glob("preregistration-*.json")):
        document = json.loads(path.read_text())
        for key in ("candidate_payload", "incumbent_payload"):
            payload_document = document.get(key)
            if not isinstance(payload_document, dict):
                continue
            payload = RoutePolicyPayload.model_validate(payload_document)
            if payload.content_checksum == payload_ref:
                return payload
    return None


def resolve_monitor_route_policy(
    *,
    store: Any,
    fallback: MonitorRoutePolicy | None,
    config_path: Path | None,
) -> MonitorRoutePolicy:
    """Return #430's live adopted route, or the recorded incumbent for an empty ledger.

    A non-empty ledger is authoritative.  If its immutable payload cannot be resolved, the
    monitor refuses instead of silently executing the stale fallback route.
    """

    from mip_contracts.learning import ModelPromotionRefused

    try:
        adopted = store.active_adopted_version(
            CandidateSubjectKind.research_route, ROUTE_SUBJECT_KEY
        )
    except ModelPromotionRefused:
        if fallback is None:
            raise ValueError("monitor feed requires a recorded route policy") from None
        return fallback
    if adopted.disabled:
        if fallback is None:
            raise ValueError("disabled adopted route has no incumbent fallback")
        return fallback
    payload = _recorded_route_payload(adopted.payload_ref, config_path)
    if payload is None:
        raise ValueError(
            f"adopted route payload {adopted.payload_ref} is unavailable; refusing stale fallback"
        )
    route = _MONITOR_ROUTE_BY_ADOPTED_ARM.get(payload.selected_arm)
    if route is None:
        raise ValueError(
            f"adopted route {payload.selected_arm.value} is not representable by the M4 "
            "monitor route contract"
        )
    return MonitorRoutePolicy(
        route=route,
        policy_version=payload.policy_version,
        recorded_by=f"#430 adoption {adopted.adopted_by_event_id}",
        evidence_ref=f"adoption:{payload.content_checksum}",
    )


def _effective_anchor_rows(store: Any, config: AppConfig, now: datetime) -> tuple[Any, ...]:
    rows, _stamp = store.read_anchor_index()
    return tuple(
        row
        for row in rows
        if not row.stale
        and not anchor_is_stale(
            row,
            on=now.astimezone(UTC).date(),
            reconfirm_days=config.watch.anchor_reconfirm_days,
        )
    )


def _seed_for_profile(store: Any, profile: Any, rows: Sequence[Any]) -> ResearchSeed:
    snapshot = store.snapshot(profile.household_id)
    person = next((row for row in snapshot.people if row.person_id == profile.person_id), None)
    values = {row.anchor_kind: row.value_normalized for row in rows}
    municipality = values.get(AnchorKind.residence_geo) or values.get(AnchorKind.office_geo) or ""
    spouse_name = next(
        (row.full_name for row in snapshot.people if row.person_id != profile.person_id), None
    )
    return ResearchSeed(
        name=profile.display_name,
        spouse_name=spouse_name,
        municipality=municipality,
        age_band=(getattr(person, "age_band", None) or "unknown"),
        occupation_hint=values.get(AnchorKind.employer),
        disambiguators=(),
    )


def _latest_identity_run(store: Any, profile_id: ProfileId) -> Any | None:
    """Read the latest identity-bearing run across the three monitor-authoritative sites."""

    epoch = datetime.min.replace(tzinfo=UTC)
    runs = tuple(
        run
        for site in (CallSite.R1, CallSite.R2, CallSite.RETRIEVAL)
        if (run := store.latest_profile_run(profile_id, site)) is not None
    )
    if not runs:
        return None
    return max(
        runs,
        key=lambda run: (
            run.completed_at or run.started_at or epoch,
            run.call_site.value,
            str(run.run_id),
        ),
    )


def eligible_subjects(store: Any, config: AppConfig, now: datetime) -> tuple[MonitorSubject, ...]:
    """Return effective profiles whose latest identity run is confirmed with fresh anchors.

    Profile posture is a historical projection and is deliberately not authorization.  The
    latest R1/R2/RETRIEVAL run and the store's effective-person ownership read are the two
    current facts that decide whether a profile may become an outbound subject.
    """

    require_aware(now)
    anchors = _effective_anchor_rows(store, config, now)
    by_person: dict[str, list[Any]] = {}
    for row in anchors:
        by_person.setdefault(str(row.person_id), []).append(row)

    subjects: list[MonitorSubject] = []
    for household in sorted(store.list_households(), key=str):
        snapshot = store.snapshot(household)
        if not snapshot.people:
            continue
        # Monitor cadence and crash checkpoints are household-scoped, and the incumbent
        # R4 sweep builds its seed from this same primary person.  Selecting another live
        # profile as a second subject would probe one household twice and collide on the
        # durable (cycle_id, household_id) checkpoint key.
        primary_person_id = snapshot.people[0].person_id
        retired = {
            row.superseded_profile_id for row in store.supersessions_for_household(household)
        }
        for profile in sorted(
            store.profiles_for_household(household), key=lambda row: str(row.profile_id)
        ):
            latest_run = _latest_identity_run(store, profile.profile_id)
            if (
                profile.profile_id in retired
                or profile.person_id != primary_person_id
                or store.effective_household_for_person(profile.person_id) != household
                or latest_run is None
                or latest_run.identity_status is not IdentityStatus.CONFIRMED
            ):
                continue
            rows = [
                row
                for row in by_person.get(str(profile.person_id), [])
                if row.household_id is None or row.household_id == household
            ]
            kinds = tuple(sorted({row.anchor_kind for row in rows}, key=lambda kind: kind.value))
            if len(kinds) < 2:
                continue
            subjects.append(
                MonitorSubject(
                    household_id=household,
                    person_id=profile.person_id,
                    profile_id=profile.profile_id,
                    seed=_seed_for_profile(store, profile, rows),
                    anchor_kinds=kinds,
                )
            )
    return tuple(subjects)


class R4MonitorProbe:
    """Run one household through the configured R4 sweep and normalize its durable runs."""

    def __init__(self, *, composition: Any, feed_id: str = "current-provider-monitor") -> None:
        self.composition = composition
        self.feed_id = feed_id

    def probe(self, subject: MonitorSubject, *, now: datetime) -> MonitorProbeResult:
        require_aware(now)
        estimate = Money(self.composition.config.budgets.monitor)
        self.composition.budgets.check_stage(MONITOR_STAGE, estimate)
        budget = self.composition.budgets.budget_for(subject.household_id)
        lease = budget.reserve(estimate)
        try:
            sweep = load_entrypoint(self.composition.runtime.watch_sweep)
            runs = tuple(
                sweep(
                    [subject.household_id],
                    store=self.composition.store,
                    llm=self.composition.llm,
                    gates=self.composition.gates,
                    config=self.composition.config,
                    clock=lambda: now,
                )
            )
            normalize = load_entrypoint("mip_watch.monitor:normalise_research_run")
            observations = tuple(
                observation
                for run in runs
                for observation in normalize(run, feed_id=self.feed_id, first_seen_at=now)
            )
            cost = Money(sum((run.cost for run in runs), Decimal(0)))
            result = MonitorProbeResult(
                subject=subject,
                observations=observations,
                receipt_refs=tuple(str(run.run_id) for run in runs),
                cost=cost,
            )
        except MonitorProbeFailure:
            lease.release()
            raise
        except Exception as exc:
            lease.release()
            raise MonitorProbeFailure(subject, type(exc).__name__, retryable=True) from exc
        lease.commit(result.cost)
        self.composition.budgets.record_spend_for(subject.household_id, MONITOR_STAGE, result.cost)
        return result


class _OneSubjectSeedSource:
    def __init__(self, subject: MonitorSubject) -> None:
        self.subject = subject

    def require_read_only_authority(self) -> None:
        return

    def read_research_seeds(
        self, profile_ids: tuple[ProfileId, ...]
    ) -> Mapping[ProfileId, ResearchSeed]:
        if profile_ids != (self.subject.profile_id,):
            return {}
        return {self.subject.profile_id: self.subject.seed}

    def close(self) -> None:
        return


class RetrievalMonitorProbe:
    """Execute one sealed retrieval request and normalize only admitted source material.

    The default runner is deliberately resolved lazily; tests and recorded exercises can
    inject the same narrow callable without acquiring a live credential.
    """

    def __init__(
        self,
        *,
        composition: Any,
        feed_id: str = "current-provider-monitor",
        executor: Callable[
            [MonitorSubject, datetime], tuple[tuple[Any, ...], tuple[str, ...], Money]
        ]
        | None = None,
    ) -> None:
        self.composition = composition
        self.feed_id = feed_id
        self._executor = executor or self._execute_subject

    def probe(self, subject: MonitorSubject, *, now: datetime) -> MonitorProbeResult:
        require_aware(now)
        estimate = Money(self.composition.config.budgets.monitor)
        self.composition.budgets.check_stage(MONITOR_STAGE, estimate)
        lease = self.composition.budgets.budget_for(subject.household_id).reserve(estimate)
        try:
            admitted, receipt_refs, cost = self._executor(subject, now)
            normalize = load_entrypoint("mip_watch.monitor:normalise_retrieval_result")
            observations = tuple(
                observation
                for result in admitted
                for observation in normalize(
                    result,
                    household_id=subject.household_id,
                    feed_id=self.feed_id,
                    first_seen_at=now,
                )
            )
            result = MonitorProbeResult(
                subject=subject,
                observations=observations,
                receipt_refs=receipt_refs,
                cost=cost,
            )
        except MonitorProbeFailure:
            lease.release()
            raise
        except Exception as exc:
            lease.release()
            raise MonitorProbeFailure(subject, type(exc).__name__, retryable=True) from exc
        lease.commit(result.cost)
        self.composition.budgets.record_spend_for(subject.household_id, MONITOR_STAGE, result.cost)
        return result

    def _execute_subject(
        self, subject: MonitorSubject, now: datetime
    ) -> tuple[tuple[Any, ...], tuple[str, ...], Money]:
        """Use the sealed execution seam; provider/service details remain entry points."""

        # The existing retrieval executor requires a durable policy, dedicated store and
        # vault.  Keeping their construction in this callable means activation and budget
        from .retrieval_execution import execute_sealed_retrieval_plan
        from .retrieval_plan import RetrievalPlanCohort, build_retrieval_plan

        config_path = self.composition.config_path
        if config_path is None:
            raise ValueError("retrieval monitor requires the checked config path")
        retrieval_config = load_entrypoint("mip_retrieval.settings:load_retrieval_config")(
            config_path
        )
        request_factory = load_entrypoint("mip_research:build_person_research_request_for_tier")
        request_version = load_entrypoint("mip_research:PERSON_RESEARCH_REQUEST_VERSION")

        def configured_request(
            seed: ResearchSeed,
            *,
            repeat_ordinal: int,
            version: str = request_version,
        ) -> RetrievalRequest:
            return request_factory(
                seed,
                repeat_ordinal=repeat_ordinal,
                version=version,
                tier=retrieval_config.default_tier,
            )

        cohort = RetrievalPlanCohort(
            cohort_id=f"monitor-{subject.profile_id}",
            cohort_version=now.astimezone(UTC).date().isoformat(),
            profile_ids=(subject.profile_id,),
        )
        manifest = build_retrieval_plan(
            cohort,
            source=_OneSubjectSeedSource(subject),
            request_factory=configured_request,
            request_factory_version=request_version,
            retrieval_config=retrieval_config,
        )
        runner = load_entrypoint("mip_orchestrator.monitor:_execute_monitor_manifest")
        return runner(
            composition=self.composition,
            subject=subject,
            manifest=manifest,
            retrieval_config=retrieval_config,
            execute=execute_sealed_retrieval_plan,
            now=now,
        )


def _execute_monitor_manifest(
    *,
    composition: Any,
    subject: MonitorSubject,
    manifest: Any,
    retrieval_config: Any,
    execute: Callable[..., dict[str, Any]],
    now: datetime,
) -> tuple[tuple[Any, ...], tuple[str, ...], Money]:
    """Compose the existing sealed executor, admission ledger and promotion bridge."""

    from mip_contracts.ids import RetrievalBatchId
    from mip_contracts.retrieval import RetrievalArtifactRole, RetrievalCallStatus

    from .retrieval_execution import LIFECYCLE_EPOCH, RetrievalBatchBindings
    from .retrieval_promotion import _read_admitted, promote_retrieval_batch

    policy_ref = composition.monitor_route_policy()
    store_type = load_entrypoint("mip_store.retrieval_postgres:PostgresRetrievalStore")
    retrieval_store = store_type.connect()
    try:
        execution_policy_id = composition.config.watch.monitor.retrieval_execution_policy_id.strip()
        if not execution_policy_id:
            raise ValueError("retrieval monitor execution policy id is unavailable")
        policy = retrieval_store.active_policy(execution_policy_id)
        if policy is None:
            raise ValueError("retrieval monitor execution policy is unavailable")
        estimate = load_entrypoint("mip_retrieval.pricing:estimate_sealed_requests")(
            retrieval_config, tuple(row.request for row in manifest.requests)
        )
        bindings = RetrievalBatchBindings(
            manifest=manifest,
            config=retrieval_config,
            estimate=estimate,
            report={"source": "current-provider-monitor"},
            policy_id=policy.policy_id,
            policy_version=policy.policy_version,
        )
        secrets = load_entrypoint("mip_retrieval.settings:load_retrieval_secrets")()
        api_key = secrets.reveal_parallel_api_key()
        if api_key is None:
            raise ValueError("retrieval monitor provider credential is unavailable")
        capabilities = load_entrypoint("mip_retrieval.providers.parallel:parallel_capabilities")()

        def provider_factory(capture: Any) -> Any:
            return load_entrypoint("mip_retrieval.providers.parallel:build_parallel_provider")(
                capabilities,
                api_key=api_key,
                pricing=retrieval_config.pricing,
                raw_capture=capture,
                poll_interval_seconds=retrieval_config.limits.poll_interval_seconds,
                call_timeout_seconds=retrieval_config.limits.call_timeout_seconds,
                max_retry_attempts=retrieval_config.limits.max_retry_attempts,
            )

        vault_root = os.getenv("MIP_RETRIEVAL_VAULT_ROOT", "").strip()
        if not vault_root:
            raise ValueError("retrieval monitor vault is unavailable")
        root = Path(vault_root).resolve(strict=True)
        vault = load_entrypoint("mip_ingest.vault:Vault")(root)
        raw_sink = load_entrypoint("mip_ingest.retrieval_vault:RetrievalVaultSink")(root)
        admission = load_entrypoint("mip_retrieval.admission:ContentAdmissionFilter")(
            now=LIFECYCLE_EPOCH
        )
        recover = load_entrypoint("mip_retrieval.providers.parallel:recover_parallel_task_run_id")

        def recover_run_id(artifact_id: str) -> str:
            return recover(raw_sink.read_raw_artifact(artifact_id))

        summary = execute(
            bindings,
            store=retrieval_store,
            provider_factory=provider_factory,
            raw_sink=raw_sink,
            content_admission=admission,
            vault_store=vault.store,
            admitted_namespace=load_entrypoint(
                "mip_contracts.retrieval_retention:RETRIEVAL_ADMITTED_NAMESPACE"
            ),
            artifact_epoch=load_entrypoint("mip_ingest.retrieval_vault:RETRIEVAL_VAULT_EPOCH"),
            provider_run_id_recovery=recover_run_id,
        )
        batch_id = str(summary["batch_id"])
        admitted: list[Any] = []
        calls = retrieval_store.batch_calls(RetrievalBatchId(batch_id))
        for call in calls:
            if call.status is not RetrievalCallStatus.completed:
                continue
            result = retrieval_store.call_result(call.call_id)
            if result is None:
                continue
            admitted.extend(
                _read_admitted(vault, call, reference)
                for reference in result.admitted_artifacts
                if reference.role is RetrievalArtifactRole.admitted
            )
        promote_retrieval_batch(
            store=composition.store,
            retrieval_store=retrieval_store,
            retrieval_vault=vault,
            batch_id=batch_id,
            operator=policy_ref.recorded_by,
            decision_ref=policy_ref.evidence_ref,
            now=lambda: now,
        )
        refs = (batch_id, *(str(call.call_id) for call in calls))
        return tuple(admitted), refs, Money(summary["computed_cost"])
    finally:
        with suppress(Exception):
            retrieval_store.close()


@dataclass(frozen=True)
class CascadingMonitorProbe:
    primary: MonitorProbe
    fallback: MonitorProbe

    def probe(self, subject: MonitorSubject, *, now: datetime) -> MonitorProbeResult:
        try:
            first = self.primary.probe(subject, now=now)
        except MonitorProbeFailure:
            return self.fallback.probe(subject, now=now)
        if first.observations:
            return first
        second = self.fallback.probe(subject, now=now)
        return MonitorProbeResult(
            subject=subject,
            observations=second.observations,
            receipt_refs=(*first.receipt_refs, *second.receipt_refs),
            cost=Money(first.cost + second.cost),
        )


def _cycle_id(feed_id: str, now: datetime) -> str:
    day = now.astimezone(UTC).date().isoformat()
    digest = hashlib.sha256(f"{feed_id}\0{day}".encode()).hexdigest()[:20]
    return f"monitor-{day}-{digest}"


def _empty_receipt(
    *,
    cycle_id: str,
    feed_id: str,
    route: MonitorRoute,
    policy_version: str,
    now: datetime,
    subjects_due: int,
) -> MonitorCycleReceipt:
    return MonitorCycleReceipt(
        cycle_id=cycle_id,
        feed_id=feed_id,
        route=route,
        policy_version=policy_version,
        started_at=now,
        capability_state="active",
        subjects_due=subjects_due,
        subjects_probed=0,
        probes_failed=0,
        observations=0,
        raw_hits_new=0,
        raw_hits_duplicate=0,
        repeats=0,
        refused_subject_binding=0,
        unmatched=0,
        events_ordinary=0,
        events_urgent=0,
    )


class CurrentProviderMonitorPoller(FeedPoller):
    """One bounded, resumable monitor cycle presented through the FeedPoller seam."""

    def __init__(
        self,
        *,
        composition: Any,
        feed: WatchFeedConfig,
        context: CapabilityContext,
        now: datetime,
    ) -> None:
        self.composition = composition
        self.feed = feed
        self.feed_id = feed.feed_id
        self.context = context
        self.now = now
        self.store = CapabilityScopedStore(context, composition.store)
        self.receipt: MonitorCycleReceipt | None = None
        self._observations: dict[str, tuple[MonitorObservation, MonitorSubject]] = {}
        self._counts: Counter[str] = Counter()
        self._run_ids: list[RunId] = []
        self._cost = Money(0)

    def poll(self) -> list[RawHit]:
        require_aware(self.now)
        policy = self.composition.monitor_route_policy()
        cycle_id = _cycle_id(self.feed_id, self.now)
        existing = next(
            (row for row in self.store.monitor_cycles(1000) if row.cycle_id == cycle_id), None
        )
        if existing is not None and existing.completed_at is not None:
            self.receipt = existing
            return []

        restored = self.store.monitor_subject_results(cycle_id)
        checkpointed_households = {row.household_id for row in restored}
        for row in restored:
            self._counts["subjects_probed"] += 1
            if not row.probe_succeeded:
                self._counts["probes_failed"] += 1
                assert row.failure_class is not None
                self._counts[f"failure:{row.failure_class}"] += 1
            for name in (
                "observations",
                "raw_hits_new",
                "raw_hits_duplicate",
                "repeats",
                "refused_subject_binding",
                "unmatched",
                "events_ordinary",
                "events_urgent",
            ):
                self._counts[name] += getattr(row, name)
            self._cost += row.cost
            for run_id in row.run_ids:
                if run_id not in self._run_ids:
                    self._run_ids.append(run_id)

        subjects = eligible_subjects(self.store, self.composition.config, self.now)
        schedule_by_household = {
            row.household_id: row for row in self.store.monitor_schedule(self.feed_id)
        }
        first_due_at = self.now
        due_candidates: list[tuple[datetime, str, MonitorSubject]] = []
        for subject in subjects:
            schedule = schedule_by_household.get(subject.household_id)
            if subject.household_id in checkpointed_households:
                continue
            if (
                schedule is not None
                and schedule.last_cycle_id != cycle_id
                and (
                    schedule.next_due_at > self.now
                    or (schedule.backoff_until is not None and schedule.backoff_until > self.now)
                )
            ):
                continue
            due_candidates.append(
                (
                    schedule.next_due_at if schedule is not None else first_due_at,
                    str(subject.household_id),
                    subject,
                )
            )
        due = tuple(
            subject
            for _next_due, _household, subject in sorted(
                due_candidates,
                key=lambda row: (row[0], row[1]),
            )
        )[: self.composition.config.watch.monitor.max_subjects_per_cycle]
        receipt = existing or self.store.record_monitor_cycle(
            _empty_receipt(
                cycle_id=cycle_id,
                feed_id=self.feed_id,
                route=policy.route,
                policy_version=policy.policy_version,
                now=self.now,
                subjects_due=len(due),
            )
        )
        probe = self.composition.monitor_probe(policy.route)
        hits: list[RawHit] = []
        for subject in due:
            previous = schedule_by_household.get(subject.household_id)
            before = self._counts.copy()
            subject_cost = Money(0)
            subject_run_ids: list[RunId] = []
            failure_class: str | None = None
            try:
                result = probe.probe(subject, now=self.now)
                self._checkpoint_successful_probe(
                    result=result,
                    subject=subject,
                    cycle_id=cycle_id,
                    before=before,
                    hits=hits,
                )
                continue
            except MonitorProbeFailure as exc:
                failures = (previous.consecutive_failures if previous is not None else 0) + 1
                hours = min(
                    self.composition.config.watch.monitor.failure_backoff_hours
                    * (2 ** (failures - 1)),
                    self.composition.config.watch.monitor.max_backoff_days * 24,
                )
                backoff = self.now + timedelta(hours=hours)
                self._counts["subjects_probed"] += 1
                self._counts["probes_failed"] += 1
                self._counts[f"failure:{exc.error_class}"] += 1
                failure_class = exc.error_class
                schedule = MonitorSubjectSchedule(
                    feed_id=self.feed_id,
                    household_id=subject.household_id,
                    last_probe_at=self.now,
                    next_due_at=backoff,
                    consecutive_failures=failures,
                    backoff_until=backoff,
                    last_cycle_id=cycle_id,
                    eligibility="eligible",
                    updated_at=self.now,
                )
            checkpoint = MonitorSubjectResultCheckpoint(
                cycle_id=cycle_id,
                feed_id=self.feed_id,
                household_id=subject.household_id,
                completed_at=self.now,
                probe_succeeded=failure_class is None,
                observations=self._counts["observations"] - before["observations"],
                raw_hits_new=self._counts["raw_hits_new"] - before["raw_hits_new"],
                raw_hits_duplicate=(
                    self._counts["raw_hits_duplicate"] - before["raw_hits_duplicate"]
                ),
                repeats=self._counts["repeats"] - before["repeats"],
                refused_subject_binding=(
                    self._counts["refused_subject_binding"] - before["refused_subject_binding"]
                ),
                unmatched=self._counts["unmatched"] - before["unmatched"],
                events_ordinary=(self._counts["events_ordinary"] - before["events_ordinary"]),
                events_urgent=self._counts["events_urgent"] - before["events_urgent"],
                cost=subject_cost,
                failure_class=failure_class,
                run_ids=tuple(subject_run_ids),
            )
            self.store.checkpoint_monitor_subject(checkpoint, schedule)

        failures = {
            name.removeprefix("failure:"): count
            for name, count in self._counts.items()
            if name.startswith("failure:")
        }
        completed = receipt.model_copy(
            update={
                "completed_at": self.now,
                "subjects_probed": self._counts["subjects_probed"],
                "probes_failed": self._counts["probes_failed"],
                "observations": self._counts["observations"],
                "raw_hits_new": self._counts["raw_hits_new"],
                "raw_hits_duplicate": self._counts["raw_hits_duplicate"],
                "repeats": self._counts["repeats"],
                "refused_subject_binding": self._counts["refused_subject_binding"],
                "unmatched": self._counts["unmatched"],
                "events_ordinary": self._counts["events_ordinary"],
                "events_urgent": self._counts["events_urgent"],
                "cost": self._cost,
                "failure_classes": failures,
                "outage": bool(self._counts["subjects_probed"])
                and self._counts["probes_failed"] == self._counts["subjects_probed"],
                "run_ids": tuple(self._run_ids),
            }
        )
        self.receipt = self.store.complete_monitor_cycle(completed)
        if self.receipt.subjects_probed:
            outage = self.receipt.outage
            if outage:
                self.store.record_health_event(
                    component="watch",
                    event_type="monitor_probe_failed",
                    source=self.feed_id,
                    error_type="MonitorProbeFailure",
                    at=self.now,
                )
            self.store.append_requirement_observation(
                RequirementPredicateResult(
                    capability=self.context.capability,
                    predicate=RequirementPredicateKind.execution_receipt_recent,
                    satisfied=not outage,
                    subject=f"monitor cycle {cycle_id}",
                    observed=("provider outage" if outage else "provider cycle completed"),
                    observed_at=self.now,
                )
            )
        return hits

    def _checkpoint_successful_probe(
        self,
        *,
        result: Any,
        subject: Any,
        cycle_id: str,
        before: Counter[str],
        hits: list[RawHit],
    ) -> None:
        """Atomically persist one successful probe and its recovery checkpoint."""

        # The raw-hit dedupe boundary cannot commit before its routed event and the
        # checkpoint that tells a resumed cycle not to replay this subject.  Both store
        # implementations make their per-write scopes savepoints under this unit of work.
        with self.store.transaction():
            self._counts["subjects_probed"] += 1
            self._counts["observations"] += len(result.observations)
            self._cost += result.cost
            subject_run_ids: list[RunId] = []
            for ref in result.receipt_refs:
                if ref.startswith("run-"):
                    run_id = RunId(ref)
                    if run_id not in subject_run_ids:
                        subject_run_ids.append(run_id)
                    if run_id not in self._run_ids:
                        self._run_ids.append(run_id)
            for observation in result.observations:
                hit = load_entrypoint("mip_watch.monitor:to_raw_hit")(observation)
                self._observations[hit.dedupe_hash] = (observation, subject)
                hits.append(hit)
                self.ingest(hit, self.store)
            schedule = MonitorSubjectSchedule(
                feed_id=self.feed_id,
                household_id=subject.household_id,
                last_probe_at=self.now,
                next_due_at=self.now
                + timedelta(days=self.composition.config.watch.monitor.cadence_days),
                consecutive_failures=0,
                backoff_until=None,
                last_cycle_id=cycle_id,
                eligibility="eligible",
                updated_at=self.now,
            )
            checkpoint = MonitorSubjectResultCheckpoint(
                cycle_id=cycle_id,
                feed_id=self.feed_id,
                household_id=subject.household_id,
                completed_at=self.now,
                probe_succeeded=True,
                observations=self._counts["observations"] - before["observations"],
                raw_hits_new=self._counts["raw_hits_new"] - before["raw_hits_new"],
                raw_hits_duplicate=(
                    self._counts["raw_hits_duplicate"] - before["raw_hits_duplicate"]
                ),
                repeats=self._counts["repeats"] - before["repeats"],
                refused_subject_binding=(
                    self._counts["refused_subject_binding"] - before["refused_subject_binding"]
                ),
                unmatched=self._counts["unmatched"] - before["unmatched"],
                events_ordinary=(self._counts["events_ordinary"] - before["events_ordinary"]),
                events_urgent=self._counts["events_urgent"] - before["events_urgent"],
                cost=result.cost,
                failure_class=None,
                run_ids=tuple(subject_run_ids),
            )
            self.store.checkpoint_monitor_subject(checkpoint, schedule)

    def ingest(self, hit: RawHit, store: Any) -> tuple[Any, ...]:
        """Persist and route one hit through M2's subject-binding and repeat guards."""

        observation, subject = self._observations[hit.dedupe_hash]
        if not store.record_raw_hit(hit):
            self._counts["raw_hits_duplicate"] += 1
            return ()
        self._counts["raw_hits_new"] += 1
        match_hit = load_entrypoint("mip_watch:match_hit")
        matches = tuple(match_hit(hit, store=store, persist=False))
        selected = next(
            (
                match
                for match in matches
                if match.person_id == subject.person_id
                and match.household_id == observation.household_id
            ),
            None,
        )
        if selected is None:
            self._counts["refused_subject_binding"] += 1
            return ()
        store.record_match(selected)
        decision = load_entrypoint("mip_watch.monitor:route_development")(
            observation,
            hit,
            selected,
            prior_events=store.events_for_digest(),
            config=self.composition.config.watch.monitor,
        )
        self._counts[decision.disposition] += 1
        if decision.event is None:
            return ()
        store.record(decision.event)
        development = decision.event.evidence["development_class"]
        self._counts[
            "events_urgent" if development == DevelopmentClass.urgent.value else "events_ordinary"
        ] += 1
        return (decision.event,)


def run_monitor_cycle(
    composition: Any,
    feed: WatchFeedConfig,
    context: CapabilityContext,
    now: datetime,
) -> MonitorCycleReceipt:
    """Run one monitor feed cycle under the same authorization wrapper as RSS feeds."""

    require_aware(now)
    with context.active_operation():
        poller_type = load_entrypoint(feed.poller_entrypoint)
        poller = poller_type(composition=composition, feed=feed, context=context, now=now)
        authorized = AuthorizedPoller(context, poller)
    authorized.poll()
    if poller.receipt is None:
        raise RuntimeError("monitor poller completed without a cycle receipt")
    return poller.receipt


__all__ = [
    "CascadingMonitorProbe",
    "CurrentProviderMonitorPoller",
    "R4MonitorProbe",
    "RetrievalMonitorProbe",
    "eligible_subjects",
    "resolve_monitor_route_policy",
    "run_monitor_cycle",
]
