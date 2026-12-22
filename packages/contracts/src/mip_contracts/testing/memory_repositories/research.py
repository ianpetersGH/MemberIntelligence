# ruff: noqa: F401, F403, F405, F811, PERF401
"""Research, enrichment, retention, and route-evidence repository."""

from __future__ import annotations

import hashlib
import re
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Iterator

from mip_contracts.bootstrap_research import (
    BootstrapAttemptOutcome,
    BootstrapBatchKind,
    BootstrapResearchAttempt,
    BootstrapResearchAttemptResult,
    BootstrapResearchBatch,
)
from mip_contracts.ids import ProfileId
from mip_contracts.llm import CallLogEntry
from mip_contracts.retention import (
    ArtifactClass,
    DisposalReason,
    EvidenceUnavailable,
    EvidenceUnavailableReason,
    RetentionBackfillReport,
    RetentionCandidates,
    RetentionDecision,
    RetentionPreview,
    RetentionSubjectKind,
    RetentionTombstone,
    VaultRetentionReference,
)

from .. import memory_store as _facade
from ._base import *  # noqa: F401,F403

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


def _deed_is_live(deed: TerritorialDeedRecord) -> bool:
    """Whether a stored deed still references its vault artifact.

    ``vault_deleted_at`` is a Postgres column, not a field on the shared contract: the
    in-memory twin only grows the attribute once ``tombstone_vault_references`` copies it
    onto the row. Reading it directly therefore raised ``AttributeError`` for any deed that
    had never been tombstoned — every ordinary one — which is the opposite of the intended
    "a deed nobody disposed of is live". Read it defensively so both stores agree.
    """

    return getattr(deed, "vault_deleted_at", None) is None


def _now() -> datetime:
    return _facade._now()


