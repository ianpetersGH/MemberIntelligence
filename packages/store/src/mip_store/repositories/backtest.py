"""PostgreSQL repository for the Phase 8.4 backtest engine.

Reads are plain SQL; every state transition on the run lease goes through the guarded
functions the baseline installs, so a caller without backtest write authority is refused by
name rather than by a bare permission error.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from mip_contracts.backtest import (
    AsOfSnapshotManifest,
    BacktestCohortSpec,
    BacktestLabelExclusion,
    BacktestLabelRecord,
    BacktestRunReceipt,
    BacktestVariantResult,
    CandidateModelVersion,
)

if TYPE_CHECKING:
    from ._base import _PostgresBase
else:
    _PostgresBase = object


def _model(model: type[Any], document: dict[str, Any]) -> Any:
    return model.model_validate_json(json.dumps(document, default=str))


class BacktestRepo(_PostgresBase):
    def _execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self._conn.execute(sql, params)

    # -- Cohort, labels, snapshot manifest ----------------------------------------------

    def put_backtest_cohort(self, spec: BacktestCohortSpec) -> BacktestCohortSpec:
        self._execute(
            """INSERT INTO backtest_cohort_spec(cohort_id,evidence_scope,origin_class,
                   cutoff_at,label_window_start,label_window_end,content_checksum,spec_json)
               VALUES(%s,%s::evidence_scope,%s::first_party_origin_class,%s,%s,%s,%s,%s)
               ON CONFLICT (cohort_id) DO NOTHING""",
            (
                spec.cohort_id,
                spec.evidence_scope.value,
                spec.origin_class.value,
                spec.cutoff_at,
                spec.label_window_start,
                spec.label_window_end,
                spec.content_checksum,
                Jsonb(spec.model_dump(mode="json")),
            ),
        )
        return spec

    def backtest_cohort(self, cohort_id: str) -> BacktestCohortSpec | None:
        row = self._fetchone(
            "SELECT spec_json FROM backtest_cohort_spec WHERE cohort_id=%s", (cohort_id,)
        )
        return _model(BacktestCohortSpec, row["spec_json"]) if row else None

    def put_backtest_labels(
        self,
        cohort_id: str,
        records: tuple[BacktestLabelRecord, ...],
        exclusions: tuple[BacktestLabelExclusion, ...],
    ) -> None:
        for record in records:
            if record.cohort_id != cohort_id:
                raise ValueError("label record belongs to another cohort")
            self._execute(
                """INSERT INTO backtest_label_record(cohort_id,household_ref,label_source_ref,
                       subject_node_id,label_class,label_time,completeness_ref,record_json)
                   VALUES(%s,%s,%s,%s,%s::backtest_label_class,%s,%s,%s)
                   ON CONFLICT (cohort_id,household_ref,label_source_ref) DO NOTHING""",
                (
                    record.cohort_id,
                    record.household_ref,
                    record.label_source_ref,
                    record.subject_node_id,
                    record.label_class.value,
                    record.label_time,
                    record.completeness_ref,
                    Jsonb(record.model_dump(mode="json")),
                ),
            )
        for exclusion in exclusions:
            if exclusion.cohort_id != cohort_id:
                raise ValueError("label exclusion belongs to another cohort")
            self._execute(
                """INSERT INTO backtest_label_exclusion(cohort_id,subject_ref,reason,detail,
                       exclusion_json)
                   VALUES(%s,%s,%s::backtest_label_exclusion_reason,%s,%s)
                   ON CONFLICT (cohort_id,subject_ref,reason,detail) DO NOTHING""",
                (
                    exclusion.cohort_id,
                    exclusion.subject_ref,
                    exclusion.reason.value,
                    exclusion.detail,
                    Jsonb(exclusion.model_dump(mode="json")),
                ),
            )

    def backtest_labels(self, cohort_id: str) -> tuple[BacktestLabelRecord, ...]:
        rows = self._fetchall(
            """SELECT record_json FROM backtest_label_record WHERE cohort_id=%s
                ORDER BY household_ref,label_source_ref""",
            (cohort_id,),
        )
        return tuple(_model(BacktestLabelRecord, row["record_json"]) for row in rows)

    def backtest_label_exclusions(self, cohort_id: str) -> tuple[BacktestLabelExclusion, ...]:
        rows = self._fetchall(
            """SELECT exclusion_json FROM backtest_label_exclusion WHERE cohort_id=%s
                ORDER BY reason,subject_ref,detail""",
            (cohort_id,),
        )
        return tuple(_model(BacktestLabelExclusion, row["exclusion_json"]) for row in rows)

    def put_backtest_snapshot_manifest(
        self, manifest: AsOfSnapshotManifest
    ) -> AsOfSnapshotManifest:
        self._execute(
            """INSERT INTO backtest_snapshot_manifest(content_checksum,cohort_id,cutoff_at,
                   manifest_json)
               VALUES(%s,%s,%s,%s) ON CONFLICT (content_checksum) DO NOTHING""",
            (
                manifest.content_checksum,
                manifest.cohort_id,
                manifest.cutoff_at,
                Jsonb(manifest.model_dump(mode="json")),
            ),
        )
        return manifest

    def backtest_snapshot_manifest(self, checksum: str) -> AsOfSnapshotManifest | None:
        row = self._fetchone(
            "SELECT manifest_json FROM backtest_snapshot_manifest WHERE content_checksum=%s",
            (checksum,),
        )
        return _model(AsOfSnapshotManifest, row["manifest_json"]) if row else None

    # -- Run lease ----------------------------------------------------------------------

    def claim_backtest_run(self, receipt: BacktestRunReceipt) -> BacktestRunReceipt | None:
        if receipt.claim_token is None:
            raise ValueError("a backtest run claim needs a claim token")
        row = self._fetchone(
            "SELECT backtest_claim_run(%s,%s) AS document",
            (Jsonb(receipt.model_dump(mode="json")), receipt.claim_token),
        )
        assert row is not None
        stored = _model(BacktestRunReceipt, row["document"])
        if stored.state.value == "running" and stored.claim_token != receipt.claim_token:
            return None
        return stored

    def backtest_run(self, run_id: str) -> BacktestRunReceipt | None:
        row = self._fetchone("SELECT receipt_json FROM backtest_run WHERE run_id=%s", (run_id,))
        return _model(BacktestRunReceipt, row["receipt_json"]) if row else None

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
        row = self._fetchone(
            "SELECT backtest_complete_run(%s,%s,%s,%s,%s,%s) AS document",
            (
                run_id,
                claim_token,
                Jsonb([result.model_dump(mode="json") for result in results]),
                household_count,
                label_count,
                exclusion_count,
            ),
        )
        assert row is not None
        return _model(BacktestRunReceipt, row["document"])

    def fail_backtest_run(self, run_id: str, claim_token: str, reason: str) -> BacktestRunReceipt:
        row = self._fetchone(
            "SELECT backtest_fail_run(%s,%s,%s) AS document", (run_id, claim_token, reason)
        )
        assert row is not None
        return _model(BacktestRunReceipt, row["document"])

    def backtest_results(self, run_id: str) -> tuple[BacktestVariantResult, ...]:
        rows = self._fetchall(
            "SELECT result_json FROM backtest_variant_result WHERE run_id=%s ORDER BY variant",
            (run_id,),
        )
        return tuple(_model(BacktestVariantResult, row["result_json"]) for row in rows)

    # -- Candidate model versions --------------------------------------------------------

    def put_candidate_model_version(
        self, candidate: CandidateModelVersion
    ) -> CandidateModelVersion:
        self._execute(
            """INSERT INTO backtest_candidate_model_version(candidate_version_id,run_id,
                   cohort_id,variant,content_checksum,candidate_json)
               VALUES(%s,%s,%s,%s::backtest_variant,%s,%s)
               ON CONFLICT (candidate_version_id) DO NOTHING""",
            (
                candidate.candidate_version_id,
                candidate.run_id,
                candidate.cohort_id,
                candidate.variant.value,
                candidate.content_checksum,
                Jsonb(candidate.model_dump(mode="json")),
            ),
        )
        return candidate

    def candidate_model_version(self, version_id: str) -> CandidateModelVersion | None:
        row = self._fetchone(
            """SELECT candidate_json FROM backtest_candidate_model_version
                WHERE candidate_version_id=%s""",
            (version_id,),
        )
        return _model(CandidateModelVersion, row["candidate_json"]) if row else None

    def candidate_model_versions_for_run(self, run_id: str) -> tuple[CandidateModelVersion, ...]:
        rows = self._fetchall(
            """SELECT candidate_json FROM backtest_candidate_model_version WHERE run_id=%s
                ORDER BY candidate_version_id""",
            (run_id,),
        )
        return tuple(_model(CandidateModelVersion, row["candidate_json"]) for row in rows)


__all__ = ["BacktestRepo"]
