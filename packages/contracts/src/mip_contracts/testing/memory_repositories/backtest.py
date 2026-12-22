"""In-memory Phase 8.4 backtest repository.

Every rule the PostgreSQL migration enforces with a constraint or trigger exists here as a
typed pre-check, so both stores can be held to one conformance suite: append-only history,
run-identity leases, no duplicate result rows on re-entry, and structurally unpromotable
candidate model versions.
"""

from __future__ import annotations

from datetime import UTC, datetime
from threading import RLock
from typing import TYPE_CHECKING

from mip_contracts.backtest import (
    AsOfSnapshotManifest,
    BacktestCohortSpec,
    BacktestLabelExclusion,
    BacktestLabelRecord,
    BacktestRunReceipt,
    BacktestRunState,
    BacktestVariantResult,
    CandidateModelVersion,
)

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


class BacktestRepo(_InMemoryBase):
    def _backtest_state(self) -> None:
        if hasattr(self, "_backtest_cohorts"):
            return
        self._backtest_cohorts: dict[str, BacktestCohortSpec] = {}
        self._backtest_label_records: dict[str, tuple[BacktestLabelRecord, ...]] = {}
        self._backtest_label_exclusions: dict[str, tuple[BacktestLabelExclusion, ...]] = {}
        self._backtest_manifests: dict[str, AsOfSnapshotManifest] = {}
        self._backtest_runs: dict[str, BacktestRunReceipt] = {}
        self._backtest_variant_results: dict[str, dict[str, BacktestVariantResult]] = {}
        self._backtest_candidates: dict[str, CandidateModelVersion] = {}
        self._backtest_lock = RLock()

    # -- Cohort, labels, snapshot manifest ----------------------------------------------

    def put_backtest_cohort(self, spec: BacktestCohortSpec) -> BacktestCohortSpec:
        self._backtest_state()
        with self._backtest_lock:
            old = self._backtest_cohorts.get(spec.cohort_id)
            if old is not None and old != spec:
                raise ValueError("backtest cohort specifications are immutable")
            self._backtest_cohorts[spec.cohort_id] = spec
            return spec

    def backtest_cohort(self, cohort_id: str) -> BacktestCohortSpec | None:
        self._backtest_state()
        return self._backtest_cohorts.get(cohort_id)

    def put_backtest_labels(
        self,
        cohort_id: str,
        records: tuple[BacktestLabelRecord, ...],
        exclusions: tuple[BacktestLabelExclusion, ...],
    ) -> None:
        self._backtest_state()
        with self._backtest_lock:
            if cohort_id not in self._backtest_cohorts:
                raise ValueError("labels require a persisted cohort specification")
            for row in records:
                if row.cohort_id != cohort_id:
                    raise ValueError("label record belongs to another cohort")
            for row in exclusions:
                if row.cohort_id != cohort_id:
                    raise ValueError("label exclusion belongs to another cohort")
            old_records = self._backtest_label_records.get(cohort_id)
            old_exclusions = self._backtest_label_exclusions.get(cohort_id)
            if old_records is not None and old_records != records:
                raise ValueError("backtest label history is append-only")
            if old_exclusions is not None and old_exclusions != exclusions:
                raise ValueError("backtest label exclusion history is append-only")
            self._backtest_label_records[cohort_id] = records
            self._backtest_label_exclusions[cohort_id] = exclusions

    def backtest_labels(self, cohort_id: str) -> tuple[BacktestLabelRecord, ...]:
        self._backtest_state()
        return self._backtest_label_records.get(cohort_id, ())

    def backtest_label_exclusions(self, cohort_id: str) -> tuple[BacktestLabelExclusion, ...]:
        self._backtest_state()
        return self._backtest_label_exclusions.get(cohort_id, ())

    def put_backtest_snapshot_manifest(
        self, manifest: AsOfSnapshotManifest
    ) -> AsOfSnapshotManifest:
        self._backtest_state()
        with self._backtest_lock:
            old = self._backtest_manifests.get(manifest.content_checksum)
            if old is not None and old != manifest:
                raise ValueError("snapshot manifest checksum collision")
            self._backtest_manifests[manifest.content_checksum] = manifest
            return manifest

    def backtest_snapshot_manifest(self, checksum: str) -> AsOfSnapshotManifest | None:
        self._backtest_state()
        return self._backtest_manifests.get(checksum)

    # -- Run lease ----------------------------------------------------------------------

    def claim_backtest_run(self, receipt: BacktestRunReceipt) -> BacktestRunReceipt | None:
        self._backtest_state()
        with self._backtest_lock:
            old = self._backtest_runs.get(receipt.run_id)
            if old is None:
                self._backtest_runs[receipt.run_id] = receipt
                return receipt
            if old.key != receipt.key:
                raise ValueError("backtest run ID collision")
            if old.state is BacktestRunState.complete:
                return old
            now = datetime.now(tz=UTC)
            if (
                old.state is BacktestRunState.running
                and old.lease_expires_at is not None
                and old.lease_expires_at > now
            ):
                if old.claim_token == receipt.claim_token:
                    return old
                return None
            recovered = old.model_copy(
                update={
                    "state": BacktestRunState.running,
                    "claim_token": receipt.claim_token,
                    "attempt": old.attempt + 1,
                    "lease_expires_at": receipt.lease_expires_at,
                    "completed_at": None,
                    "failure_reason": "",
                }
            )
            self._backtest_runs[receipt.run_id] = recovered
            return recovered

    def backtest_run(self, run_id: str) -> BacktestRunReceipt | None:
        self._backtest_state()
        return self._backtest_runs.get(run_id)

    def complete_backtest_run(
        self,
        run_id: str,
        claim_token: str,
        results: tuple[BacktestVariantResult, ...],
        *,
        household_count: int,
        label_count: int,
        exclusion_count: int,
    ) -> BacktestRunReceipt:
        self._backtest_state()
        with self._backtest_lock:
            receipt = self._backtest_runs.get(run_id)
            if (
                receipt is None
                or receipt.state is not BacktestRunState.running
                or receipt.claim_token != claim_token
            ):
                raise ValueError("unknown or unclaimed backtest run")
            stored = self._backtest_variant_results.setdefault(run_id, {})
            for result in results:
                if result.run_id != run_id:
                    raise ValueError("variant result belongs to another run")
                old = stored.get(result.variant.value)
                if old is not None and old != result:
                    raise ValueError("backtest variant results are append-only")
            if {row.variant for row in results} != set(receipt.key.variants):
                raise ValueError("a completed backtest persists exactly its requested variants")
            # Re-entry after a crash resumes the lease and never duplicates result rows.
            stored.update({result.variant.value: result for result in results})
            completed = receipt.model_copy(
                update={
                    "state": BacktestRunState.complete,
                    "claim_token": None,
                    "lease_expires_at": None,
                    "completed_at": datetime.now(tz=UTC),
                    "household_count": household_count,
                    "label_count": label_count,
                    "exclusion_count": exclusion_count,
                    "variant_count": len(stored),
                }
            )
            self._backtest_runs[run_id] = completed
            return completed

    def fail_backtest_run(self, run_id: str, claim_token: str, reason: str) -> BacktestRunReceipt:
        self._backtest_state()
        with self._backtest_lock:
            receipt = self._backtest_runs.get(run_id)
            if (
                receipt is None
                or receipt.state is not BacktestRunState.running
                or receipt.claim_token != claim_token
            ):
                raise ValueError("unknown or unclaimed backtest run")
            failed = receipt.model_copy(
                update={
                    "state": BacktestRunState.failed,
                    "claim_token": None,
                    "lease_expires_at": None,
                    "failure_reason": reason or "unspecified",
                }
            )
            self._backtest_runs[run_id] = failed
            return failed

    def backtest_results(self, run_id: str) -> tuple[BacktestVariantResult, ...]:
        self._backtest_state()
        stored = self._backtest_variant_results.get(run_id, {})
        return tuple(stored[key] for key in sorted(stored))

    # -- Candidate model versions --------------------------------------------------------

    def put_candidate_model_version(
        self, candidate: CandidateModelVersion
    ) -> CandidateModelVersion:
        self._backtest_state()
        with self._backtest_lock:
            run = self._backtest_runs.get(candidate.run_id)
            if run is None or run.state is not BacktestRunState.complete:
                raise ValueError("a candidate model version requires a completed backtest run")
            old = self._backtest_candidates.get(candidate.candidate_version_id)
            if old is not None and old != candidate:
                raise ValueError("candidate model version checksum collision")
            self._backtest_candidates[candidate.candidate_version_id] = candidate
            return candidate

    def candidate_model_version(self, version_id: str) -> CandidateModelVersion | None:
        self._backtest_state()
        return self._backtest_candidates.get(version_id)

    def candidate_model_versions_for_run(self, run_id: str) -> tuple[CandidateModelVersion, ...]:
        self._backtest_state()
        return tuple(
            sorted(
                (row for row in self._backtest_candidates.values() if row.run_id == run_id),
                key=lambda row: row.candidate_version_id,
            )
        )


__all__ = ["BacktestRepo"]