class ResearchRepo(_InMemoryBase):
    """Mechanical ResearchRepo mixin; state and transaction ownership remain on the facade."""

    def _bootstrap_research_state(self) -> None:
        if hasattr(self, "bootstrap_research_batches"):
            return
        self.bootstrap_research_batches: dict[str, BootstrapResearchBatch] = {}
        self.bootstrap_research_attempt_rows: dict[str, BootstrapResearchAttempt] = {}

    def persist(self, run: ResearchRunRecord) -> RunId:
        """Every run, whatever its outcome — refusals and ambiguities are completeness
        information and prompt-tuning signal, not failures to discard (Tech §3)."""
        clash = next(
            (
                existing
                for existing in self.research_runs.values()
                if existing.cache_key == run.cache_key and existing.run_id != run.run_id
            ),
            None,
        )
        if clash is not None:
            raise CacheKeyConflict(
                f"cache_key {run.cache_key!r} already belongs to run {clash.run_id!r}; look up "
                "before calling (F3.15)"
            )
        run = run.model_copy(
            update={
                "review_reasons": [
                    PersistedRejectReason.from_value(reason) for reason in run.review_reasons
                ]
            }
        )
        self.research_runs[run.run_id] = run
        self._record_audit("research", "persist", "research_run", run.run_id)
        return run.run_id

    def register_bootstrap_research_batch(
        self, batch: BootstrapResearchBatch
    ) -> BootstrapResearchBatch:
        self._bootstrap_research_state()
        existing = self.bootstrap_research_batches.get(batch.batch_id)
        if existing is not None:
            if existing != batch:
                raise ValueError("bootstrap batch ID is already bound to different content")
            return existing
        self._profile_state()
        for row in batch.profiles:
            owner = self.profile_for_person(row.household_id, row.person_id)
            if owner is None or owner.profile_id != row.profile_id:
                raise ValueError("bootstrap batch profile is not live on the identity spine")
            if batch.kind is BootstrapBatchKind.initial and any(
                previous.kind is BootstrapBatchKind.initial
                and any(item.profile_id == row.profile_id for item in previous.profiles)
                for previous in self.bootstrap_research_batches.values()
            ):
                raise ValueError("profile already belongs to an initial bootstrap research batch")
        self.bootstrap_research_batches[batch.batch_id] = batch
        self._record_audit("orchestrator", "insert", "bootstrap_research_batch", batch.batch_id)
        return batch

    def bootstrap_research_batch(self, batch_id: str) -> BootstrapResearchBatch | None:
        self._bootstrap_research_state()
        return self.bootstrap_research_batches.get(batch_id)

    def start_bootstrap_research_attempt(
        self,
        batch_id: str,
        profile_id: ProfileId,
        *,
        started_at: datetime,
        retry_failed: bool = False,
    ) -> BootstrapResearchAttempt:
        if started_at.tzinfo is None or started_at.utcoffset() is None:
            raise ValueError("bootstrap research attempt time must be timezone-aware")
        self._bootstrap_research_state()
        batch = self.bootstrap_research_batches.get(batch_id)
        if batch is None:
            raise ValueError("unknown bootstrap research batch")
        if not any(row.profile_id == profile_id for row in batch.profiles):
            raise ValueError("profile is not a member of the bootstrap research batch")
        prior = sorted(
            (
                row
                for row in self.bootstrap_research_attempt_rows.values()
                if row.batch_id == batch_id and row.profile_id == profile_id
            ),
            key=lambda row: row.attempt_number,
        )
        if prior:
            latest = prior[-1]
            if (
                latest.result is None
                or latest.result.outcome is not BootstrapAttemptOutcome.failed
                or not retry_failed
            ):
                return latest
        attempt_number = len(prior) + 1
        digest = hashlib.sha256(f"{batch_id}|{profile_id}|{attempt_number}".encode()).hexdigest()[
            :24
        ]
        attempt = BootstrapResearchAttempt(
            attempt_id=f"bootstrap-attempt-{digest}",
            batch_id=batch_id,
            profile_id=profile_id,
            attempt_number=attempt_number,
            started_at=started_at,
        )
        self.bootstrap_research_attempt_rows[attempt.attempt_id] = attempt
        self._record_audit(
            "orchestrator", "insert", "bootstrap_research_attempt", attempt.attempt_id
        )
        return attempt

    def complete_bootstrap_research_attempt(
        self, attempt_id: str, result: BootstrapResearchAttemptResult
    ) -> BootstrapResearchAttempt:
        self._bootstrap_research_state()
        attempt = self.bootstrap_research_attempt_rows.get(attempt_id)
        if attempt is None:
            raise ValueError("unknown bootstrap research attempt")
        if attempt.result is not None:
            if attempt.result != result:
                raise ValueError("bootstrap research attempt already has a different result")
            return attempt
        completed = attempt.model_copy(update={"result": result})
        self.bootstrap_research_attempt_rows[attempt_id] = completed
        self._record_audit(
            "orchestrator", "insert", "bootstrap_research_attempt_result", attempt_id
        )
        return completed

    def bootstrap_research_attempts(self, batch_id: str) -> tuple[BootstrapResearchAttempt, ...]:
        self._bootstrap_research_state()
        batch = self.bootstrap_research_batches.get(batch_id)
        ordinal = (
            {row.profile_id: row.ordinal for row in batch.profiles} if batch is not None else {}
        )
        return tuple(
            sorted(
                (
                    row
                    for row in self.bootstrap_research_attempt_rows.values()
                    if row.batch_id == batch_id
                ),
                key=lambda row: (ordinal.get(row.profile_id, 0), row.attempt_number),
            )
        )

    def bootstrap_research_spend(self, *, since: datetime) -> dict[HouseholdId, Money]:
        if since.tzinfo is None or since.utcoffset() is None:
            raise ValueError("bootstrap research spend lower bound must be timezone-aware")
        self._bootstrap_research_state()
        totals: dict[HouseholdId, Money] = {}
        for attempt in self.bootstrap_research_attempt_rows.values():
            if attempt.result is None or attempt.result.completed_at < since:
                continue
            batch = self.bootstrap_research_batches[attempt.batch_id]
            member = next(row for row in batch.profiles if row.profile_id == attempt.profile_id)
            totals[member.household_id] = (
                totals.get(member.household_id, Money(0)) + attempt.result.marginal_spend
            )
        return totals

    @contextmanager
    def lock_bootstrap_batch(self, batch_id: str) -> Iterator[None]:
        self._bootstrap_research_state()
        with self._bootstrap_batch_locks_guard:
            lock = self._bootstrap_batch_locks.setdefault(batch_id, RLock())
        with lock:
            yield

    def in_flight_bootstrap_research_attempt(self, profile_id: ProfileId) -> bool:
        self._bootstrap_research_state()
        return any(
            row.profile_id == profile_id and row.result is None
            for row in self.bootstrap_research_attempt_rows.values()
        )

    def lookup(self, cache_key: str) -> ResearchRunRecord | None:
        for run in self.research_runs.values():
            if run.cache_key == cache_key:
                return run
        return None

    def reserve_panel_slot(self, week_key: str, max_count: int) -> bool:
        key = f"panel_week:{week_key}"
        current = self.dials.get(key)
        used = int(current.value) if current is not None else 0
        if used >= max_count:
            return False
        self.dials[key] = DialValue(
            dial=key,
            value=float(used + 1),
            reason="research panel weekly counter (Phase 4.4)",
            set_at=_now(),
        )
        return True

    def latest_run(self, household: HouseholdId, call_site: CallSite) -> ResearchRunRecord | None:
        """The household's most recent run at a call site (Architecture B.7).

        Ordered by ``completed_at``/``started_at`` where they exist and by insertion
        otherwise, which is what the Postgres implementation does with the same columns.
        """
        runs = [
            (index, run)
            for index, run in enumerate(self.research_runs.values())
            if run.household_id == household and run.call_site is call_site
        ]
        if not runs:
            return None
        _, latest = max(
            runs, key=lambda item: (item[1].completed_at or item[1].started_at or _EPOCH, item[0])
        )
        return latest

    def latest_profile_run(
        self, profile_id: ProfileId, call_site: CallSite
    ) -> ResearchRunRecord | None:
        """Read a profile's own R1/R2 history without consulting another adult's run."""

        runs = [
            (index, run)
            for index, run in enumerate(self.research_runs.values())
            if run.profile_id == profile_id and run.call_site is call_site
        ]
        if not runs:
            return None
        _, latest = max(
            runs, key=lambda item: (item[1].completed_at or item[1].started_at or _EPOCH, item[0])
        )
        return latest

    def get_run(self, run_id: RunId) -> ResearchRunRecord | None:
        return self.research_runs.get(run_id)

    def research_runs_for_household(self, household: HouseholdId) -> tuple[ResearchRunRecord, ...]:
        return tuple(
            sorted(
                (run for run in self.research_runs.values() if run.household_id == household),
                key=lambda run: str(run.run_id),
            )
        )

    def write_enrich_cache(self, row: EnrichCacheRow) -> None:
        """Upsert on ``(household_id, field_name, source)`` — the table's primary key.

        A MISS caches exactly like a hit. "This source has nothing on them" is the answer
        that stops the system buying the same nothing twice (Core logic 2).
        """
        self.enrich_cache[(row.household_id, row.field_name, row.source)] = row

    def read_enrich_cache(
        self, household: HouseholdId, field_name: str, source: str
    ) -> EnrichCacheRow | None:
        """The row, whatever its age — freshness is the caller's judgement (F3.2)."""
        return self.enrich_cache.get((household, field_name, source))

    def record_health_event(
        self,
        *,
        component: str,
        event_type: str,
        source: str,
        error_type: str,
        at: datetime,
    ) -> None:
        """Keep only stable identifiers and the exception class; never the exception text."""
        self.health_events.append(
            {
                "component": component,
                "event_type": event_type,
                "source": source,
                "error_type": error_type,
                "at": at,
            }
        )
        self._record_audit(component, f"{event_type}:{error_type}", f"{component}_health", source)

    def write_territorial_deed(self, record: TerritorialDeedRecord) -> DeedId:
        if str(record.deed_id) in self.vault_tombstones:
            existing = self.territorial_deeds.get(record.deed_id)
            if existing is not None:
                record = record.model_copy(update={"vault_path": existing.vault_path})
        else:
            canonical_path = str(Path(record.vault_path).resolve())
            if canonical_path in self.vault_retention_tombstone_paths:
                if not Path(record.vault_path).is_file():
                    raise RuntimeError(
                        "vault artifact was retention-tombstoned; land a fresh artifact before ingest"
                    )
                self.vault_retention_tombstone_paths.remove(canonical_path)
        self.territorial_deeds[record.deed_id] = record
        self._record_audit("ingest", "upsert", "territorial_deed", record.deed_id)
        return record.deed_id

    def read_territorial_deeds(self, since: datetime | None = None) -> list[TerritorialDeedRecord]:
        rows: Iterable[TerritorialDeedRecord] = self.territorial_deeds.values()
        if since is not None:
            rows = (row for row in rows if row.ingested_at >= since)
        return sorted(rows, key=lambda row: (row.recorded_on or date.min, row.deed_id))

    def update_household_geo(
        self, household: HouseholdId, *, municipality: str, geo_anchors: dict[str, object]
    ) -> None:
        current = self.households[household]
        merged = {**current.geo_anchors, **geo_anchors}
        self.households[household] = current.model_copy(
            update={"municipality": municipality, "geo_anchors": merged}
        )
        self._record_audit("ingest", "update_geo", "household", household)

    def _retention_state(self) -> None:
        if hasattr(self, "_retention_decision_rows"):
            return
        self._retention_decision_rows: list[tuple[str | None, RetentionDecision]] = []
        self._retention_tombstone_rows: dict[
            tuple[RetentionSubjectKind, str], RetentionTombstone
        ] = {}
        self._retention_unavailable_rows: dict[str, EvidenceUnavailable] = {}
        self._retention_backfill_reports: dict[str, RetentionBackfillReport] = {}
        self._retention_lock = RLock()

    def _retention_live_reference_count(
        self, subject_kind: RetentionSubjectKind, subject_id: str
    ) -> int:
        if subject_kind == "raw_hit":
            hit = self.raw_hits.get(subject_id)
            if hit is None:
                return 0
            return sum(str(row.hit_id) == subject_id for row in self.matches.values()) + sum(
                key == hit.dedupe_hash for key in self.fastlane_claims
            )
        if subject_kind == "first_party_record" and subject_id.startswith("territorial_deed:"):
            deed_id = DeedId(subject_id.removeprefix("territorial_deed:"))
            row = self.territorial_deeds.get(deed_id)
            return int(row is not None and row.fact_ref is not None)
        if subject_kind == "vault_artifact" and subject_id.startswith("captured_artifact:"):
            self._source_state()
            receipt_id = subject_id.removeprefix("captured_artifact:")
            artifact = self._captured_artifacts.get(receipt_id)
            if artifact is None:
                return 0
            count = sum(
                row.source_id == artifact.source_id
                and row.key.evidence_scope is artifact.evidence_scope
                and row.key.artifact_checksum == artifact.artifact_checksum
                for row in self._replay_receipts.values()
            )
            count += sum(
                row.source_id == artifact.source_id
                and row.evidence_scope is artifact.evidence_scope
                and row.artifact_checksum == artifact.artifact_checksum
                for row in self._source_checkpoints.values()
            )
            count += sum(
                checksum == artifact.artifact_checksum
                for checksum, _parser_version in self._source_profiles
            )
            replay_ids = {
                row.replay_id
                for row in self._replay_receipts.values()
                if row.source_id == artifact.source_id
                and row.key.evidence_scope is artifact.evidence_scope
                and row.key.artifact_checksum == artifact.artifact_checksum
            }
            count += sum(
                replay_id in replay_ids for replay_id, _ordinal in self._observation_occurrences
            )
            count += sum(row.replay_id in replay_ids for row in self._quarantines.values())
            self._note_state()
            count += sum(
                row.source_id == artifact.source_id
                and row.artifact_checksum == artifact.artifact_checksum
                for row in self._note_import_checkpoints.values()
            )
            count += sum(
                note.source.raw_statement_ref == artifact.vault_path
                for note in self._note_revisions.values()
            )
            self._evidence_state()
            count += sum(
                row.source_url == artifact.vault_path for row in self._evidence_records.values()
            )
            count += sum(
                _deed_is_live(row) and row.vault_path == artifact.vault_path
                for row in self.territorial_deeds.values()
            )
            return count
        return 0

    def _raw_duplicate_basis(self, subject_id: str) -> str | None:
        duplicate = self.raw_hits.get(subject_id)
        if duplicate is None:
            return None
        identity = duplicate.model_dump(exclude={"hit_id", "fetched_at"})
        return next(
            (
                hit_id
                for hit_id, survivor in sorted(self.raw_hits.items())
                if hit_id < subject_id
                and survivor.dedupe_hash == duplicate.dedupe_hash
                and survivor.model_dump(exclude={"hit_id", "fetched_at"}) == identity
            ),
            None,
        )

    def _validate_retention_decision_basis(self, decision: RetentionDecision) -> None:
        exists = (
            decision.subject_id in self.raw_hits
            if decision.subject_kind == "raw_hit"
            else (
                DeedId(decision.subject_id.removeprefix("territorial_deed:"))
                in self.territorial_deeds
                if decision.subject_kind == "first_party_record"
                and decision.subject_id.startswith("territorial_deed:")
                else (
                    decision.subject_id.removeprefix("captured_artifact:")
                    in self._captured_artifacts
                    if decision.subject_kind == "vault_artifact"
                    and decision.subject_id.startswith("captured_artifact:")
                    else False
                )
            )
        )
        if not exists:
            raise ValueError("retention decision subject does not exist")
        if decision.disposal_reason is DisposalReason.exact_duplicate_of and (
            decision.subject_kind != "raw_hit"
            or self._raw_duplicate_basis(decision.subject_id) != decision.disposal_basis_ref
        ):
            raise ValueError(
                "exact-duplicate disposal requires byte/content identity and provenance"
            )

    def append_retention_decisions(
        self, decisions: tuple[RetentionDecision, ...]
    ) -> tuple[RetentionDecision, ...]:
        self._retention_state()
        with self._retention_lock:
            for decision in decisions:
                self._validate_retention_decision_basis(decision)
                if (
                    self._retention_live_reference_count(decision.subject_kind, decision.subject_id)
                    != decision.live_reference_count
                ):
                    raise RuntimeError("retention decision live-reference count is stale")
                if decision not in (row for _operation, row in self._retention_decision_rows):
                    if any(
                        row.subject_kind == decision.subject_kind
                        and row.subject_id == decision.subject_id
                        and row.decided_at == decision.decided_at
                        for _operation, row in self._retention_decision_rows
                    ):
                        raise RuntimeError(
                            "retention decision timestamp already names another decision"
                        )
                    self._retention_decision_rows.append((None, decision))
        return decisions

    def retention_decisions(
        self,
        subject_kind: RetentionSubjectKind | None = None,
        subject_id: str | None = None,
    ) -> tuple[RetentionDecision, ...]:
        self._retention_state()
        return tuple(
            sorted(
                (
                    row
                    for _operation, row in self._retention_decision_rows
                    if (subject_kind is None or row.subject_kind == subject_kind)
                    and (subject_id is None or row.subject_id == subject_id)
                ),
                key=lambda row: (row.subject_kind, row.subject_id, row.decided_at),
            )
        )

    def retention_decision(
        self, subject_kind: RetentionSubjectKind, subject_id: str
    ) -> RetentionDecision | None:
        rows = self.retention_decisions(subject_kind, subject_id)
        return rows[-1] if rows else None

    def append_retention_tombstones(
        self, tombstones: tuple[RetentionTombstone, ...]
    ) -> tuple[RetentionTombstone, ...]:
        self._retention_state()
        stored: list[RetentionTombstone] = []
        with self._retention_lock:
            for tombstone in tombstones:
                if (
                    self.retention_decision(tombstone.subject_kind, tombstone.subject_id)
                    != tombstone.decision
                ):
                    raise RuntimeError("retention tombstone requires the current latest decision")
                if self._retention_live_reference_count(
                    tombstone.subject_kind, tombstone.subject_id
                ):
                    raise RuntimeError("retention tombstone subject gained a live reference")
                key = (tombstone.subject_kind, tombstone.subject_id)
                existing = self._retention_tombstone_rows.get(key)
                if existing is not None and existing != tombstone:
                    raise RuntimeError("retention tombstone subject already has different history")
                self._retention_tombstone_rows[key] = tombstone
                tombstone_ref = (
                    "retention-tombstone:"
                    + hashlib.sha256(tombstone.model_dump_json().encode()).hexdigest()
                )
                self._retention_unavailable_rows[tombstone_ref] = EvidenceUnavailable(
                    subject_kind=tombstone.subject_kind,
                    subject_id=tombstone.subject_id,
                    reason=EvidenceUnavailableReason.tombstoned,
                    tombstone_ref=tombstone_ref,
                )
                stored.append(existing or tombstone)
        return tuple(stored)

    def retention_tombstone(
        self, subject_kind: RetentionSubjectKind, subject_id: str
    ) -> RetentionTombstone | None:
        self._retention_state()
        return self._retention_tombstone_rows.get((subject_kind, subject_id))

    def unavailable_evidence(self) -> tuple[EvidenceUnavailable, ...]:
        self._retention_state()
        return tuple(
            sorted(
                self._retention_unavailable_rows.values(),
                key=lambda row: (
                    row.subject_kind,
                    row.subject_id or "",
                    row.reason.value,
                    row.tombstone_ref or "",
                    row.removal_run_ref or "",
                ),
            )
        )

    def retention_preview(self, *, at: datetime) -> RetentionPreview:
        """Return current classifications while making storage limits explicit.

        The memory fixture has no PostgreSQL relation-size measurement, so it must not
        present zero bytes as a measured deployment value.
        """

        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("retention preview time must be timezone-aware")
        self._retention_state()
        with self._retention_lock:
            return self._retention_preview_locked(at=at)

    def _retention_preview_locked(self, *, at: datetime) -> RetentionPreview:
        self._source_state()
        subjects: list[tuple[RetentionSubjectKind, str]] = [
            ("raw_hit", hit_id) for hit_id in sorted(self.raw_hits)
        ]
        subjects.extend(
            ("first_party_record", f"territorial_deed:{deed_id}")
            for deed_id, deed in sorted(self.territorial_deeds.items())
            if str(deed_id) not in self.vault_tombstones
            and self.retention_tombstone("first_party_record", f"territorial_deed:{deed_id}")
            is None
        )
        subjects.extend(
            ("vault_artifact", f"captured_artifact:{receipt_id}")
            for receipt_id in sorted(self._captured_artifacts)
            if self.retention_tombstone("vault_artifact", f"captured_artifact:{receipt_id}") is None
        )
        decisions: list[RetentionDecision] = []
        unclassified: list[str] = []
        current_counts: dict[str, int] = {}
        ineligible: dict[str, str] = {}
        retained = {artifact_class: 0 for artifact_class in ArtifactClass}
        disposal_eligible = 0
        protected = 0
        candidates = self.retention_candidates(now=at)
        raw_candidates = set(candidates.raw_hit_ids)

        def reference_identity(reference: VaultRetentionReference) -> tuple[object, ...]:
            return (
                reference.owner_kind,
                reference.reference_id,
                reference.subject_kind,
                reference.subject_id,
            )

        active_by_path: dict[Path, list[VaultRetentionReference]] = {}
        eligible_by_path: dict[Path, list[VaultRetentionReference]] = {}
        for reference in candidates.active_vault_references:
            active_by_path.setdefault(Path(reference.path).resolve(), []).append(reference)
        for reference in candidates.vault_references:
            eligible_by_path.setdefault(Path(reference.path).resolve(), []).append(reference)
        eligible_vault_subjects: set[str] = set()
        blocked_vault_subjects: dict[str, int] = {}
        physical_reference_ids: dict[str, set[tuple[object, ...]]] = {}
        for path, active_references in active_by_path.items():
            eligible_references = eligible_by_path.get(path, [])
            active_ids = {reference_identity(reference) for reference in active_references}
            eligible_ids = {reference_identity(reference) for reference in eligible_references}
            subject_ids = {
                f"{reference.subject_kind}:{reference.subject_id}"
                for reference in active_references
                if reference.subject_kind is not None and reference.subject_id is not None
            }
            for reference_key in subject_ids:
                own_ids = {
                    reference_identity(reference)
                    for reference in active_references
                    if f"{reference.subject_kind}:{reference.subject_id}" == reference_key
                }
                physical_reference_ids.setdefault(reference_key, set()).update(active_ids - own_ids)
            if active_ids == eligible_ids:
                eligible_vault_subjects.update(
                    f"{reference.subject_kind}:{reference.subject_id}"
                    for reference in eligible_references
                    if reference.subject_kind is not None and reference.subject_id is not None
                )
                continue
            missing_count = len(active_ids - eligible_ids)
            for reference in active_references:
                if reference.subject_kind is not None and reference.subject_id is not None:
                    blocked_vault_subjects[f"{reference.subject_kind}:{reference.subject_id}"] = (
                        max(1, missing_count)
                    )
        for subject_kind, subject_id in subjects:
            historical = tuple(
                decision
                for decision in self.retention_decisions(subject_kind, subject_id)
                if decision.decided_at <= at
            )
            current_count = self._retention_live_reference_count(subject_kind, subject_id)
            decision = historical[-1] if historical else None
            reference_key = f"{subject_kind}:{subject_id}"
            physical_count = len(physical_reference_ids.get(reference_key, set()))
            if subject_kind == "first_party_record":
                current_count += physical_count
            elif subject_kind == "vault_artifact":
                current_count = max(current_count, physical_count)
            current_counts[reference_key] = current_count
            if decision is not None and decision.disposal_reason is not None:
                if subject_kind == "raw_hit":
                    if current_count:
                        protected += 1
                    elif subject_id not in raw_candidates:
                        ineligible[reference_key] = (
                            "latest decision is not in the current raw-hit candidate set"
                        )
                        retained[decision.artifact_class] += 1
                    elif decision.disposal_reason is DisposalReason.exact_duplicate_of and (
                        self._raw_duplicate_basis(subject_id) != decision.disposal_basis_ref
                        or decision.disposal_basis_ref in raw_candidates
                    ):
                        ineligible[reference_key] = (
                            "exact-duplicate survivor is missing, changed, or also a candidate"
                        )
                        retained[decision.artifact_class] += 1
                    else:
                        disposal_eligible += 1
                elif reference_key in eligible_vault_subjects:
                    current_counts[reference_key] = 0
                    disposal_eligible += 1
                elif reference_key in blocked_vault_subjects:
                    current_counts[reference_key] = blocked_vault_subjects[reference_key]
                    protected += 1
                else:
                    ineligible[reference_key] = (
                        "latest decision has no current fully classified physical reference group"
                    )
                    retained[decision.artifact_class] += 1
            else:
                retained[
                    decision.artifact_class
                    if decision is not None
                    else ArtifactClass.useful_history
                ] += 1
            if decision is None:
                unclassified.append(reference_key)
            else:
                decisions.append(decision)
        return RetentionPreview(
            at=at,
            decisions=tuple(
                sorted(
                    decisions, key=lambda row: (row.subject_kind, row.subject_id, row.decided_at)
                )
            ),
            unclassified_subjects=tuple(sorted(unclassified)),
            current_live_reference_counts=current_counts,
            ineligible_disposal_reasons=ineligible,
            retained_by_class=retained,
            disposal_eligible=disposal_eligible,
            protected_by_live_reference=protected,
            current_bytes_by_class=None,
            growth_90d_bytes_by_class=None,
            projected_bytes_by_class=None,
            captured_source_bytes=None,
            canonical_relation_bytes=None,
            unallocated_relation_bytes=None,
            storage_measurement_detail=(
                "unavailable: the in-memory store has no PostgreSQL relation-size measurement"
            ),
            indefinite_classes=("accepted_evidence", "useful_history"),
            unavailable=self.unavailable_evidence(),
        )

    def _sync_historical_retention_unavailable(self) -> int:
        self._retention_state()
        before = len(self._retention_unavailable_rows)
        for audit in self.audit:
            match = re.fullmatch(r"retention:raw=(\d+),dnt=(\d+)", audit.action)
            if match is None:
                continue
            count = int(match.group(1)) + int(match.group(2))
            if count:
                ref = f"audit:{audit.audit_id}"
                self._retention_unavailable_rows[ref] = EvidenceUnavailable(
                    subject_kind="raw_hit",
                    reason=EvidenceUnavailableReason.expired_under_retired_timer,
                    unavailable_count=count,
                    removal_run_ref=ref,
                )
        for deed_id, deed in self.territorial_deeds.items():
            if str(deed_id) not in self.vault_tombstones or not deed.vault_path.startswith(
                "deleted://"
            ):
                continue
            subject_id = f"territorial_deed:{deed_id}"
            self._retention_unavailable_rows[deed.vault_path] = EvidenceUnavailable(
                subject_kind="vault_artifact",
                subject_id=subject_id,
                reason=EvidenceUnavailableReason.tombstoned,
                tombstone_ref=deed.vault_path,
            )
        return len(self._retention_unavailable_rows) - before

    def backfill_retention_classifications(
        self,
        *,
        operation_key: str,
        decided_at: datetime,
        decided_by: str,
    ) -> RetentionBackfillReport:
        if decided_at.tzinfo is None or decided_at.utcoffset() is None:
            raise ValueError("retention backfill time must be timezone-aware")
        self._retention_state()
        self._source_state()
        with self._retention_lock, self.transaction():
            completed = self._retention_backfill_reports.get(operation_key)
            if completed is not None:
                return completed
            subjects: list[tuple[RetentionSubjectKind, str]] = [
                ("raw_hit", hit_id) for hit_id in sorted(self.raw_hits)
            ]
            live_deeds = [
                deed_id
                for deed_id, deed in sorted(self.territorial_deeds.items())
                if _deed_is_live(deed)
            ]
            subjects.extend(
                ("first_party_record", f"territorial_deed:{deed_id}") for deed_id in live_deeds
            )
            subjects.extend(
                ("vault_artifact", f"captured_artifact:{receipt_id}")
                for receipt_id in sorted(self._captured_artifacts)
            )
            staged = list(self._retention_decision_rows)
            written = 0
            existing = 0
            for subject_kind, subject_id in subjects:
                if any(
                    row.subject_kind == subject_kind and row.subject_id == subject_id
                    for _operation, row in staged
                ):
                    existing += 1
                    continue
                reference_count = self._retention_live_reference_count(subject_kind, subject_id)
                duplicate_basis = (
                    self._raw_duplicate_basis(subject_id)
                    if subject_kind == "raw_hit" and reference_count == 0
                    else None
                )
                staged.append(
                    (
                        operation_key,
                        RetentionDecision(
                            subject_kind=subject_kind,
                            subject_id=subject_id,
                            artifact_class=(
                                ArtifactClass.duplicate
                                if duplicate_basis is not None
                                else ArtifactClass.useful_history
                            ),
                            disposal_reason=(
                                DisposalReason.exact_duplicate_of
                                if duplicate_basis is not None
                                else None
                            ),
                            disposal_basis_ref=duplicate_basis,
                            live_reference_count=reference_count,
                            decided_at=decided_at,
                            decided_by=decided_by,
                        ),
                    )
                )
                written += 1
            self._retention_decision_rows = staged
            unavailable_written = self._sync_historical_retention_unavailable()
            report = RetentionBackfillReport(
                operation_key=operation_key,
                completed_at=decided_at,
                raw_hits_seen=len(self.raw_hits),
                vault_references_seen=len(live_deeds),
                captured_artifacts_seen=len(self._captured_artifacts),
                decisions_written=written,
                decisions_already_present=existing,
                unavailable_written=unavailable_written,
            )
            self._retention_backfill_reports[operation_key] = report
            return report

    def _vault_active_references(self) -> tuple[VaultRetentionReference, ...]:
        self._source_state()
        self._note_state()
        self._evidence_state()
        references = [
            VaultRetentionReference(
                reference_id=str(row.deed_id),
                path=row.vault_path,
                owner_kind="territorial_deed",
                subject_kind="first_party_record",
                subject_id=f"territorial_deed:{row.deed_id}",
            )
            for row in self.territorial_deeds.values()
            if str(row.deed_id) not in self.vault_tombstones
        ]
        references.extend(
            VaultRetentionReference(
                reference_id=note.note_id,
                path=note.source.raw_statement_ref,
                owner_kind="attributed_note",
            )
            for note in self._note_revisions.values()
            if Path(note.source.raw_statement_ref).is_absolute()
        )
        references.extend(
            VaultRetentionReference(
                reference_id=str(evidence.record_id),
                path=evidence.source_url,
                owner_kind="research_evidence",
            )
            for evidence in self._evidence_records.values()
            if Path(evidence.source_url).is_absolute()
        )
        for receipt_id, artifact in self._captured_artifacts.items():
            subject_id = f"captured_artifact:{receipt_id}"
            if self.retention_tombstone("vault_artifact", subject_id) is None:
                references.append(
                    VaultRetentionReference(
                        reference_id=receipt_id,
                        path=artifact.vault_path,
                        owner_kind="captured_artifact",
                        subject_kind="vault_artifact",
                        subject_id=subject_id,
                    )
                )
            for replay in self._replay_receipts.values():
                if (
                    replay.source_id == artifact.source_id
                    and replay.key.evidence_scope is artifact.evidence_scope
                    and replay.key.artifact_checksum == artifact.artifact_checksum
                ):
                    references.append(
                        VaultRetentionReference(
                            reference_id=replay.replay_id,
                            path=artifact.vault_path,
                            owner_kind="source_replay",
                        )
                    )
            for checkpoint in self._source_checkpoints.values():
                if (
                    checkpoint.source_id == artifact.source_id
                    and checkpoint.evidence_scope is artifact.evidence_scope
                    and checkpoint.artifact_checksum == artifact.artifact_checksum
                ):
                    references.append(
                        VaultRetentionReference(
                            reference_id=(
                                f"{checkpoint.source_id}:{checkpoint.evidence_scope.value}:"
                                f"{checkpoint.generation}"
                            ),
                            path=artifact.vault_path,
                            owner_kind="source_checkpoint",
                        )
                    )
            for checksum, parser_version in self._source_profiles:
                if checksum == artifact.artifact_checksum:
                    references.append(
                        VaultRetentionReference(
                            reference_id=f"{checksum}:{parser_version}",
                            path=artifact.vault_path,
                            owner_kind="source_profile",
                        )
                    )
            matching_replay_ids = {
                replay.replay_id
                for replay in self._replay_receipts.values()
                if replay.source_id == artifact.source_id
                and replay.key.evidence_scope is artifact.evidence_scope
                and replay.key.artifact_checksum == artifact.artifact_checksum
            }
            for replay_id, ordinal in self._observation_occurrences:
                if replay_id in matching_replay_ids:
                    references.append(
                        VaultRetentionReference(
                            reference_id=f"{replay_id}:{ordinal}",
                            path=artifact.vault_path,
                            owner_kind="source_observation_occurrence",
                        )
                    )
            for replay_id, ordinal in self._quarantines:
                if replay_id in matching_replay_ids:
                    references.append(
                        VaultRetentionReference(
                            reference_id=f"{replay_id}:{ordinal}",
                            path=artifact.vault_path,
                            owner_kind="source_quarantine",
                        )
                    )
            for checkpoint in self._note_import_checkpoints.values():
                if (
                    checkpoint.source_id == artifact.source_id
                    and checkpoint.artifact_checksum == artifact.artifact_checksum
                ):
                    references.append(
                        VaultRetentionReference(
                            reference_id=(
                                f"{checkpoint.source_id}:{checkpoint.namespace}:"
                                f"{checkpoint.generation}"
                            ),
                            path=artifact.vault_path,
                            owner_kind="note_import_checkpoint",
                        )
                    )
        return tuple(
            sorted(
                references,
                key=lambda row: (str(Path(row.path).resolve()), row.owner_kind, row.reference_id),
            )
        )

    def retention_candidates(self, *, now: datetime) -> RetentionCandidates:
        """Plan only explicitly authorized disposal.

        S7 owns persisted decision reads. Until then age, matching state, and legacy
        category metadata do not make ordinary history eligible.
        """

        _ = now
        active_references = self._vault_active_references()
        eligible_references = tuple(
            reference
            for reference in active_references
            if (
                (
                    decision := self.retention_decision(
                        reference.subject_kind or "first_party_record",
                        reference.subject_id or "",
                    )
                )
                is not None
                and decision.disposal_reason is not None
                and self._retention_live_reference_count(
                    reference.subject_kind or "first_party_record", reference.subject_id or ""
                )
                == 0
            )
            if reference.subject_kind is not None
        )
        raw_hit_ids = tuple(
            hit_id
            for hit_id in sorted(self.raw_hits)
            if (
                (decision := self.retention_decision("raw_hit", hit_id)) is not None
                and decision.disposal_reason is not None
                and self._retention_live_reference_count("raw_hit", hit_id) == 0
            )
        )
        return RetentionCandidates(
            raw_hits=len(raw_hit_ids),
            dnt_hits=0,
            vault_references=eligible_references,
            active_vault_references=active_references,
            raw_hit_ids=raw_hit_ids,
        )

    def apply_expired_raw_hits(
        self, *, now: datetime, expected_subject_ids: tuple[str, ...] | None = None
    ) -> tuple[int, int]:
        with self._retention_lock, self.transaction():
            current = self.retention_candidates(now=now).raw_hit_ids
            expected = current if expected_subject_ids is None else expected_subject_ids
            if current != expected:
                raise RuntimeError("retention raw-hit candidate set changed during apply")
            for hit_id in current:
                decision = self.retention_decision("raw_hit", hit_id)
                if decision is None or decision.disposal_reason is None:
                    raise RuntimeError("raw-hit disposal lost its latest decision")
                if self._retention_live_reference_count("raw_hit", hit_id):
                    raise RuntimeError("raw-hit disposal gained a live reference")
                if decision.disposal_reason is DisposalReason.exact_duplicate_of and (
                    decision.disposal_basis_ref in current
                    or self._raw_duplicate_basis(hit_id) != decision.disposal_basis_ref
                ):
                    raise RuntimeError(
                        "exact-duplicate disposal lost its retained identical survivor"
                    )
                del self.raw_hits[hit_id]
                self.append_retention_tombstones(
                    (
                        RetentionTombstone(
                            subject_kind="raw_hit",
                            subject_id=hit_id,
                            tombstoned_at=now,
                            decision=decision,
                        ),
                    )
                )
            self._record_audit(
                "store",
                f"retention:v2:classified:raw={len(current)},dnt=0",
                "retention",
                "raw_hit",
            )
            return len(current), 0

    def tombstone_vault_references(
        self,
        references: Sequence[VaultRetentionReference],
        *,
        active_references: Sequence[VaultRetentionReference],
        now: datetime,
    ) -> None:
        self._retention_state()
        with self._retention_lock, self.transaction():
            self._tombstone_vault_references_locked(
                references, active_references=active_references, now=now
            )

    def _tombstone_vault_references_locked(
        self,
        references: Sequence[VaultRetentionReference],
        *,
        active_references: Sequence[VaultRetentionReference],
        now: datetime,
    ) -> None:
        """Atomically tombstone one unchanged, fully-eligible physical artifact group."""

        if not references or not active_references:
            raise ValueError("a vault tombstone requires at least one provenance reference")
        target_paths = {Path(reference.path).resolve() for reference in active_references}
        if len(target_paths) != 1:
            raise ValueError("a vault tombstone must name one physical artifact")

        def identity(reference: VaultRetentionReference) -> tuple[object, ...]:
            return (
                reference.owner_kind,
                reference.reference_id,
                reference.path,
                reference.subject_kind,
                reference.subject_id,
            )

        expected = {identity(reference) for reference in active_references}
        requested = {identity(reference) for reference in references}
        if requested != expected:
            raise RuntimeError(
                "vault provenance is not fully retention-eligible; refusing to tombstone"
            )
        target_path = next(iter(target_paths))
        current = {
            identity(reference)
            for reference in self._vault_active_references()
            if Path(reference.path).resolve() == target_path
        }
        if current != expected:
            raise RuntimeError(
                "vault provenance changed while retention was running; refusing to tombstone"
            )
        rows = []
        tombstones: list[RetentionTombstone] = []
        for reference in references:
            if reference.subject_kind is None or reference.subject_id is None:
                raise RuntimeError("vault disposal cannot tombstone an unclassified owner")
            decision = self.retention_decision(reference.subject_kind, reference.subject_id)
            if decision is None or decision.disposal_reason is None:
                raise RuntimeError("vault disposal lost its latest decision")
            tombstones.append(
                RetentionTombstone(
                    subject_kind=reference.subject_kind,
                    subject_id=reference.subject_id,
                    tombstoned_at=now,
                    decision=decision,
                )
            )
            if reference.owner_kind != "territorial_deed":
                continue
            row = self.territorial_deeds.get(DeedId(reference.reference_id))
            if (
                row is None
                or row.vault_path != reference.path
                or reference.reference_id in self.vault_tombstones
            ):
                raise RuntimeError(
                    "vault provenance changed while retention was running; refusing to tombstone"
                )
            rows.append((reference, row))
        for reference, row in rows:
            self.vault_tombstones[reference.reference_id] = now
            self.territorial_deeds[DeedId(reference.reference_id)] = row.model_copy(
                update={
                    "vault_path": f"deleted://retention/territorial_deed/{reference.reference_id}"
                }
            )
            self._record_audit(
                "store", "retention:tombstone", "territorial_deed", reference.reference_id
            )
        self.append_retention_tombstones(tuple(tombstones))
        self.vault_retention_tombstone_paths.add(str(target_path))

    def tombstone_vault_reference(
        self, reference: VaultRetentionReference, *, now: datetime
    ) -> None:
        """Compatibility wrapper for one provenance row."""

        self.tombstone_vault_references((reference,), active_references=(reference,), now=now)

    def tombstone_unreferenced_vault_path(self, path: str | Path, *, now: datetime) -> None:
        """Mirror the real store's late-reference guard for an unreferenced artifact."""

        target_path = Path(path).resolve()
        if any(
            str(row.deed_id) not in self.vault_tombstones
            and Path(row.vault_path).resolve() == target_path
            for row in self.territorial_deeds.values()
        ):
            raise RuntimeError(
                "vault provenance changed while retention was running; refusing to delete"
            )
        self.vault_retention_tombstone_paths.add(str(target_path))
        self._record_audit(
            "store", "retention:tombstone_unreferenced", "vault_artifact", "unreferenced"
        )

    def record_retention_run(self, report: RetentionReport) -> None:
        self.retention_runs.append(report)
        self._record_audit("store", f"retention:{report.summary()}", "retention", "latest")

    def record_route_evidence(self, evidence: list[PersistedRouteEvidence]) -> None:
        for row in evidence:
            key = (
                _entity_identity(row.entity_name),
                row.route,
                row.address_join_key,
                row.origin_kind,
                row.origin_ref,
            )
            self.route_evidence[key] = row
            self._record_audit(
                "enrichment", "record_route_evidence", "entity_route_evidence", row.origin_ref
            )

    def route_evidence_for(self, entity_name: str, route: str) -> list[PersistedRouteEvidence]:
        identity = _entity_identity(entity_name)
        return [
            row
            for key, row in sorted(self.route_evidence.items())
            if key[0] == identity and key[1] == route
        ]

    def park_ambiguous(self, household: HouseholdId, run_id: RunId) -> None:
        """AMBIGUOUS parks; NOT_FOUND deliberately does not (F3.12)."""
        self.research_flags[household] = ResearchFlags(
            research_blocked_ambiguous=True, last_run_id=run_id
        )

    def apply_research_outcome(self, run: ResearchRunRecord) -> None:
        """The one place the AMBIGUOUS / NOT_FOUND split is expressed in the fake, so other
        agents can assert against it before ``research`` exists."""
        if run.household_id is None:
            return
        flags = self.research_flags.get(run.household_id, ResearchFlags())
        update: dict[str, Any] = {"last_run_id": run.run_id}
        if run.identity_status is IdentityStatus.AMBIGUOUS:
            update["research_blocked_ambiguous"] = True
        if run.outcome in {run.outcome.refused, run.outcome.exhausted}:
            update["research_exhausted"] = True
        self.research_flags[run.household_id] = flags.model_copy(update=update)

    def set_research_flags(self, household: HouseholdId, flags: ResearchFlags) -> None:
        self.research_flags[household] = flags

    # -- the LLM call log (issue #597 S3): the fake half of the attributed read ----------

    def _call_log_state(self) -> None:
        if hasattr(self, "call_log_rows"):
            return
        self.call_log_rows: list[CallLogEntry] = []

    def record_call(self, entry: CallLogEntry) -> None:
        """One row per provider call, in write order.

        The Postgres store has carried this since Architecture B.3; the fake did not, so a
        component wanting to read attributed spend without a database had nothing to read.
        The rows are held as written — no cost is recomputed, reconciled or summed here.
        """
        self._call_log_state()
        self.call_log_rows.append(entry.model_copy(deep=True))

    def call_log_rows_for(
        self,
        *,
        research_run_ids: Sequence[RunId] = (),
        render_ids: Sequence[RenderId] = (),
    ) -> tuple[CallLogEntry, ...]:
        """Rows attributed to any named research run or any named render, in write order."""
        self._call_log_state()
        wanted_runs = set(research_run_ids)
        wanted_renders = set(render_ids)
        if not wanted_runs and not wanted_renders:
            return ()
        return tuple(
            row.model_copy(deep=True)
            for row in self.call_log_rows
            if (row.research_run_id is not None and row.research_run_id in wanted_runs)
            or (row.render_id is not None and row.render_id in wanted_renders)
        )
