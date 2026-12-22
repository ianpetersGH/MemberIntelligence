# ruff: noqa: F401, F403, F405, F811
"""Evaluation execution and history repository."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, cast

from mip_contracts.evidence import EvidenceRecord
from mip_contracts.ids import ProfileId
from mip_contracts.person_profile import SlotRef

from ._base import *  # noqa: F401,F403

if TYPE_CHECKING:
    from ..postgres import PostgresStore
    from ._base import _PostgresBase
else:
    _PostgresBase = object


class EvaluationRepo(_PostgresBase):
    if TYPE_CHECKING:

        def candidate_admission_allowed(self, effect_id: str) -> bool: ...

    """Mechanical EvaluationRepo mixin; state and transaction ownership remain on the facade."""

    def create_subject(self, subject: EvaluationSubject) -> EvaluationSubjectId:
        with self._write("workbench"):
            self._conn.execute(
                """INSERT INTO evaluation_subject (subject_id, display_name, created_at, archived_at)
                   VALUES (%s,%s,COALESCE(%s,now()),%s)""",
                (subject.subject_id, subject.display_name, subject.created_at, subject.archived_at),
            )
        return subject.subject_id

    def append_seed_revision(self, revision: SeedRevision) -> SeedRevisionId:
        """Append only. The database trigger is the bypass-resistant half of immutability."""
        if revision.research_seed_json != canonical_research_seed_json(revision.research_seed):
            raise ValueError("research_seed_json must match canonical research seed")
        if revision.content_hash != seed_revision_content_hash(
            identity=revision.identity,
            assertions=revision.assertions,
            research_seed=revision.research_seed,
            candidate_effect_id=revision.candidate_effect_id,
        ):
            raise ValueError("seed revision content hash does not match canonical content")
        with self._write("workbench"):
            if revision.candidate_effect_id is not None and not self.candidate_admission_allowed(
                revision.candidate_effect_id
            ):
                raise ValueError("canonical candidate admission is not currently spendable")
            previous = self._fetchone(
                "SELECT COALESCE(MAX(version), 0) AS version FROM evaluation_seed_revision "
                "WHERE subject_id = %s",
                (revision.subject_id,),
            )
            assert previous is not None
            if revision.version != int(previous["version"]) + 1:
                raise ValueError("seed revision version must append exactly one")
            if revision.version > 1:
                predecessor = self._fetchone(
                    "SELECT revision_id FROM evaluation_seed_revision WHERE subject_id=%s AND version=%s",
                    (revision.subject_id, revision.version - 1),
                )
                if (
                    predecessor is None
                    or revision.supersedes_seed_revision_id != predecessor["revision_id"]
                ):
                    raise ValueError("a revised seed must link to the prior immutable revision")
            self._conn.execute(
                """INSERT INTO evaluation_seed_revision
                   (revision_id,subject_id,version,identity,assertions,research_seed,research_seed_json,
                    content_hash,candidate_effect_id,supersedes_seed_revision_id,created_at,created_by)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s,now()),%s)""",
                (
                    revision.revision_id,
                    revision.subject_id,
                    revision.version,
                    Jsonb(revision.identity.model_dump(mode="json")),
                    Jsonb([item.model_dump(mode="json") for item in revision.assertions]),
                    Jsonb(revision.research_seed.__dict__),
                    revision.research_seed_json,
                    revision.content_hash,
                    revision.candidate_effect_id,
                    revision.supersedes_seed_revision_id,
                    revision.created_at,
                    revision.created_by,
                ),
            )
        return revision.revision_id

    def seed_revision(self, revision: SeedRevisionId) -> SeedRevision | None:
        row = self._fetchone(
            "SELECT * FROM evaluation_seed_revision WHERE revision_id = %s", (revision,)
        )
        if row is None:
            return None
        return SeedRevision.model_validate(
            {
                "revision_id": row["revision_id"],
                "subject_id": row["subject_id"],
                "version": row["version"],
                "identity": row["identity"],
                "assertions": row["assertions"],
                "research_seed": row["research_seed"],
                "research_seed_json": row["research_seed_json"],
                "content_hash": row["content_hash"],
                "candidate_effect_id": row.get("candidate_effect_id"),
                "supersedes_seed_revision_id": row.get("supersedes_seed_revision_id"),
                "created_at": row["created_at"],
                "created_by": row["created_by"],
            }
        )

    def seed_revisions_for_subject(self, subject: EvaluationSubjectId) -> list[SeedRevision]:
        rows = self._fetchall(
            "SELECT * FROM evaluation_seed_revision WHERE subject_id=%s ORDER BY version",
            (subject,),
        )
        return [
            SeedRevision.model_validate(
                {
                    "revision_id": row["revision_id"],
                    "subject_id": row["subject_id"],
                    "version": row["version"],
                    "identity": row["identity"],
                    "assertions": row["assertions"],
                    "research_seed": row["research_seed"],
                    "research_seed_json": row["research_seed_json"],
                    "content_hash": row["content_hash"],
                    "candidate_effect_id": row.get("candidate_effect_id"),
                    "supersedes_seed_revision_id": row.get("supersedes_seed_revision_id"),
                    "created_at": row["created_at"],
                    "created_by": row["created_by"],
                }
            )
            for row in rows
        ]

    def next_seed_revision_version(self, subject: EvaluationSubjectId) -> int:
        row = self._fetchone(
            "SELECT COALESCE(MAX(version),0) AS version FROM evaluation_seed_revision WHERE subject_id=%s",
            (subject,),
        )
        assert row is not None
        return int(row["version"]) + 1

    def create_experiment(self, experiment: EvaluationExperiment) -> ExperimentId:
        with self._write("workbench"):
            self._conn.execute(
                """INSERT INTO evaluation_experiment
                   (experiment_id,subject_id,title,hypothesis,notes,comparison_controls,created_at)
                   VALUES (%s,%s,%s,%s,%s,%s,COALESCE(%s,now()))""",
                (
                    experiment.experiment_id,
                    experiment.subject_id,
                    experiment.title,
                    experiment.hypothesis,
                    experiment.notes,
                    Jsonb(list(experiment.comparison_controls)),
                    experiment.created_at,
                ),
            )
        return experiment.experiment_id

    def create_evaluation_run(self, run: EvaluationRun) -> EvaluationRunId:
        if run.state.value != "created":
            raise ValueError("an evaluation run must be created before it is queued")
        with self._write("orchestrator"):
            self._conn.execute(
                """INSERT INTO evaluation_run
                   (run_id,seed_revision_id,experiment_id,mode,state,snapshot,sandbox_person_id,
                    sandbox_household_id,retry_of,derived_from,derivation,preflight_fingerprint,
                    request_hash,failure_reason,created_at,archived_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s,now()),%s)""",
                (
                    run.run_id,
                    run.seed_revision_id,
                    run.experiment_id,
                    run.mode.value,
                    run.state.value,
                    Jsonb(run.snapshot.model_dump(mode="json")),
                    run.sandbox.person_id if run.sandbox else None,
                    run.sandbox.household_id if run.sandbox else None,
                    run.retry_of,
                    run.derived_from,
                    run.derivation.value if run.derivation else None,
                    run.preflight_fingerprint,
                    run.request_hash,
                    run.failure_reason,
                    run.created_at,
                    run.archived_at,
                ),
            )
        return run.run_id

    def evaluation_run_for_request(
        self, preflight_fingerprint: str, request_hash: str
    ) -> EvaluationRunId | None:
        row = self._fetchone(
            "SELECT run_id FROM evaluation_run WHERE preflight_fingerprint=%s AND request_hash=%s",
            (preflight_fingerprint, request_hash),
        )
        return None if row is None else EvaluationRunId(row["run_id"])

    def queue_evaluation(
        self,
        run: EvaluationRun,
        job: EvaluationJob,
        preflight_fingerprint: str | None = None,
        request_hash: str | None = None,
    ) -> EvaluationRunId:
        """Insert the run, job, sequence, and queued event in one transaction.

        ``request_hash`` is optional only for legacy direct callers.  The application
        queue always supplies it, making replay safe even after the in-process preflight
        cache has been consumed.
        """
        fingerprint = preflight_fingerprint or run.preflight_fingerprint
        if fingerprint != run.preflight_fingerprint:
            raise ValueError("queue preflight fingerprint does not match the evaluation run")
        request_hash = request_hash or run.request_hash
        if request_hash is not None and run.request_hash not in {None, request_hash}:
            raise ValueError("queue request hash does not match the evaluation run")
        if run.state.value != "created" or job.state.value != "queued":
            raise ValueError("queue_evaluation requires a created run and queued job")
        if job.run_id != run.run_id:
            raise ValueError("evaluation job must name the queued run")
        with self._write("orchestrator"):
            seed_binding = self._fetchone(
                "SELECT candidate_effect_id FROM evaluation_seed_revision WHERE revision_id=%s",
                (run.seed_revision_id,),
            )
            if (
                seed_binding is None
                or seed_binding["candidate_effect_id"] != job.candidate_effect_id
            ):
                raise ValueError(
                    "canonical candidate effect must match the immutable evaluation seed binding"
                )
            if request_hash is not None:
                existing = self._fetchone(
                    """SELECT run_id FROM evaluation_run
                       WHERE preflight_fingerprint=%s AND request_hash=%s
                       FOR UPDATE""",
                    (fingerprint, request_hash),
                )
                if existing is not None:
                    return EvaluationRunId(existing["run_id"])
            if job.candidate_effect_id is not None and not self.candidate_admission_allowed(
                job.candidate_effect_id
            ):
                raise ValueError("canonical candidate admission is no longer spendable")
            inserted = self._conn.execute(
                """INSERT INTO evaluation_run
                   (run_id,seed_revision_id,experiment_id,mode,state,snapshot,sandbox_person_id,
                    sandbox_household_id,retry_of,derived_from,derivation,preflight_fingerprint,
                    request_hash,failure_reason,created_at,archived_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s,now()),%s)
                   ON CONFLICT (preflight_fingerprint,request_hash)
                   WHERE request_hash IS NOT NULL DO NOTHING
                   RETURNING run_id""",
                (
                    run.run_id,
                    run.seed_revision_id,
                    run.experiment_id,
                    run.mode.value,
                    run.state.value,
                    Jsonb(run.snapshot.model_dump(mode="json")),
                    run.sandbox.person_id if run.sandbox else None,
                    run.sandbox.household_id if run.sandbox else None,
                    run.retry_of,
                    run.derived_from,
                    run.derivation.value if run.derivation else None,
                    fingerprint,
                    request_hash,
                    run.failure_reason,
                    run.created_at,
                    run.archived_at,
                ),
            ).fetchone()
            if inserted is None:
                existing = self._fetchone(
                    """SELECT run_id FROM evaluation_run
                       WHERE preflight_fingerprint=%s AND request_hash=%s FOR UPDATE""",
                    (fingerprint, request_hash),
                )
                if (
                    existing is None
                ):  # pragma: no cover - concurrent conflict disappears only on corruption
                    raise RuntimeError("queue idempotency conflict has no existing evaluation run")
                return EvaluationRunId(existing["run_id"])
            self._conn.execute(
                """INSERT INTO evaluation_job (job_id,run_id,state,sequence,lease_owner,lease_expires_at,
                   cancel_requested_at,possible_cost,candidate_effect_id,created_at,updated_at)
                   VALUES (%s,%s,%s,nextval('evaluation_job_sequence'),%s,%s,%s,%s,%s,
                           COALESCE(%s,now()),COALESCE(%s,now()))""",
                (
                    job.job_id,
                    run.run_id,
                    job.state.value,
                    job.lease_owner,
                    job.lease_expires_at,
                    job.cancel_requested_at,
                    job.possible_cost,
                    job.candidate_effect_id,
                    job.created_at,
                    job.updated_at,
                ),
            )
            self._append_evaluation_job_event(job.job_id, run.run_id, "queued", {})
            self._conn.execute(
                "UPDATE evaluation_run SET state='queued' WHERE run_id=%s AND state='created'",
                (run.run_id,),
            )
        return run.run_id

    def attach_evaluation_sandbox(self, sandbox: EvaluationSandbox) -> None:
        with self._write("orchestrator"):
            updated = self._conn.execute(
                """UPDATE evaluation_run SET sandbox_person_id=%s, sandbox_household_id=%s
                   WHERE run_id=%s AND sandbox_person_id IS NULL AND sandbox_household_id IS NULL""",
                (sandbox.person_id, sandbox.household_id, sandbox.run_id),
            )
            if updated.rowcount != 1:
                raise ValueError("an evaluation sandbox may be attached exactly once")

    def submit_evaluation_job(self, job: EvaluationJob) -> EvaluationJobId:
        if job.state.value != "queued":
            raise ValueError("submitted evaluation jobs start queued")
        with self._write("orchestrator"):
            seed_binding = self._fetchone(
                """SELECT seed.candidate_effect_id FROM evaluation_run run
                   JOIN evaluation_seed_revision seed ON seed.revision_id=run.seed_revision_id
                   WHERE run.run_id=%s""",
                (job.run_id,),
            )
            if (
                seed_binding is None
                or seed_binding["candidate_effect_id"] != job.candidate_effect_id
            ):
                raise ValueError(
                    "canonical candidate effect must match the immutable evaluation seed binding"
                )
            if job.candidate_effect_id is not None and not self.candidate_admission_allowed(
                job.candidate_effect_id
            ):
                raise ValueError("canonical candidate admission is no longer spendable")
            updated = self._conn.execute(
                "UPDATE evaluation_run SET state='queued' WHERE run_id=%s AND state='created'",
                (job.run_id,),
            )
            if updated.rowcount != 1:
                raise ValueError("only a created evaluation run may be queued")
            self._conn.execute(
                """INSERT INTO evaluation_job (job_id,run_id,state,sequence,lease_owner,lease_expires_at,
                   cancel_requested_at,possible_cost,candidate_effect_id,created_at,updated_at)
                   VALUES (%s,%s,%s,nextval('evaluation_job_sequence'),%s,%s,%s,%s,%s,COALESCE(%s,now()),COALESCE(%s,now()))""",
                (
                    job.job_id,
                    job.run_id,
                    job.state.value,
                    job.lease_owner,
                    job.lease_expires_at,
                    job.cancel_requested_at,
                    job.possible_cost,
                    job.candidate_effect_id,
                    job.created_at,
                    job.updated_at,
                ),
            )
            self._append_evaluation_job_event(job.job_id, job.run_id, "queued", {})
        return job.job_id

    def recover_orphaned_evaluation_runs(self) -> tuple[EvaluationRunId, ...]:
        recovered: list[EvaluationRunId] = []
        with self._write("orchestrator"):
            rows = self._fetchall(
                """SELECT run_id FROM evaluation_run run
                   WHERE state='created'
                     AND NOT EXISTS (SELECT 1 FROM evaluation_job job WHERE job.run_id=run.run_id)
                   FOR UPDATE"""
            )
            for row in rows:
                run_id = EvaluationRunId(row["run_id"])
                self._conn.execute(
                    """UPDATE evaluation_run SET state='failed',failure_reason='orphaned_submission'
                       WHERE run_id=%s AND state='created'""",
                    (run_id,),
                )
                self._conn.execute(
                    """INSERT INTO audit (actor,action,object_kind,object_id)
                       VALUES (%s,%s,%s,%s)""",
                    ("orchestrator", "recover:orphaned_submission", "evaluation_run", run_id),
                )
                logger.warning("recovered orphaned evaluation run %s", run_id)
                recovered.append(run_id)
        return tuple(recovered)

    def claim_evaluation_job(self, worker_id: str, lease_seconds: int) -> EvaluationJob | None:
        """Atomically claim the ordered job and the singleton global execution lease."""
        with self._write("orchestrator"):
            # A running job with a durable provider intent crossed the uncertainty boundary.
            # Once its lease expires there is no honest automatic replay: park it for
            # operator attention.  A job with no intent has only deterministic/local work
            # behind it and can resume from persisted ``run_state`` rows.
            unknown = self._fetchall(
                """SELECT job_id,run_id FROM evaluation_job job
                   WHERE state='running' AND lease_expires_at < now()
                     AND EXISTS (SELECT 1 FROM evaluation_provider_call call
                                 WHERE call.run_id=job.run_id AND call.outcome='intended')
                   FOR UPDATE"""
            )
            for stale in unknown:
                self._conn.execute(
                    """UPDATE evaluation_provider_call
                       SET outcome='provider_outcome_unknown', completed_at=now(),
                           possible_cost_high=GREATEST(possible_cost_high, cost)
                       WHERE run_id=%s AND outcome='intended'""",
                    (stale["run_id"],),
                )
                possible = self._fetchone(
                    """SELECT COALESCE(sum(possible_cost_high),0) AS possible
                       FROM evaluation_provider_call
                       WHERE run_id=%s AND outcome='provider_outcome_unknown'""",
                    (stale["run_id"],),
                )
                self._conn.execute(
                    "UPDATE evaluation_job SET state='attention_required',lease_owner=NULL,lease_expires_at=NULL,possible_cost=%s,updated_at=now() WHERE job_id=%s",
                    (possible["possible"] if possible else 0, stale["job_id"]),
                )
                self._append_evaluation_job_event(
                    stale["job_id"],
                    stale["run_id"],
                    "attention_required",
                    {"reason": "expired lease with unmatched dispatched provider attempt"},
                )
                self._conn.execute(
                    "UPDATE evaluation_run SET state='attention_required' WHERE run_id=%s",
                    (stale["run_id"],),
                )
            safe = self._fetchall(
                """SELECT job_id,run_id FROM evaluation_job job
                   WHERE state='running' AND lease_expires_at < now()
                     AND NOT EXISTS (SELECT 1 FROM evaluation_provider_call call
                                     WHERE call.run_id=job.run_id AND call.outcome='intended')
                   FOR UPDATE"""
            )
            for stale in safe:
                self._conn.execute(
                    """UPDATE evaluation_job SET state='queued',lease_owner=NULL,
                       lease_expires_at=NULL,updated_at=now() WHERE job_id=%s""",
                    (stale["job_id"],),
                )
                self._conn.execute(
                    "UPDATE evaluation_run SET state='queued' WHERE run_id=%s", (stale["run_id"],)
                )
                self._append_evaluation_job_event(
                    stale["job_id"],
                    stale["run_id"],
                    "queued",
                    {"reason": "expired safe lease reclaimed"},
                )
            # Materialise and lock the singleton *before* selecting a queue row. Two fresh
            # workers otherwise see no row, each lease a different job, and only discover
            # the conflict while upserting the singleton -- exactly the read-before-act
            # race this queue exists to avoid.
            self._conn.execute(
                "INSERT INTO evaluation_execution_lease (only_row,updated_at) VALUES (true,now()) "
                "ON CONFLICT (only_row) DO NOTHING"
            )
            lease = self._fetchone(
                "SELECT * FROM evaluation_execution_lease WHERE only_row=true FOR UPDATE"
            )
            if (
                lease is not None
                and lease["expires_at"] is not None
                and lease["expires_at"] > _now()
            ):
                return None
            row = self._fetchone(
                """SELECT * FROM evaluation_job
                   WHERE state='queued' OR (state = 'leased' AND lease_expires_at < now())
                   ORDER BY sequence FOR UPDATE SKIP LOCKED LIMIT 1"""
            )
            if row is None:
                return None
            while row is not None and row["candidate_effect_id"] is not None:
                if self.candidate_admission_allowed(row["candidate_effect_id"]):
                    break
                self._conn.execute(
                    "UPDATE evaluation_job SET state='cancelled',updated_at=now() WHERE job_id=%s",
                    (row["job_id"],),
                )
                self._append_evaluation_job_event(
                    row["job_id"],
                    row["run_id"],
                    "cancelled",
                    {"reason": "canonical_candidate_no_longer_spendable"},
                )
                self._conn.execute(
                    "UPDATE evaluation_run SET state='cancelled',failure_reason=%s WHERE run_id=%s",
                    ("canonical_candidate_no_longer_spendable", row["run_id"]),
                )
                row = self._fetchone(
                    """SELECT * FROM evaluation_job
                       WHERE state='queued' OR (state='leased' AND lease_expires_at < now())
                       ORDER BY sequence FOR UPDATE SKIP LOCKED LIMIT 1"""
                )
            if row is None:
                return None
            expires = _now() + timedelta(seconds=lease_seconds)
            self._conn.execute(
                """UPDATE evaluation_job SET state='leased',lease_owner=%s,lease_expires_at=%s,
                   updated_at=now() WHERE job_id=%s""",
                (worker_id, expires, row["job_id"]),
            )
            self._conn.execute(
                """INSERT INTO evaluation_execution_lease (only_row,job_id,owner,expires_at)
                   VALUES (true,%s,%s,%s)
                   ON CONFLICT (only_row) DO UPDATE SET job_id=EXCLUDED.job_id,owner=EXCLUDED.owner,
                   expires_at=EXCLUDED.expires_at,updated_at=now()""",
                (row["job_id"], worker_id, expires),
            )
            self._conn.execute(
                "UPDATE evaluation_run SET state='leased' WHERE run_id=%s", (row["run_id"],)
            )
            self._append_evaluation_job_event(
                row["job_id"],
                row["run_id"],
                "leased",
                {"worker_id": worker_id, "candidate_effect_id": row["candidate_effect_id"]},
            )
            return EvaluationJob.model_validate(
                {**row, "state": "leased", "lease_owner": worker_id, "lease_expires_at": expires}
            )

    def heartbeat_evaluation_job(
        self, job_id: EvaluationJobId, worker_id: str, lease_seconds: int
    ) -> None:
        expires = _now() + timedelta(seconds=lease_seconds)
        with self._write("orchestrator"):
            updated = self._conn.execute(
                """UPDATE evaluation_job SET lease_expires_at=%s,updated_at=now()
                   WHERE job_id=%s AND lease_owner=%s AND state IN ('leased','running')""",
                (expires, job_id, worker_id),
            )
            if updated.rowcount != 1:
                raise ValueError("evaluation job lease is not owned by this worker")
            self._conn.execute(
                "UPDATE evaluation_execution_lease SET expires_at=%s,updated_at=now() "
                "WHERE only_row=true AND job_id=%s AND owner=%s",
                (expires, job_id, worker_id),
            )

    def start_evaluation_job(self, job_id: EvaluationJobId, worker_id: str) -> None:
        with self._write("orchestrator"):
            row = self._fetchone(
                "SELECT run_id FROM evaluation_job WHERE job_id=%s FOR UPDATE", (job_id,)
            )
            if row is None:
                raise ValueError("unknown evaluation job")
            updated = self._conn.execute(
                "UPDATE evaluation_job SET state='running',updated_at=now() "
                "WHERE job_id=%s AND lease_owner=%s AND state='leased'",
                (job_id, worker_id),
            )
            if updated.rowcount != 1:
                raise ValueError("evaluation job cannot start without its lease")
            self._conn.execute(
                "UPDATE evaluation_run SET state='running' WHERE run_id=%s", (row["run_id"],)
            )
            self._append_evaluation_job_event(
                job_id, row["run_id"], "running", {"worker_id": worker_id}
            )

    def finish_evaluation_job(
        self,
        job_id: EvaluationJobId,
        worker_id: str,
        state: str,
        *,
        run_state: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        terminal_jobs = {
            "completed",
            "completed_degraded",
            "parked",
            "held_budget",
            "cancelled",
            "attention_required",
            "failed",
        }
        if state not in terminal_jobs:
            raise ValueError("evaluation job terminal state required")
        with self._write("orchestrator"):
            row = self._fetchone(
                "SELECT run_id FROM evaluation_job WHERE job_id=%s FOR UPDATE", (job_id,)
            )
            if row is None:
                raise ValueError("unknown evaluation job")
            resolved_run_state = run_state or state
            self._append_evaluation_job_event(job_id, row["run_id"], state, detail or {})
            updated = self._conn.execute(
                """UPDATE evaluation_job SET state=%s,lease_owner=NULL,lease_expires_at=NULL,updated_at=now()
                   WHERE job_id=%s AND lease_owner=%s""",
                (state, job_id, worker_id),
            )
            if updated.rowcount != 1:
                raise ValueError("only the owning worker may finish an evaluation job")
            self._conn.execute(
                "UPDATE evaluation_run SET state=%s WHERE run_id=%s",
                (resolved_run_state, row["run_id"]),
            )
            self._conn.execute(
                "UPDATE evaluation_execution_lease SET job_id=NULL,owner=NULL,expires_at=NULL "
                "WHERE only_row=true AND job_id=%s",
                (job_id,),
            )

    def request_evaluation_cancel(self, run_id: EvaluationRunId) -> None:
        with self._write("orchestrator"):
            row = self._fetchone(
                "SELECT * FROM evaluation_job WHERE run_id=%s FOR UPDATE", (run_id,)
            )
            if row is None:
                raise ValueError("evaluation run has no durable job")
            if row["state"] == "queued":
                self._append_evaluation_job_event(
                    row["job_id"], run_id, "cancelled", {"cancelled_before_lease": True}
                )
                self._conn.execute(
                    "UPDATE evaluation_job SET state='cancelled',cancel_requested_at=now() WHERE job_id=%s",
                    (row["job_id"],),
                )
                self._conn.execute(
                    "UPDATE evaluation_run SET state='cancelled' WHERE run_id=%s", (run_id,)
                )
            elif row["state"] in {"leased", "running"}:
                self._conn.execute(
                    "UPDATE evaluation_job SET cancel_requested_at=now(),updated_at=now() WHERE job_id=%s",
                    (row["job_id"],),
                )

    def evaluation_cancel_requested(self, job_id: EvaluationJobId) -> bool:
        row = self._fetchone(
            "SELECT cancel_requested_at FROM evaluation_job WHERE job_id=%s", (job_id,)
        )
        return row is not None and row["cancel_requested_at"] is not None

    def record_evaluation_stage(self, event: EvaluationStageEvent) -> EvaluationStageEventId:
        with self._write("orchestrator"):
            self._conn.execute(
                """INSERT INTO evaluation_stage_event (event_id,run_id,stage,attempt,state,detail,cache_outcome,started_at,completed_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    event.event_id,
                    event.run_id,
                    event.stage,
                    event.attempt,
                    event.state.value,
                    Jsonb(event.detail),
                    event.cache_outcome.value,
                    event.started_at,
                    event.completed_at,
                ),
            )
        return event.event_id

    def record_evaluation_job_event(self, event: EvaluationJobEvent) -> EvaluationJobEventId:
        with self._write("orchestrator"):
            self._conn.execute(
                """INSERT INTO evaluation_job_event (event_id,job_id,run_id,state,detail,at)
                   VALUES (%s,%s,%s,%s,%s,%s)""",
                (
                    event.event_id,
                    event.job_id,
                    event.run_id,
                    event.state.value,
                    Jsonb(event.detail),
                    event.at,
                ),
            )
        return event.event_id

    def record_provider_call_attempt(self, attempt: ProviderCallAttempt) -> ProviderCallId:
        with self._write("llm"):
            existing = self._fetchone(
                "SELECT outcome FROM evaluation_provider_call WHERE call_id=%s FOR UPDATE",
                (attempt.call_id,),
            )
            values = (
                attempt.outcome.value,
                attempt.provider,
                attempt.model,
                attempt.gateway,
                attempt.search_backend,
                attempt.prompt_version,
                attempt.prompt_hash,
                attempt.output_schema_version,
                attempt.tokens_in,
                attempt.tokens_out,
                attempt.searches_used,
                attempt.duration_ms,
                attempt.input_price_per_mtok,
                attempt.output_price_per_mtok,
                attempt.search_price,
                attempt.cost,
                attempt.possible_cost_low,
                attempt.possible_cost_high,
                attempt.error_code,
                attempt.refusal_reason,
                attempt.response_ref,
                attempt.response_checksum,
                attempt.research_run_id,
                attempt.render_id,
                attempt.dispatched_at,
                attempt.completed_at,
            )
            if existing is not None:
                if existing["outcome"] != "intended" or attempt.outcome.value == "intended":
                    raise ValueError("provider attempts allow only intended to terminal transition")
                self._conn.execute(
                    """UPDATE evaluation_provider_call SET
                       outcome=%s,provider=%s,model=%s,gateway=%s,search_backend=%s,
                       prompt_version=%s,prompt_hash=%s,output_schema_version=%s,
                       tokens_in=%s,tokens_out=%s,searches_used=%s,duration_ms=%s,
                       input_price_per_mtok=%s,output_price_per_mtok=%s,search_price=%s,cost=%s,
                       possible_cost_low=%s,possible_cost_high=%s,error_code=%s,refusal_reason=%s,
                       response_ref=%s,response_checksum=%s,research_run_id=%s,render_id=%s,
                       dispatched_at=%s,completed_at=%s WHERE call_id=%s""",
                    (*values, attempt.call_id),
                )
            else:
                self._conn.execute(
                    """INSERT INTO evaluation_provider_call
                       (call_id,run_id,stage,attempt,provider_attempt_ordinal,task,outcome,
                        requested_route,provider,model,gateway,search_backend,prompt_version,prompt_hash,
                        output_schema_version,tokens_in,tokens_out,searches_used,duration_ms,
                        input_price_per_mtok,output_price_per_mtok,search_price,cost,
                        possible_cost_low,possible_cost_high,error_code,refusal_reason,response_ref,
                        response_checksum,research_run_id,render_id,started_at,dispatched_at,completed_at)
                       VALUES (%s,%s,%s,%s,%s,%s::task_kind,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                               %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (
                        attempt.call_id,
                        attempt.run_id,
                        attempt.stage,
                        attempt.attempt,
                        attempt.provider_attempt_ordinal,
                        attempt.task.value,
                        attempt.outcome.value,
                        Jsonb(list(attempt.requested_route)),
                        attempt.provider,
                        attempt.model,
                        attempt.gateway,
                        attempt.search_backend,
                        attempt.prompt_version,
                        attempt.prompt_hash,
                        attempt.output_schema_version,
                        attempt.tokens_in,
                        attempt.tokens_out,
                        attempt.searches_used,
                        attempt.duration_ms,
                        attempt.input_price_per_mtok,
                        attempt.output_price_per_mtok,
                        attempt.search_price,
                        attempt.cost,
                        attempt.possible_cost_low,
                        attempt.possible_cost_high,
                        attempt.error_code,
                        attempt.refusal_reason,
                        attempt.response_ref,
                        attempt.response_checksum,
                        attempt.research_run_id,
                        attempt.render_id,
                        attempt.started_at,
                        attempt.dispatched_at,
                        attempt.completed_at,
                    ),
                )
        return attempt.call_id

    def append_artifact_lineage(self, artifact: ArtifactLineage) -> None:
        with self._write("orchestrator"):
            self._conn.execute(
                """INSERT INTO evaluation_artifact_lineage (run_id,kind,artifact_id,parent_artifact_id,checksum,location,created_at)
                   VALUES (%s,%s,%s,%s,%s,%s,COALESCE(%s,now()))""",
                (
                    artifact.run_id,
                    artifact.kind.value,
                    artifact.artifact_id,
                    artifact.parent_artifact_id,
                    artifact.checksum,
                    artifact.location,
                    artifact.created_at,
                ),
            )

    def create_comparison(self, comparison: EvaluationComparison) -> EvaluationComparisonId:
        with self._write("workbench"):
            self._conn.execute(
                """INSERT INTO evaluation_comparison
                   (comparison_id,run_ids,varied_dimension,controlled,changed_dimensions,created_at)
                   VALUES (%s,%s,%s,%s,%s,COALESCE(%s,now()))""",
                (
                    comparison.comparison_id,
                    Jsonb(list(comparison.run_ids)),
                    comparison.varied_dimension,
                    comparison.controlled,
                    Jsonb(list(comparison.changed_dimensions)),
                    comparison.created_at,
                ),
            )
            for ordinal, run_id in enumerate(comparison.run_ids, start=1):
                self._conn.execute(
                    """INSERT INTO evaluation_comparison_membership
                       (comparison_id,run_id,ordinal) VALUES (%s,%s,%s)""",
                    (comparison.comparison_id, run_id, ordinal),
                )
        return comparison.comparison_id

    def compare_runs(
        self, run_ids: tuple[EvaluationRunId, ...], *, varied_dimension: str = "profile"
    ) -> EvaluationComparison:
        """Calculate controls server-side from immutable snapshots, never browser claims."""
        if len(run_ids) < 2 or len(set(run_ids)) != len(run_ids):
            raise ValueError("a comparison needs two or more distinct run IDs")
        details = [self.run_detail(run_id) for run_id in run_ids]
        if any(detail is None for detail in details):
            raise ValueError("comparison names an unknown evaluation run")
        runs = [detail.run for detail in details if detail is not None]
        controlled, changed_dimensions = classify_comparison_runs(
            runs, varied_dimension=varied_dimension
        )
        comparison = EvaluationComparison(
            comparison_id=EvaluationComparisonId(str(uuid4())),
            run_ids=run_ids,
            varied_dimension=varied_dimension,
            controlled=controlled,
            changed_dimensions=changed_dimensions,
            created_at=_now(),
        )
        self.create_comparison(comparison)
        return comparison

    def append_feedback(self, feedback: FeedbackRecord) -> FeedbackId:
        if feedback.scope.value == "claim":
            claim = self._fetchone(
                """SELECT 1 FROM research_claim claim
                   JOIN research_run research ON research.run_id=claim.run_id
                   WHERE claim.claim_id=%s AND research.evaluation_run_id=%s""",
                (feedback.claim_id, feedback.run_id),
            )
            if claim is None:
                raise ValueError(
                    "feedback claim target does not belong to the named evaluation run"
                )
        if feedback.scope.value == "stage":
            stage = self._fetchone(
                "SELECT 1 FROM evaluation_stage_event WHERE run_id=%s AND stage=%s",
                (feedback.run_id, feedback.stage),
            )
            if stage is None:
                raise ValueError(
                    "feedback stage target does not belong to the named evaluation run"
                )
        with self._write("workbench"):
            self._conn.execute(
                """INSERT INTO evaluation_feedback (feedback_id,scope,label,rubric_version,run_id,comparison_id,claim_id,
                   stage,response,supersedes,created_at,actor,actor_type)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s,now()),%s,%s)""",
                (
                    feedback.feedback_id,
                    feedback.scope.value,
                    feedback.label.value,
                    feedback.rubric_version,
                    feedback.run_id,
                    feedback.comparison_id,
                    feedback.claim_id,
                    feedback.stage,
                    Jsonb(feedback.response),
                    feedback.supersedes,
                    feedback.created_at,
                    feedback.actor,
                    feedback.actor_type,
                ),
            )
        return feedback.feedback_id

    def link_evaluation_correction(self, link: EvaluationCorrectionLink) -> None:
        with self._write("workbench"):
            self._conn.execute(
                """INSERT INTO evaluation_correction_link (run_id,claim_id,correction_ref,derived_run_id,created_at)
                   VALUES (%s,%s,%s,%s,COALESCE(%s,now()))
                   ON CONFLICT (run_id,claim_id,correction_ref) DO NOTHING""",
                (
                    link.run_id,
                    link.claim_id,
                    link.correction_ref,
                    link.derived_run_id,
                    link.created_at,
                ),
            )

    def resolve_correction_target(
        self, run_id: EvaluationRunId, claim_id: str, render_id: RenderId
    ) -> dict[str, Any]:
        source = self._fetchone("SELECT 1 FROM evaluation_run WHERE run_id=%s", (run_id,))
        if source is None:
            raise ValueError("source evaluation run does not exist")
        claim = self._fetchone(
            """SELECT claim.*, research.household_id, research.evaluation_run_id,
                      research.profile_id, research.person_id
               FROM research_claim claim
               JOIN research_run research ON research.run_id=claim.run_id
              WHERE claim.claim_id=%s AND research.evaluation_run_id=%s""",
            (claim_id, run_id),
        )
        if claim is None:
            raise ValueError(f"claim {claim_id} does not belong to evaluation run {run_id}")
        render = self._fetchone(
            """SELECT render_id, evaluation_run_id, household_id
               FROM render WHERE render_id=%s""",
            (render_id,),
        )
        if render is None or render["evaluation_run_id"] != str(run_id):
            raise ValueError("correction render does not belong to the named evaluation run")
        if render["household_id"] != claim["household_id"]:
            raise ValueError("correction render and claim belong to different households")
        if claim["mapped_slot"] is None:
            raise ValueError(f"claim {claim_id} is not mapped to a slot")
        profile_id: ProfileId | None
        person_id: PersonId
        if claim["profile_id"] is None or claim["person_id"] is None:
            if claim["profile_id"] is not None or claim["person_id"] is not None:
                raise ValueError("a research claim cannot carry partial profile attribution")
            # Evaluation fixtures and historical pre-0061 rows can still carry an
            # unprofiled, personless research run.  Preserve that compatibility only for
            # the same narrow legacy shape as the slot trigger: no durable profile, one
            # non-placeholder person, and that person's concrete slot owner.  A new
            # profile (or a technical empty-household owner) must never inherit this path.
            counts = self._fetchone(
                """SELECT
                       (SELECT count(*) FROM person_profile WHERE household_id=%s) AS profiles,
                       (SELECT count(*) FROM person WHERE household_id=%s) AS people,
                       (SELECT person_id FROM person
                         WHERE household_id=%s AND person_id<>%s
                         ORDER BY person_id LIMIT 1) AS person_id""",
                (
                    claim["household_id"],
                    claim["household_id"],
                    claim["household_id"],
                    f"unprofiled-origin-{claim['household_id']}",
                ),
            )
            if (
                counts is None
                or int(counts["profiles"]) != 0
                or int(counts["people"]) != 1
                or counts["person_id"] is None
            ):
                raise ValueError("a slot-mapped claim must belong to a profiled research run")
            profile_id = None
            person_id = PersonId(counts["person_id"])
        else:
            profile_id = ProfileId(claim["profile_id"])
            person_id = PersonId(claim["person_id"])
        slot = self._fetchone(
            """SELECT person_id, state, fact_ref, resolved_by, as_of
                 FROM slot
                WHERE household_id=%s AND person_id=%s AND slot_name=%s""",
            (claim["household_id"], person_id, claim["mapped_slot"]),
        )
        if slot is None:
            raise ValueError("correction target slot does not belong to the claim household")
        return {
            "claim": claim,
            "household_id": HouseholdId(claim["household_id"]),
            "profile_id": profile_id,
            "person_id": person_id,
            "target_slot": str(claim["mapped_slot"]),
            "old_value": {
                "state": str(slot["state"]),
                "fact_ref": slot["fact_ref"],
                "resolved_by": str(slot["resolved_by"]) if slot["resolved_by"] else None,
                "as_of": slot["as_of"].isoformat() if slot["as_of"] else None,
            },
        }

    def record_correction_intent(self, intent: EvaluationCorrectionIntent) -> str:
        existing = self._fetchone(
            "SELECT * FROM evaluation_correction_intent WHERE intent_id=%s", (intent.intent_id,)
        )
        if existing is not None:
            if self._correction_intent_from_row(existing) != intent:
                raise ValueError("correction intent ID is already bound to another correction")
            return intent.intent_id
        target = self.resolve_correction_target(intent.run_id, intent.claim_id, intent.render_id)
        if (
            target["household_id"] != intent.household_id
            or target["target_slot"] != intent.target_slot
        ):
            raise ValueError("correction intent target does not match the owned claim/render chain")
        with self._write("workbench"):
            self._conn.execute(
                """INSERT INTO evaluation_correction_intent
                   (intent_id,run_id,claim_id,render_id,household_id,target_slot,old_value,new_value,
                    correction,derived_request,actor,state,correction_ref,derived_run_id,reason,created_at,updated_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s,now()),COALESCE(%s,now()))""",
                (
                    intent.intent_id,
                    intent.run_id,
                    intent.claim_id,
                    intent.render_id,
                    intent.household_id,
                    intent.target_slot,
                    Jsonb(intent.old_value),
                    Jsonb(intent.new_value),
                    Jsonb(intent.correction.model_dump(mode="json")),
                    Jsonb(intent.derived_request),
                    intent.actor,
                    intent.state,
                    intent.correction_ref,
                    intent.derived_run_id,
                    intent.reason,
                    intent.created_at,
                    intent.updated_at,
                ),
            )
        return intent.intent_id

    def correction_intent(self, intent_id: str) -> EvaluationCorrectionIntent | None:
        row = self._fetchone(
            "SELECT * FROM evaluation_correction_intent WHERE intent_id=%s", (intent_id,)
        )
        return None if row is None else self._correction_intent_from_row(row)

    def update_correction_intent(
        self,
        intent_id: str,
        *,
        state: str,
        correction_ref: str | None = None,
        derived_run_id: EvaluationRunId | None = None,
        reason: str | None = None,
    ) -> EvaluationCorrectionIntent:
        with self._write("workbench"):
            updated = self._conn.execute(
                """UPDATE evaluation_correction_intent
                   SET state=%s, correction_ref=COALESCE(%s,correction_ref),
                       derived_run_id=COALESCE(%s,derived_run_id), reason=COALESCE(%s,reason),
                       updated_at=now()
                   WHERE intent_id=%s""",
                (state, correction_ref, derived_run_id, reason, intent_id),
            )
            if updated.rowcount != 1:
                raise ValueError("correction intent does not exist")
        result = self.correction_intent(intent_id)
        assert result is not None
        return result

    def apply_correction_mutation(self, intent_id: str) -> str:
        intent = self.correction_intent(intent_id)
        if intent is None:
            raise ValueError("correction intent does not exist")
        correction_ref = intent.correction_ref or f"correction-{intent.intent_id}"
        if intent.state in {"mutated", "queued", "linked", "completed"}:
            return correction_ref
        target = self.resolve_correction_target(intent.run_id, intent.claim_id, intent.render_id)
        slot = self._fetchone(
            """SELECT state, fact_ref FROM slot
                WHERE household_id=%s AND person_id=%s AND slot_name=%s FOR UPDATE""",
            (target["household_id"], target["person_id"], target["target_slot"]),
        )
        assert slot is not None
        if slot["state"] != "UNKNOWN" or slot["fact_ref"] is not None:
            reason = intent.correction.note or f"correction {intent.intent_id}"
            if target["profile_id"] is None:
                # Keep the exact legacy correction path for a pre-profile, one-person
                # evaluation record.  It owns the historical monotonic-slot override and
                # must not be reinterpreted as a profile correction.
                self.correct(target["household_id"], target["target_slot"], reason=reason)
            else:
                store = cast("PostgresStore", self)
                store.correct_profile_slot(
                    SlotRef(
                        household_id=target["household_id"],
                        person_id=target["person_id"],
                        slot_name=target["target_slot"],
                    ),
                    reason=reason,
                )
        # The deterministic log ID makes the mutation replay-safe even if the process dies
        # after the outcomes mutation but before the saga progress marker.
        with self._write("workbench"):
            self._conn.execute(
                """INSERT INTO outreach_log (log_id,render_id,disposition,response_note,claim_ref)
                   VALUES (%s,%s,%s::disposition,%s,%s) ON CONFLICT (log_id) DO NOTHING""",
                (
                    correction_ref,
                    intent.render_id,
                    intent.correction.disposition.value,
                    intent.correction.note,
                    intent.claim_id,
                ),
            )
        self.update_correction_intent(intent_id, state="mutated", correction_ref=correction_ref)
        return correction_ref

    def correction_intents_needing_recovery(self) -> tuple[EvaluationCorrectionIntent, ...]:
        return tuple(
            self._correction_intent_from_row(row)
            for row in self._fetchall(
                """SELECT * FROM evaluation_correction_intent
                   WHERE state NOT IN ('completed','abandoned') ORDER BY created_at,intent_id"""
            )
        )

    def run_detail(self, run: EvaluationRunId) -> EvaluationRunDetail | None:
        row = self._fetchone("SELECT * FROM evaluation_run WHERE run_id=%s", (run,))
        if row is None:
            return None
        eval_run = self._evaluation_run_from_row(row)
        job_row = self._fetchone("SELECT * FROM evaluation_job WHERE run_id=%s", (run,))
        job = EvaluationJob.model_validate(job_row) if job_row else None
        job_event_rows = self._fetchall(
            "SELECT * FROM evaluation_job_event WHERE run_id=%s ORDER BY at,event_id", (run,)
        )
        job_events = tuple(EvaluationJobEvent.model_validate(item) for item in job_event_rows)
        stage_rows = self._fetchall(
            """SELECT * FROM evaluation_stage_event WHERE run_id=%s
               ORDER BY started_at NULLS LAST, completed_at NULLS LAST, event_id""",
            (run,),
        )
        stages = tuple(EvaluationStageEvent.model_validate(item) for item in stage_rows)
        call_rows = self._fetchall(
            """SELECT * FROM evaluation_provider_call WHERE run_id=%s
               ORDER BY stage,attempt,provider_attempt_ordinal,call_id""",
            (run,),
        )
        calls = tuple(ProviderCallAttempt.model_validate(item) for item in call_rows)
        artifact_rows = self._fetchall(
            "SELECT * FROM evaluation_artifact_lineage WHERE run_id=%s ORDER BY created_at,artifact_id",
            (run,),
        )
        artifacts = tuple(ArtifactLineage.model_validate(item) for item in artifact_rows)
        research_run_ids = tuple(
            RunId(item["run_id"])
            for item in self._fetchall(
                "SELECT run_id FROM research_run WHERE evaluation_run_id=%s ORDER BY run_id", (run,)
            )
        )
        score_row = self._fetchone(
            "SELECT count(*) AS count FROM score WHERE evaluation_run_id=%s", (run,)
        )
        assert score_row is not None
        score_count = int(score_row["count"])
        render_ids = tuple(
            RenderId(item["render_id"])
            for item in self._fetchall(
                "SELECT render_id FROM render WHERE evaluation_run_id=%s ORDER BY render_id", (run,)
            )
        )
        research_claims = tuple(
            self._fetchall(
                """SELECT claim.* FROM research_claim claim
                   JOIN research_run research ON research.run_id=claim.run_id
                   WHERE research.evaluation_run_id=%s ORDER BY claim.run_id,claim.claim_seq""",
                (run,),
            )
        )
        slot_values = tuple(
            self._fetchall(
                """SELECT slot.* FROM slot
                   JOIN evaluation_run evaluation ON evaluation.sandbox_household_id=slot.household_id
                   WHERE evaluation.run_id=%s ORDER BY slot.slot_name""",
                (run,),
            )
        )
        # Scoped through the sandbox household, exactly as the slots above are: a record
        # retained by this run is a record about this run's household (ADR-0003 isolation).
        evidence_records = tuple(
            EvidenceRecord.model_validate_json(json.dumps(item["document"], default=str))
            for item in self._fetchall(
                """SELECT record.document FROM research_evidence_record record
                   JOIN evaluation_run evaluation
                     ON evaluation.sandbox_household_id=record.household_id
                   WHERE evaluation.run_id=%s
                   ORDER BY record.recorded_at,record.record_id""",
                (run,),
            )
        )
        scores = tuple(
            self._fetchall(
                "SELECT * FROM score WHERE evaluation_run_id=%s ORDER BY score_seq", (run,)
            )
        )
        dossiers = tuple(
            self._fetchall(
                "SELECT * FROM render WHERE evaluation_run_id=%s ORDER BY created_at,render_id",
                (run,),
            )
        )
        durable_gate_proofs = tuple(
            self._fetchall(
                """SELECT proof.* FROM render_gate_proof proof
                   WHERE proof.evaluation_run_id=%s ORDER BY proof.checked_at,proof.render_id""",
                (run,),
            )
        )
        research_gate_outcomes = tuple(
            self._fetchall(
                """SELECT 'research_review' AS gate_kind,run_id AS object_id,
                          review_state AS outcome,review_reasons AS reasons,completed_at AS checked_at
                   FROM research_run WHERE evaluation_run_id=%s ORDER BY run_id""",
                (run,),
            )
        )
        render_gate_outcomes = tuple(
            self._fetchall(
                """SELECT 'render_review' AS gate_kind,render_id AS object_id,
                          status::text AS outcome,'[]'::jsonb AS reasons,reviewed_at AS checked_at
                   FROM render WHERE evaluation_run_id=%s ORDER BY render_id""",
                (run,),
            )
        )
        gate_proofs = durable_gate_proofs + research_gate_outcomes + render_gate_outcomes
        feedback = tuple(
            FeedbackRecord.model_validate(item)
            for item in self._fetchall(
                "SELECT * FROM evaluation_feedback WHERE run_id=%s ORDER BY created_at,feedback_id",
                (run,),
            )
        )
        corrections = tuple(
            EvaluationCorrectionLink.model_validate(item)
            for item in self._fetchall(
                """SELECT * FROM evaluation_correction_link
                   WHERE run_id=%s ORDER BY created_at,claim_id,correction_ref""",
                (run,),
            )
        )
        actual = sum(
            (
                call.cost
                for call in calls
                if call.outcome.value not in {"intended", "provider_outcome_unknown"}
            ),
            Decimal(0),
        )
        possible = sum(
            (
                max(call.cost, call.possible_cost_high)
                for call in calls
                if call.outcome.value == "provider_outcome_unknown"
            ),
            Decimal(0),
        )
        inherited = Money(0)
        if eval_run.mode.value in {"reuse", "rerender", "replay"} and eval_run.derived_from:
            source_detail = self.run_detail(eval_run.derived_from)
            if source_detail is not None:
                inherited = Money(source_detail.actual_cost + source_detail.inherited_cost)
        return EvaluationRunDetail(
            run=eval_run,
            job=job,
            actual_cost=Money(actual),
            inherited_cost=inherited,
            possible_cost=Money(possible),
            actual_models=tuple(
                dict.fromkeys(call.model for call in calls if call.model is not None)
            ),
            job_events=job_events,
            stages=stages,
            calls=calls,
            artifacts=artifacts,
            research_run_ids=research_run_ids,
            score_count=score_count,
            render_ids=render_ids,
            research_claims=research_claims,
            evidence_records=evidence_records,
            slot_values=slot_values,
            scores=scores,
            gate_proofs=gate_proofs,
            dossiers=dossiers,
            feedback=feedback,
            corrections=corrections,
            integrity={
                "job": job is not None,
                "stages": bool(stages),
                "artifacts": bool(artifacts),
                "research": bool(research_run_ids),
                "score": bool(scores),
                "dossier": bool(dossiers),
                "gates": bool(gate_proofs),
            },
        )

    def history(
        self,
        *,
        limit: int = 50,
        cursor: tuple[datetime, EvaluationRunId] | None = None,
        filters: EvaluationHistoryFilter | None = None,
    ) -> list[EvaluationRunSummary]:
        params: list[Any] = []
        clauses = ["1=1"]
        joins = (
            "JOIN evaluation_seed_revision seed "
            "ON seed.revision_id = evaluation_run.seed_revision_id "
            "JOIN evaluation_subject subject ON subject.subject_id = seed.subject_id"
        )
        if not filters or not filters.include_archived:
            clauses.append("evaluation_run.archived_at IS NULL")
        if filters and filters.subject_id:
            clauses.append("seed.subject_id=%s")
            params.append(filters.subject_id)
        if filters and filters.run_id:
            clauses.append("evaluation_run.run_id=%s")
            params.append(filters.run_id)
        if filters and filters.experiment_id:
            clauses.append("evaluation_run.experiment_id=%s")
            params.append(filters.experiment_id)
        if filters and filters.seed_revision_id:
            clauses.append("evaluation_run.seed_revision_id=%s")
            params.append(filters.seed_revision_id)
        if filters and filters.state:
            clauses.append("evaluation_run.state=%s")
            params.append(filters.state.value)
        if filters and filters.mode:
            clauses.append("evaluation_run.mode=%s")
            params.append(filters.mode.value)
        if filters and filters.profile:
            clauses.append("evaluation_run.snapshot->>'profile'=%s")
            params.append(filters.profile)
        if filters and filters.config_hash:
            clauses.append("evaluation_run.snapshot->>'config_hash'=%s")
            params.append(filters.config_hash)
        if filters and filters.code_version:
            clauses.append("evaluation_run.snapshot->>'code_version'=%s")
            params.append(filters.code_version)
        if filters and filters.score_version:
            clauses.append("evaluation_run.snapshot->>'score_version'=%s")
            params.append(filters.score_version)
        if filters and filters.cache_generation:
            clauses.append("evaluation_run.snapshot->>'cache_generation'=%s")
            params.append(filters.cache_generation)
        if filters and filters.reused_source_run_id:
            clauses.append("evaluation_run.derived_from=%s")
            params.append(filters.reused_source_run_id)
        if filters and filters.created_after:
            clauses.append("evaluation_run.created_at >= %s")
            params.append(filters.created_after)
        if filters and filters.created_before:
            clauses.append("evaluation_run.created_at <= %s")
            params.append(filters.created_before)
        if filters and filters.prompt_version:
            clauses.append(
                "EXISTS (SELECT 1 FROM jsonb_each_text(evaluation_run.snapshot->'prompt_versions') "
                "AS prompt WHERE prompt.value=%s)"
            )
            params.append(filters.prompt_version)
        if filters and filters.actual_model:
            task_clause = " AND epc.task=%s" if filters.actual_task else ""
            clauses.append(
                "EXISTS (SELECT 1 FROM evaluation_provider_call epc "  # nosec B608
                "WHERE epc.run_id=evaluation_run.run_id AND epc.model=%s "
                f"AND epc.outcome<>'intended'{task_clause})"
            )
            params.append(filters.actual_model)
            if filters.actual_task:
                params.append(filters.actual_task.value)
        elif filters and filters.actual_task:
            clauses.append(
                "EXISTS (SELECT 1 FROM evaluation_provider_call epc "
                "WHERE epc.run_id=evaluation_run.run_id AND epc.task=%s "
                "AND epc.outcome<>'intended')"
            )
            params.append(filters.actual_task.value)
        actual_cost_sql = (
            "(SELECT COALESCE(sum(epc.cost),0) FROM evaluation_provider_call epc "
            "WHERE epc.run_id=evaluation_run.run_id "
            "AND epc.outcome NOT IN ('intended','provider_outcome_unknown'))"
        )
        possible_cost_sql = (
            "(SELECT COALESCE(sum(GREATEST(epc.cost,epc.possible_cost_high)),0) "
            "FROM evaluation_provider_call epc WHERE epc.run_id=evaluation_run.run_id "
            "AND epc.outcome='provider_outcome_unknown')"
        )
        duration_sql = (
            "(SELECT GREATEST(0,EXTRACT(EPOCH FROM (job.updated_at-job.created_at))*1000) "
            "FROM evaluation_job job WHERE job.run_id=evaluation_run.run_id)"
        )
        score_fields = {
            "fit": "fit",
            "evidence_strength": "evidence_strength",
            "capacity": "capacity_norm",
            "completeness": "completeness",
        }

        def score_sql(field: str) -> str:
            return (
                f"(SELECT score.{field} FROM score WHERE score.evaluation_run_id=evaluation_run.run_id "  # nosec B608
                "ORDER BY score.computed_at DESC,score.score_seq DESC LIMIT 1)"
            )

        if filters and filters.cache_outcome:
            clauses.append(
                "EXISTS (SELECT 1 FROM evaluation_stage_event stage "
                "WHERE stage.run_id=evaluation_run.run_id AND stage.cache_outcome=%s)"
            )
            params.append(filters.cache_outcome.value)
        for field, parameter in (
            ("minimum_duration_ms", ">="),
            ("maximum_duration_ms", "<="),
        ):
            value = getattr(filters, field) if filters else None
            if value is not None:
                clauses.append(duration_sql + parameter + "%s")
                params.append(value)
        for public, column in score_fields.items():
            for prefix, operator in (("minimum", ">="), ("maximum", "<=")):
                value = getattr(filters, f"{prefix}_{public}") if filters else None
                if value is not None:
                    clauses.append(score_sql(column) + operator + "%s")
                    params.append(value)
        if filters and filters.tier:
            clauses.append(score_sql("tier") + "=%s")
            params.append(filters.tier)
        if filters and filters.identity_outcome:
            clauses.append(
                "EXISTS (SELECT 1 FROM research_run research "
                "WHERE research.evaluation_run_id=evaluation_run.run_id "
                "AND research.identity_status=%s)"
            )
            params.append(filters.identity_outcome)
        if filters and filters.review_outcome:
            clauses.append(
                "EXISTS (SELECT 1 FROM research_run research "
                "WHERE research.evaluation_run_id=evaluation_run.run_id "
                "AND research.review_state=%s)"
            )
            params.append(filters.review_outcome)
        if filters and filters.gate_outcome:
            clauses.append(
                "(EXISTS (SELECT 1 FROM research_run research "
                "WHERE research.evaluation_run_id=evaluation_run.run_id AND research.review_state=%s) "
                "OR EXISTS (SELECT 1 FROM render dossier "
                "WHERE dossier.evaluation_run_id=evaluation_run.run_id AND dossier.status::text=%s))"
            )
            params.extend((filters.gate_outcome, filters.gate_outcome))
        if filters and filters.minimum_known_cost is not None:
            clauses.append(actual_cost_sql + ">=%s")
            params.append(filters.minimum_known_cost)
        if filters and filters.maximum_known_cost is not None:
            clauses.append(actual_cost_sql + "<=%s")
            params.append(filters.maximum_known_cost)
        if filters and filters.minimum_possible_cost is not None:
            clauses.append(possible_cost_sql + ">=%s")
            params.append(filters.minimum_possible_cost)
        if filters and filters.maximum_possible_cost is not None:
            clauses.append(possible_cost_sql + "<=%s")
            params.append(filters.maximum_possible_cost)
        if filters and filters.feedback_label:
            clauses.append(
                "EXISTS (SELECT 1 FROM evaluation_feedback ef WHERE ef.run_id=evaluation_run.run_id "
                "AND ef.label=%s AND ef.actor_type='human' AND NOT EXISTS "
                "(SELECT 1 FROM evaluation_feedback replacement WHERE replacement.supersedes=ef.feedback_id))"
            )
            params.append(filters.feedback_label.value)
        if filters and filters.preferred is not None:
            preference_sql = (
                "EXISTS (SELECT 1 FROM evaluation_feedback ef "
                "WHERE ef.scope='comparison' AND ef.actor_type='human' "
                "AND ef.response->>'preferred_run_id'=evaluation_run.run_id "
                "AND NOT EXISTS (SELECT 1 FROM evaluation_feedback replacement "
                "WHERE replacement.supersedes=ef.feedback_id))"
            )
            clauses.append(preference_sql if filters.preferred else "NOT " + preference_sql)
        where = "WHERE " + " AND ".join(clauses)
        sort_expressions = {
            "created_at": "evaluation_run.created_at",
            "duration": duration_sql,
            "known_cost": actual_cost_sql,
            "possible_cost": possible_cost_sql,
            "fit": score_sql("fit"),
            "evidence_strength": score_sql("evidence_strength"),
            "capacity": score_sql("capacity_norm"),
            "completeness": score_sql("completeness"),
        }
        sort_by = filters.sort_by if filters else "created_at"
        if sort_by not in HISTORY_SORT_KEYS:
            raise ValueError(f"unsupported history sort key: {sort_by}")
        descending = not filters or filters.descending
        direction = history_order_direction(descending)
        if cursor is not None:
            cursor_value, cursor_run_id = cursor
            cursor_operator = history_cursor_operator(descending)
            expression = sort_expressions[sort_by]
            if cursor_value is None:
                where += (
                    f" AND ({expression} IS NULL AND evaluation_run.run_id {cursor_operator} %s)"
                )
                params.append(cursor_run_id)
            else:
                where += (
                    f" AND ({expression} IS NULL OR ({expression} IS NOT NULL AND ("
                    f"{expression} {cursor_operator} %s OR "
                    f"({expression} = %s AND evaluation_run.run_id {cursor_operator} %s))))"
                )
                params.extend((cursor_value, cursor_value, cursor_run_id))
        params.append(limit)
        projection_sql = """
            WITH RECURSIVE call_summary AS (
                SELECT run_id,
                       COALESCE(sum(cost) FILTER (
                           WHERE outcome NOT IN ('intended','provider_outcome_unknown')), 0) AS actual_cost,
                       COALESCE(sum(GREATEST(cost, possible_cost_high)) FILTER (
                           WHERE outcome='provider_outcome_unknown'), 0) AS possible_cost,
                       array_agg(model ORDER BY stage,attempt,provider_attempt_ordinal,call_id)
                           FILTER (WHERE model IS NOT NULL AND outcome <> 'intended') AS actual_models
                  FROM evaluation_provider_call
                 GROUP BY run_id
            ), lineage(root_run_id, source_run_id) AS (
                SELECT run_id, derived_from
                  FROM evaluation_run
                 WHERE derived_from IS NOT NULL
                   AND mode IN ('reuse','rerender','replay')
                UNION ALL
                SELECT lineage.root_run_id, parent.derived_from
                  FROM lineage
                  JOIN evaluation_run parent ON parent.run_id=lineage.source_run_id
                 WHERE parent.derived_from IS NOT NULL
            ), inherited_summary AS (
                SELECT lineage.root_run_id,
                       COALESCE(sum(call_summary.actual_cost), 0) AS inherited_cost
                  FROM lineage
                  LEFT JOIN call_summary ON call_summary.run_id=lineage.source_run_id
                 GROUP BY lineage.root_run_id
            )
        """
        rows = self._fetchall(
            f"{projection_sql} SELECT evaluation_run.*,seed.subject_id,subject.display_name AS subject_label,"  # nosec B608
            "job.job_id AS summary_job_id,job.run_id AS summary_job_run_id,"
            "job.state AS summary_job_state,job.sequence AS summary_job_sequence,"
            "job.lease_owner AS summary_job_lease_owner,job.lease_expires_at AS summary_job_lease_expires_at,"
            "job.cancel_requested_at AS summary_job_cancel_requested_at,"
            "job.possible_cost AS summary_job_possible_cost,job.created_at AS summary_job_created_at,"
            "job.updated_at AS summary_job_updated_at,"
            "COALESCE(call_summary.actual_cost,0) AS summary_actual_cost,"
            "COALESCE(call_summary.possible_cost,0) AS summary_possible_cost,"
            "call_summary.actual_models AS summary_actual_models,"
            "COALESCE(inherited_summary.inherited_cost,0) AS summary_inherited_cost "
            f"FROM evaluation_run {joins} "
            "LEFT JOIN evaluation_job job ON job.run_id=evaluation_run.run_id "
            "LEFT JOIN call_summary ON call_summary.run_id=evaluation_run.run_id "
            "LEFT JOIN inherited_summary ON inherited_summary.root_run_id=evaluation_run.run_id "
            f"{where} ORDER BY {sort_expressions[sort_by]} {direction} NULLS LAST,"
            f"evaluation_run.run_id {direction} LIMIT %s",
            params,
        )
        summaries: list[EvaluationRunSummary] = []
        for row in rows:
            job = None
            if row["summary_job_id"] is not None:
                job = EvaluationJob.model_validate(
                    {
                        "job_id": row["summary_job_id"],
                        "run_id": row["summary_job_run_id"],
                        "state": row["summary_job_state"],
                        "sequence": row["summary_job_sequence"],
                        "lease_owner": row["summary_job_lease_owner"],
                        "lease_expires_at": row["summary_job_lease_expires_at"],
                        "cancel_requested_at": row["summary_job_cancel_requested_at"],
                        "possible_cost": row["summary_job_possible_cost"],
                        "created_at": row["summary_job_created_at"],
                        "updated_at": row["summary_job_updated_at"],
                    }
                )
            summaries.append(
                project_evaluation_run_summary_values(
                    run=self._evaluation_run_from_row(row),
                    job=job,
                    actual_cost=Money(row["summary_actual_cost"]),
                    possible_cost=Money(row["summary_possible_cost"]),
                    actual_models=tuple(
                        ModelRef(model) for model in (row["summary_actual_models"] or ())
                    ),
                    inherited_cost=Money(row["summary_inherited_cost"]),
                    subject_id=EvaluationSubjectId(row["subject_id"]),
                    subject_label=row["subject_label"],
                )
            )
        return summaries

    def archive_evaluation_run(self, run_id: EvaluationRunId) -> None:
        row = self._fetchone("SELECT state FROM evaluation_run WHERE run_id=%s", (run_id,))
        if row is None:
            raise KeyError(run_id)
        if not is_terminal_evaluation_state(row["state"]):
            raise ValueError("only terminal evaluation runs may be archived")
        with self._write("orchestrator"):
            updated = self._conn.execute(
                """UPDATE evaluation_run SET state='archived',archived_at=now()
                   WHERE run_id=%s AND state <> 'archived'""",
                (run_id,),
            )
            if updated.rowcount != 1:
                raise ValueError("only terminal evaluation runs may be archived")

    def comparison_detail(
        self, comparison: EvaluationComparisonId
    ) -> EvaluationComparisonDetail | None:
        row = self._fetchone(
            "SELECT * FROM evaluation_comparison WHERE comparison_id=%s", (comparison,)
        )
        if row is None:
            return None
        model = EvaluationComparison.model_validate(row)
        details = tuple(
            detail for run_id in model.run_ids if (detail := self.run_detail(run_id)) is not None
        )
        return EvaluationComparisonDetail(comparison=model, runs=details)
