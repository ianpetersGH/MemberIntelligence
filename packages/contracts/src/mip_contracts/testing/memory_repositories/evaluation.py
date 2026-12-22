# ruff: noqa: F401, F403, F405, F811
"""Evaluation execution and history repository."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .. import memory_store as _facade
from ._base import *  # noqa: F401,F403

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


def _now() -> datetime:
    return _facade._now()


class EvaluationRepo(_InMemoryBase):
    """Mechanical EvaluationRepo mixin; state and transaction ownership remain on the facade."""

    def create_subject(self, subject: EvaluationSubject) -> EvaluationSubjectId:
        if subject.subject_id in self.evaluation_subjects:
            raise ValueError("evaluation subject already exists")
        self.evaluation_subjects[subject.subject_id] = subject
        return subject.subject_id

    def append_seed_revision(self, revision: SeedRevision) -> SeedRevisionId:
        if revision.candidate_effect_id is not None:
            self._first_party_state()
            with self._first_party_lock:
                if not self.candidate_admission_allowed(revision.candidate_effect_id):
                    raise ValueError("canonical candidate admission is not currently spendable")
                return self._append_seed_revision(revision)
        return self._append_seed_revision(revision)

    def _append_seed_revision(self, revision: SeedRevision) -> SeedRevisionId:
        if revision.research_seed_json != canonical_research_seed_json(revision.research_seed):
            raise ValueError("research_seed_json must match canonical research seed")
        if revision.content_hash != seed_revision_content_hash(
            identity=revision.identity,
            assertions=revision.assertions,
            research_seed=revision.research_seed,
            candidate_effect_id=revision.candidate_effect_id,
        ):
            raise ValueError("seed revision content hash does not match canonical content")
        if revision.subject_id not in self.evaluation_subjects:
            raise ValueError("evaluation seed revision needs a subject")
        prior = [
            item.version
            for item in self.seed_revisions.values()
            if item.subject_id == revision.subject_id
        ]
        if revision.version != (max(prior, default=0) + 1):
            raise ValueError("seed revision version must append exactly one")
        if revision.version > 1:
            predecessor = next(
                item
                for item in self.seed_revisions.values()
                if item.subject_id == revision.subject_id and item.version == revision.version - 1
            )
            if revision.supersedes_seed_revision_id != predecessor.revision_id:
                raise ValueError("a revised seed must link to the prior immutable revision")
        if any(
            item.subject_id == revision.subject_id and item.content_hash == revision.content_hash
            for item in self.seed_revisions.values()
        ):
            raise ValueError("seed revision content hash already exists for subject")
        self.seed_revisions[revision.revision_id] = revision
        return revision.revision_id

    def seed_revision(self, revision: SeedRevisionId) -> SeedRevision | None:
        return self.seed_revisions.get(revision)

    def seed_revisions_for_subject(self, subject: EvaluationSubjectId) -> list[SeedRevision]:
        return sorted(
            (item for item in self.seed_revisions.values() if item.subject_id == subject),
            key=lambda item: item.version,
        )

    def next_seed_revision_version(self, subject: EvaluationSubjectId) -> int:
        return (
            max(
                (
                    item.version
                    for item in self.seed_revisions.values()
                    if item.subject_id == subject
                ),
                default=0,
            )
            + 1
        )

    def create_experiment(self, experiment: EvaluationExperiment) -> ExperimentId:
        if experiment.subject_id not in self.evaluation_subjects:
            raise ValueError("evaluation experiment needs a subject")
        self.evaluation_experiments[experiment.experiment_id] = experiment
        return experiment.experiment_id

    def create_evaluation_run(self, run: EvaluationRun) -> EvaluationRunId:
        if run.state.value != "created" or run.seed_revision_id not in self.seed_revisions:
            raise ValueError("a new evaluation run needs an existing seed revision")
        if run.run_id in self.evaluation_runs:
            raise ValueError("evaluation run already exists")
        self.evaluation_runs[run.run_id] = run
        return run.run_id

    def evaluation_run_for_request(
        self, preflight_fingerprint: str, request_hash: str
    ) -> EvaluationRunId | None:
        return next(
            (
                run.run_id
                for run in self.evaluation_runs.values()
                if run.preflight_fingerprint == preflight_fingerprint
                and run.request_hash == request_hash
            ),
            None,
        )

    def queue_evaluation(
        self,
        run: EvaluationRun,
        job: EvaluationJob,
        preflight_fingerprint: str | None = None,
        request_hash: str | None = None,
    ) -> EvaluationRunId:
        """Install a run, job, and first lifecycle event as one in-memory unit of work."""
        if job.candidate_effect_id is not None:
            self._first_party_state()
            with self._first_party_lock:
                if not self.candidate_admission_allowed(job.candidate_effect_id):
                    raise ValueError("canonical candidate admission is no longer spendable")
                return self._queue_evaluation_unlocked(
                    run, job, preflight_fingerprint, request_hash
                )
        return self._queue_evaluation_unlocked(run, job, preflight_fingerprint, request_hash)

    def _queue_evaluation_unlocked(
        self,
        run: EvaluationRun,
        job: EvaluationJob,
        preflight_fingerprint: str | None,
        request_hash: str | None,
    ) -> EvaluationRunId:
        seed = self.seed_revisions.get(run.seed_revision_id)
        if seed is None or seed.candidate_effect_id != job.candidate_effect_id:
            raise ValueError(
                "canonical candidate effect must match the immutable evaluation seed binding"
            )
        fingerprint = preflight_fingerprint or run.preflight_fingerprint
        if fingerprint != run.preflight_fingerprint:
            raise ValueError("queue preflight fingerprint does not match the evaluation run")
        request_hash = request_hash or run.request_hash
        if request_hash is not None and run.request_hash not in {None, request_hash}:
            raise ValueError("queue request hash does not match the evaluation run")
        if request_hash is not None:
            for existing in self.evaluation_runs.values():
                if (
                    existing.preflight_fingerprint == fingerprint
                    and existing.request_hash == request_hash
                ):
                    return existing.run_id
        if (
            run.state is not EvaluationRunState.created
            or job.state is not EvaluationJobState.queued
        ):
            raise ValueError("queue_evaluation requires a created run and queued job")
        if run.seed_revision_id not in self.seed_revisions:
            raise ValueError("a queued evaluation run needs an existing seed revision")
        if job.run_id != run.run_id or run.run_id in self.evaluation_runs:
            raise ValueError("queue_evaluation run identity is already persisted")
        if any(existing.run_id == job.run_id for existing in self.evaluation_jobs.values()):
            raise ValueError("evaluation run already has a job")
        sequence = self._next_evaluation_sequence()
        queued_job = job.model_copy(update={"sequence": sequence})
        queued_run = run.model_copy(update={"request_hash": request_hash})
        event = EvaluationJobEvent(
            event_id=EvaluationJobEventId(str(uuid4())),
            job_id=queued_job.job_id,
            run_id=queued_run.run_id,
            state=EvaluationJobState.queued,
            at=_now(),
        )
        # Build first, install last.  No helper call below can expose a half-installed
        # aggregate to a fault-injection proxy.
        new_runs = dict(self.evaluation_runs)
        new_jobs = dict(self.evaluation_jobs)
        new_events = list(self.evaluation_job_events)
        new_runs[queued_run.run_id] = queued_run.model_copy(
            update={"state": EvaluationRunState.queued}
        )
        new_jobs[queued_job.job_id] = queued_job
        new_events.append(event)
        self.evaluation_runs = new_runs
        self.evaluation_jobs = new_jobs
        self.evaluation_job_events = new_events
        return queued_run.run_id

    def attach_evaluation_sandbox(self, sandbox: EvaluationSandbox) -> None:
        run = self.evaluation_runs[sandbox.run_id]
        if run.sandbox is not None:
            raise ValueError("an evaluation sandbox may be attached exactly once")
        self.evaluation_runs[sandbox.run_id] = run.model_copy(update={"sandbox": sandbox})

    def submit_evaluation_job(self, job: EvaluationJob) -> EvaluationJobId:
        if job.candidate_effect_id is not None:
            self._first_party_state()
            with self._first_party_lock:
                if not self.candidate_admission_allowed(job.candidate_effect_id):
                    raise ValueError("canonical candidate admission is no longer spendable")
                return self._submit_evaluation_job_unlocked(job)
        return self._submit_evaluation_job_unlocked(job)

    def _submit_evaluation_job_unlocked(self, job: EvaluationJob) -> EvaluationJobId:
        run = self.evaluation_runs[job.run_id]
        seed = self.seed_revisions.get(run.seed_revision_id)
        if seed is None or seed.candidate_effect_id != job.candidate_effect_id:
            raise ValueError(
                "canonical candidate effect must match the immutable evaluation seed binding"
            )
        if run.state.value != "created" or job.state.value != "queued":
            raise ValueError("only a created run can receive a queued job")
        if any(row.run_id == job.run_id for row in self.evaluation_jobs.values()):
            raise ValueError("evaluation run already has a job")
        sequence = self._next_evaluation_sequence()
        queued = job.model_copy(update={"sequence": sequence})
        self.evaluation_jobs[queued.job_id] = queued
        self.evaluation_runs[job.run_id] = run.model_copy(
            update={"state": EvaluationRunState.queued}
        )
        self.record_evaluation_job_event(
            EvaluationJobEvent(
                event_id=EvaluationJobEventId(str(uuid4())),
                job_id=queued.job_id,
                run_id=job.run_id,
                state=EvaluationJobState.queued,
                at=_now(),
            )
        )
        return queued.job_id

    def recover_orphaned_evaluation_runs(self) -> tuple[EvaluationRunId, ...]:
        recovered: list[EvaluationRunId] = []
        for run in tuple(self.evaluation_runs.values()):
            if run.state is not EvaluationRunState.created:
                continue
            if any(job.run_id == run.run_id for job in self.evaluation_jobs.values()):
                continue
            self.evaluation_runs[run.run_id] = run.model_copy(
                update={
                    "state": EvaluationRunState.failed,
                    "failure_reason": "orphaned_submission",
                }
            )
            self._record_audit(
                "orchestrator", "recover:orphaned_submission", "evaluation_run", str(run.run_id)
            )
            logger.warning("recovered orphaned evaluation run %s", run.run_id)
            recovered.append(run.run_id)
        return tuple(recovered)

    def claim_evaluation_job(self, worker_id: str, lease_seconds: int) -> EvaluationJob | None:
        self._first_party_state()
        with self._first_party_lock:
            now = _now()
            candidates = sorted(self.evaluation_jobs.values(), key=lambda item: item.sequence)
            job = next((item for item in candidates if item.state.value == "queued"), None)
            while (
                job is not None
                and job.candidate_effect_id is not None
                and not self.candidate_admission_allowed(job.candidate_effect_id)
            ):
                self.evaluation_jobs[job.job_id] = job.model_copy(
                    update={"state": EvaluationJobState.cancelled, "updated_at": now}
                )
                self.evaluation_runs[job.run_id] = self.evaluation_runs[job.run_id].model_copy(
                    update={
                        "state": EvaluationRunState.cancelled,
                        "failure_reason": "canonical_candidate_no_longer_spendable",
                    }
                )
                self.record_evaluation_job_event(
                    EvaluationJobEvent(
                        event_id=EvaluationJobEventId(str(uuid4())),
                        job_id=job.job_id,
                        run_id=job.run_id,
                        state=EvaluationJobState.cancelled,
                        detail={"reason": "canonical_candidate_no_longer_spendable"},
                        at=now,
                    )
                )
                job = next(
                    (
                        item
                        for item in candidates
                        if self.evaluation_jobs[item.job_id].state.value == "queued"
                    ),
                    None,
                )
            if job is None:
                return None
            # Persisting the lease and event is the in-memory spend-authorization
            # boundary; no worker can dispatch a provider call before this returns.
            leased = job.model_copy(
                update={
                    "state": EvaluationJobState.leased,
                    "lease_owner": worker_id,
                    "lease_expires_at": now + timedelta(seconds=lease_seconds),
                    "updated_at": now,
                }
            )
            self.evaluation_jobs[job.job_id] = leased
            self.evaluation_runs[job.run_id] = self.evaluation_runs[job.run_id].model_copy(
                update={"state": EvaluationRunState.leased}
            )
            self.record_evaluation_job_event(
                EvaluationJobEvent(
                    event_id=EvaluationJobEventId(str(uuid4())),
                    job_id=job.job_id,
                    run_id=job.run_id,
                    state=EvaluationJobState.leased,
                    detail={"worker_id": worker_id, "candidate_effect_id": job.candidate_effect_id},
                    at=now,
                )
            )
            return leased

    def heartbeat_evaluation_job(
        self, job_id: EvaluationJobId, worker_id: str, lease_seconds: int
    ) -> None:
        job = self.evaluation_jobs[job_id]
        if job.lease_owner != worker_id or job.state.value not in {"leased", "running"}:
            raise ValueError("evaluation job lease is not owned by this worker")
        self.evaluation_jobs[job_id] = job.model_copy(
            update={"lease_expires_at": _now() + timedelta(seconds=lease_seconds)}
        )

    def start_evaluation_job(self, job_id: EvaluationJobId, worker_id: str) -> None:
        job = self.evaluation_jobs[job_id]
        if job.state.value != "leased" or job.lease_owner != worker_id:
            raise ValueError("evaluation job cannot start without its lease")
        running = job.model_copy(update={"state": EvaluationJobState.running, "updated_at": _now()})
        self.evaluation_jobs[job_id] = running
        self.evaluation_runs[job.run_id] = self.evaluation_runs[job.run_id].model_copy(
            update={"state": EvaluationRunState.running}
        )
        self.record_evaluation_job_event(
            EvaluationJobEvent(
                event_id=EvaluationJobEventId(str(uuid4())),
                job_id=job.job_id,
                run_id=job.run_id,
                state=EvaluationJobState.running,
                detail={"worker_id": worker_id},
                at=_now(),
            )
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
        if EvaluationJobState(state) not in JOB_TERMINAL_STATES:
            raise ValueError("evaluation job terminal state required")
        job = self.evaluation_jobs[job_id]
        if job.lease_owner != worker_id:
            raise ValueError("only owning worker may finish job")
        done = job.model_copy(
            update={
                "state": EvaluationJobState(state),
                "lease_owner": None,
                "lease_expires_at": None,
                "updated_at": _now(),
            }
        )
        self.evaluation_jobs[job_id] = done
        resolved_run_state = EvaluationRunState(run_state or state)
        self.record_evaluation_job_event(
            EvaluationJobEvent(
                event_id=EvaluationJobEventId(str(uuid4())),
                job_id=job.job_id,
                run_id=job.run_id,
                state=EvaluationJobState(state),
                detail=detail or {},
                at=_now(),
            )
        )
        self.evaluation_runs[job.run_id] = self.evaluation_runs[job.run_id].model_copy(
            update={"state": resolved_run_state}
        )

    def request_evaluation_cancel(self, run_id: EvaluationRunId) -> None:
        job = next(row for row in self.evaluation_jobs.values() if row.run_id == run_id)
        if job.state.value == "queued":
            self.evaluation_jobs[job.job_id] = job.model_copy(
                update={"state": EvaluationJobState.cancelled, "cancel_requested_at": _now()}
            )
            self.evaluation_runs[run_id] = self.evaluation_runs[run_id].model_copy(
                update={"state": EvaluationRunState.cancelled}
            )
            self.record_evaluation_job_event(
                EvaluationJobEvent(
                    event_id=EvaluationJobEventId(str(uuid4())),
                    job_id=job.job_id,
                    run_id=run_id,
                    state=EvaluationJobState.cancelled,
                    detail={"cancelled_before_lease": True},
                    at=_now(),
                )
            )
        elif job.state.value in {"leased", "running"}:
            self.evaluation_jobs[job.job_id] = job.model_copy(
                update={"cancel_requested_at": _now()}
            )

    def evaluation_cancel_requested(self, job_id: EvaluationJobId) -> bool:
        return self.evaluation_jobs[job_id].cancel_requested_at is not None

    def record_evaluation_stage(self, event: EvaluationStageEvent) -> EvaluationStageEventId:
        if event.run_id not in self.evaluation_runs:
            raise ValueError("stage needs an evaluation run")
        same_attempt = [
            row
            for row in self.evaluation_stages
            if (row.run_id, row.stage, row.attempt) == (event.run_id, event.stage, event.attempt)
        ]
        if event.state.value == "running" and any(
            row.state.value == "running" for row in same_attempt
        ):
            raise ValueError("a stage attempt has exactly one start event")
        if event.state.value not in {"pending", "running"} and any(
            row.state.value not in {"pending", "running"} for row in same_attempt
        ):
            raise ValueError("a stage attempt has exactly one terminal event")
        self.evaluation_stages.append(event)
        return event.event_id

    def record_evaluation_job_event(self, event: EvaluationJobEvent) -> EvaluationJobEventId:
        if event.job_id not in self.evaluation_jobs or event.run_id not in self.evaluation_runs:
            raise ValueError("job lifecycle event requires its durable job and run")
        if any(row.event_id == event.event_id for row in self.evaluation_job_events):
            raise ValueError("job lifecycle events are immutable appends")
        self.evaluation_job_events.append(event)
        return event.event_id

    def record_provider_call_attempt(self, attempt: ProviderCallAttempt) -> ProviderCallId:
        existing = next(
            (row for row in self.provider_call_attempts if row.call_id == attempt.call_id), None
        )
        if existing is None:
            self.provider_call_attempts.append(attempt)
        elif existing.outcome.value == "intended" and attempt.outcome.value != "intended":
            self.provider_call_attempts[self.provider_call_attempts.index(existing)] = attempt
        else:
            raise ValueError("provider attempts allow only intended to terminal transition")
        return attempt.call_id

    def append_artifact_lineage(self, artifact: ArtifactLineage) -> None:
        self.evaluation_artifacts.append(artifact)

    def create_comparison(self, comparison: EvaluationComparison) -> EvaluationComparisonId:
        if any(run not in self.evaluation_runs for run in comparison.run_ids):
            raise ValueError("comparison must name persisted runs")
        self.evaluation_comparisons[comparison.comparison_id] = comparison
        return comparison.comparison_id

    def compare_runs(
        self, run_ids: tuple[EvaluationRunId, ...], *, varied_dimension: str = "profile"
    ) -> EvaluationComparison:
        if len(run_ids) < 2 or len(set(run_ids)) != len(run_ids):
            raise ValueError("a comparison needs two or more distinct run IDs")
        runs = [self.evaluation_runs.get(run_id) for run_id in run_ids]
        if any(run is None for run in runs):
            raise ValueError("comparison must name persisted runs")
        persisted_runs = [run for run in runs if run is not None]
        controlled, changed_dimensions = classify_comparison_runs(
            persisted_runs, varied_dimension=varied_dimension
        )
        comparison = EvaluationComparison(
            comparison_id=EvaluationComparisonId(self._next("comparison")),
            run_ids=run_ids,
            varied_dimension=varied_dimension,
            controlled=controlled,
            changed_dimensions=changed_dimensions,
            created_at=_now(),
        )
        self.create_comparison(comparison)
        return comparison

    def append_feedback(self, feedback: FeedbackRecord) -> FeedbackId:
        if feedback.feedback_id in self.evaluation_feedback:
            raise ValueError("feedback is append-only")
        if feedback.run_id is not None and feedback.run_id not in self.evaluation_runs:
            raise ValueError("feedback run target does not exist")
        if (
            feedback.comparison_id is not None
            and feedback.comparison_id not in self.evaluation_comparisons
        ):
            raise ValueError("feedback comparison target does not exist")
        if feedback.scope.value == "claim":
            claim = next(
                (
                    claim
                    for research in self.research_runs.values()
                    if research.evaluation_run_id == feedback.run_id
                    for claim in research.claims
                    if str(claim.claim_id) == feedback.claim_id
                ),
                None,
            )
            if claim is None:
                raise ValueError(
                    "feedback claim target does not belong to the named evaluation run"
                )
        if feedback.scope.value == "stage" and not any(
            stage.run_id == feedback.run_id and stage.stage == feedback.stage
            for stage in self.evaluation_stages
        ):
            raise ValueError("feedback stage target does not belong to the named evaluation run")
        if feedback.supersedes is not None:
            prior = self.evaluation_feedback.get(feedback.supersedes)
            if prior is None or (
                prior.scope,
                prior.rubric_version,
                prior.run_id,
                prior.comparison_id,
                prior.claim_id,
                prior.stage,
            ) != (
                feedback.scope,
                feedback.rubric_version,
                feedback.run_id,
                feedback.comparison_id,
                feedback.claim_id,
                feedback.stage,
            ):
                raise ValueError("feedback supersession must retain target, scope, and rubric")
        self.evaluation_feedback[feedback.feedback_id] = feedback
        return feedback.feedback_id

    def link_evaluation_correction(self, link: EvaluationCorrectionLink) -> None:
        if link.run_id not in self.evaluation_runs:
            raise ValueError("correction link needs an evaluation run")
        if not any(
            research.evaluation_run_id == link.run_id
            and any(str(claim.claim_id) == link.claim_id for claim in research.claims)
            for research in self.research_runs.values()
        ):
            raise ValueError("correction claim does not belong to the named evaluation run")
        if link.derived_run_id is not None and link.derived_run_id not in self.evaluation_runs:
            raise ValueError("correction link derived run does not exist")
        if link not in self.evaluation_corrections:
            self.evaluation_corrections.append(link)

    def resolve_correction_target(
        self, run_id: EvaluationRunId, claim_id: str, render_id: RenderId
    ) -> dict[str, Any]:
        source = self.run_detail(run_id)
        if source is None:
            raise ValueError("source evaluation run does not exist")
        claim = next(
            (claim for claim in source.research_claims if str(claim.get("claim_id")) == claim_id),
            None,
        )
        if claim is None:
            raise ValueError(f"claim {claim_id} does not belong to evaluation run {run_id}")
        research = next(
            (
                item
                for item in self.research_runs.values()
                if item.evaluation_run_id == run_id
                and any(str(candidate.claim_id) == claim_id for candidate in item.claims)
            ),
            None,
        )
        render = self.renders.get(render_id)
        if research is None or render is None:
            raise ValueError("correction claim/render ownership chain is incomplete")
        doc, _status = render
        if doc.evaluation_run_id != run_id:
            raise ValueError("correction render does not belong to the named evaluation run")
        if doc.household != research.household_id:
            raise ValueError("correction render and claim belong to different households")
        if claim.get("mapped_slot") is None:
            raise ValueError(f"claim {claim_id} is not mapped to a slot")
        slot = self.slots.get((research.household_id, str(claim["mapped_slot"])))
        if slot is None:
            raise ValueError("correction target slot does not belong to the claim household")
        return {
            "claim": claim,
            "household_id": research.household_id,
            "target_slot": str(claim["mapped_slot"]),
            "old_value": slot.model_dump(mode="json"),
        }

    def record_correction_intent(self, intent: EvaluationCorrectionIntent) -> str:
        if intent.intent_id in self.evaluation_correction_intents:
            existing = self.evaluation_correction_intents[intent.intent_id]
            if existing != intent:
                raise ValueError("correction intent ID is already bound to another correction")
            return intent.intent_id
        self.resolve_correction_target(intent.run_id, intent.claim_id, intent.render_id)
        if intent.derived_run_id is not None and intent.derived_run_id not in self.evaluation_runs:
            raise ValueError("correction intent names an unknown derived run")
        self.evaluation_correction_intents[intent.intent_id] = intent
        return intent.intent_id

    def correction_intent(self, intent_id: str) -> EvaluationCorrectionIntent | None:
        return self.evaluation_correction_intents.get(intent_id)

    def update_correction_intent(
        self,
        intent_id: str,
        *,
        state: str,
        correction_ref: str | None = None,
        derived_run_id: EvaluationRunId | None = None,
        reason: str | None = None,
    ) -> EvaluationCorrectionIntent:
        current = self.evaluation_correction_intents.get(intent_id)
        if current is None:
            raise ValueError("correction intent does not exist")
        updated = current.model_copy(
            update={
                "state": state,
                "correction_ref": correction_ref or current.correction_ref,
                "derived_run_id": derived_run_id or current.derived_run_id,
                "reason": reason or current.reason,
                "updated_at": _now(),
            }
        )
        self.evaluation_correction_intents[intent_id] = updated
        return updated

    def apply_correction_mutation(self, intent_id: str) -> str:
        intent = self.evaluation_correction_intents.get(intent_id)
        if intent is None:
            raise ValueError("correction intent does not exist")
        if intent.state in {"mutated", "queued", "linked", "completed"}:
            return intent.correction_ref or f"correction-{intent.intent_id}"
        target = self.resolve_correction_target(intent.run_id, intent.claim_id, intent.render_id)
        slot = self.slots[(target["household_id"], target["target_slot"])]
        if slot.state is not SlotState.UNKNOWN or slot.fact_ref is not None:
            self.correct(
                target["household_id"],
                target["target_slot"],
                reason=intent.correction.note or f"correction {intent.intent_id}",
            )
        correction_ref = intent.correction_ref or f"correction-{intent.intent_id}"
        self.update_correction_intent(intent_id, state="mutated", correction_ref=correction_ref)
        return correction_ref

    def correction_intents_needing_recovery(self) -> tuple[EvaluationCorrectionIntent, ...]:
        return tuple(
            intent
            for intent in self.evaluation_correction_intents.values()
            if intent.state not in {"completed", "abandoned"}
        )

    def run_detail(self, run: EvaluationRunId) -> EvaluationRunDetail | None:
        item = self.evaluation_runs.get(run)
        if item is None:
            return None
        job = next((row for row in self.evaluation_jobs.values() if row.run_id == run), None)
        job_events = tuple(row for row in self.evaluation_job_events if row.run_id == run)
        stages = tuple(row for row in self.evaluation_stages if row.run_id == run)
        calls = tuple(row for row in self.provider_call_attempts if row.run_id == run)
        artifacts = tuple(row for row in self.evaluation_artifacts if row.run_id == run)
        research_run_ids = tuple(
            row.run_id for row in self.research_runs.values() if row.evaluation_run_id == run
        )
        scores = tuple(row for row in self.scores if row.evaluation_run_id == run)
        render_ids = tuple(
            RenderId(artifact.artifact_id)
            for artifact in artifacts
            if artifact.kind.value == "dossier"
        )
        actual = sum(
            (
                row.cost
                for row in calls
                if row.outcome.value not in {"intended", "provider_outcome_unknown"}
            ),
            0,
        )
        possible = sum(
            (
                max(row.cost, row.possible_cost_high)
                for row in calls
                if row.outcome.value == "provider_outcome_unknown"
            ),
            0,
        )
        inherited = 0
        if item.mode.value in {"reuse", "rerender", "replay"} and item.derived_from:
            source = self.run_detail(item.derived_from)
            if source is not None:
                inherited = source.actual_cost + source.inherited_cost
        return EvaluationRunDetail(
            run=item,
            job=job,
            actual_cost=actual,
            inherited_cost=inherited,
            possible_cost=possible,
            actual_models=tuple(dict.fromkeys(row.model for row in calls if row.model is not None)),
            job_events=job_events,
            stages=stages,
            calls=calls,
            artifacts=artifacts,
            research_run_ids=research_run_ids,
            score_count=len(scores),
            render_ids=render_ids,
            research_claims=tuple(
                claim.model_dump(mode="json")
                for research in self.research_runs.values()
                if research.evaluation_run_id == run
                for claim in research.claims
            ),
            evidence_records=(
                self.evidence_records_for(item.sandbox.household_id)
                if item.sandbox is not None
                else ()
            ),
            slot_values=tuple(
                slot.model_dump(mode="json")
                for slot in self.slots.values()
                if item.sandbox is not None and slot.household_id == item.sandbox.household_id
            ),
            scores=tuple(row.model_dump(mode="json") for row in scores),
            gate_proofs=tuple(
                proof.model_dump(mode="json")
                for render_id, proof in self.render_gate_proofs.items()
                if render_id in {artifact.artifact_id for artifact in artifacts}
            ),
            dossiers=tuple(
                doc.model_dump(mode="json")
                for render_id, (doc, _status) in self.renders.items()
                if render_id in set(render_ids)
            ),
            feedback=tuple(row for row in self.evaluation_feedback.values() if row.run_id == run),
            corrections=tuple(row for row in self.evaluation_corrections if row.run_id == run),
            integrity={
                "job": job is not None,
                "stages": bool(stages),
                "artifacts": bool(artifacts),
            },
        )

    def history(
        self,
        *,
        limit: int = 50,
        cursor: tuple[Any, EvaluationRunId] | None = None,
        filters: EvaluationHistoryFilter | None = None,
    ) -> list[EvaluationRunSummary]:
        def latest_score(run_id: EvaluationRunId):
            matches = [row for row in self.scores if row.evaluation_run_id == run_id]
            return matches[-1] if matches else None

        calls_by_run = {
            run_id: tuple(row for row in self.provider_call_attempts if row.run_id == run_id)
            for run_id in self.evaluation_runs
        }
        jobs_by_run = {job.run_id: job for job in self.evaluation_jobs.values()}
        direct_summaries = {
            run_id: project_evaluation_run_summary(
                run=run,
                job=jobs_by_run.get(run_id),
                calls=calls_by_run[run_id],
            )
            for run_id, run in self.evaluation_runs.items()
        }
        inherited_cache: dict[EvaluationRunId, Money] = {}

        def inherited_cost(
            run_id: EvaluationRunId, visiting: set[EvaluationRunId] | None = None
        ) -> Money:
            if run_id in inherited_cache:
                return inherited_cache[run_id]
            visiting = set() if visiting is None else visiting
            if run_id in visiting:
                raise ValueError("evaluation run lineage contains a cycle")
            run = self.evaluation_runs[run_id]
            if run.mode.value not in {"reuse", "rerender", "replay"} or run.derived_from is None:
                inherited_cache[run_id] = Money(0)
                return Money(0)
            visiting.add(run_id)
            source = run.derived_from
            value = direct_summaries[source].actual_cost + inherited_cost(source, visiting)
            visiting.remove(run_id)
            inherited_cache[run_id] = Money(value)
            return Money(value)

        summary_by_run = {
            run_id: project_evaluation_run_summary(
                run=run,
                job=jobs_by_run.get(run_id),
                calls=calls_by_run[run_id],
                inherited_cost=inherited_cost(run_id),
            )
            for run_id, run in self.evaluation_runs.items()
        }
        duration_by_run = {
            run_id: (
                max(0, int((job.updated_at - job.created_at).total_seconds() * 1000))
                if job.created_at and job.updated_at
                else None
            )
            for run_id, job in jobs_by_run.items()
        }
        render_ids_by_run = {
            run_id: {
                render_id
                for render_id, (document, _status) in self.renders.items()
                if document.evaluation_run_id == run_id
            }
            for run_id in self.evaluation_runs
        }

        def sort_value(run: EvaluationRun):
            score = latest_score(run.run_id)
            field = filters.sort_by if filters else "created_at"
            values = {
                "created_at": run.created_at,
                "duration": duration_by_run.get(run.run_id),
                "known_cost": summary_by_run[run.run_id].actual_cost,
                "possible_cost": summary_by_run[run.run_id].possible_cost,
                "fit": score.fit if score else None,
                "evidence_strength": score.evidence_strength if score else None,
                "capacity": score.capacity_norm if score else None,
                "completeness": score.completeness if score else None,
            }
            return values[field], run.run_id

        descending = not filters or filters.descending
        rows = order_history_rows(
            (
                (value, run_id, run)
                for run in self.evaluation_runs.values()
                for value, run_id in (sort_value(run),)
            ),
            descending=descending,
        )
        result: list[EvaluationRunSummary] = []
        current_feedback_rows = current_feedback(self.evaluation_feedback.values())
        for run in rows:
            revision = self.seed_revisions[run.seed_revision_id]
            if run.archived_at is not None and not (filters and filters.include_archived):
                continue
            if filters and filters.subject_id and revision.subject_id != filters.subject_id:
                continue
            if filters and filters.run_id and run.run_id != filters.run_id:
                continue
            if filters and filters.experiment_id and run.experiment_id != filters.experiment_id:
                continue
            if (
                filters
                and filters.seed_revision_id
                and run.seed_revision_id != filters.seed_revision_id
            ):
                continue
            if filters and filters.state and run.state != filters.state:
                continue
            if filters and filters.mode and run.mode != filters.mode:
                continue
            if filters and filters.profile and run.snapshot.profile != filters.profile:
                continue
            if filters and filters.config_hash and run.snapshot.config_hash != filters.config_hash:
                continue
            if (
                filters
                and filters.code_version
                and run.snapshot.code_version != filters.code_version
            ):
                continue
            if (
                filters
                and filters.score_version
                and run.snapshot.score_version != filters.score_version
            ):
                continue
            if (
                filters
                and filters.cache_generation
                and run.snapshot.cache_generation != filters.cache_generation
            ):
                continue
            if (
                filters
                and filters.prompt_version
                and filters.prompt_version not in run.snapshot.prompt_versions.values()
            ):
                continue
            if (
                filters
                and filters.cache_outcome
                and not any(
                    stage.run_id == run.run_id and stage.cache_outcome == filters.cache_outcome
                    for stage in self.evaluation_stages
                )
            ):
                continue
            if (
                filters
                and filters.reused_source_run_id
                and run.derived_from != filters.reused_source_run_id
            ):
                continue
            if (
                filters
                and filters.created_after
                and (run.created_at or _EPOCH) < filters.created_after
            ):
                continue
            if (
                filters
                and filters.created_before
                and (run.created_at or _EPOCH) > filters.created_before
            ):
                continue
            if filters and filters.actual_model:
                actual = {
                    call.model
                    for call in self.provider_call_attempts
                    if call.run_id == run.run_id
                    and call.outcome.value != "intended"
                    and (filters.actual_task is None or call.task == filters.actual_task)
                }
                if filters.actual_model not in actual:
                    continue
            elif (
                filters
                and filters.actual_task
                and not any(
                    call.run_id == run.run_id
                    and call.task == filters.actual_task
                    and call.outcome.value != "intended"
                    for call in self.provider_call_attempts
                )
            ):
                continue
            value, _ = sort_value(run)
            if not history_after_cursor(value, run.run_id, cursor, descending=descending):
                continue
            summary = summary_by_run[run.run_id]
            duration_ms = duration_by_run.get(run.run_id) or 0
            if (
                filters
                and filters.minimum_duration_ms is not None
                and duration_ms < filters.minimum_duration_ms
            ):
                continue
            if (
                filters
                and filters.maximum_duration_ms is not None
                and duration_ms > filters.maximum_duration_ms
            ):
                continue
            if (
                filters
                and filters.minimum_known_cost is not None
                and summary.actual_cost < filters.minimum_known_cost
            ):
                continue
            if (
                filters
                and filters.maximum_known_cost is not None
                and summary.actual_cost > filters.maximum_known_cost
            ):
                continue
            if (
                filters
                and filters.minimum_possible_cost is not None
                and summary.possible_cost < filters.minimum_possible_cost
            ):
                continue
            if (
                filters
                and filters.maximum_possible_cost is not None
                and summary.possible_cost > filters.maximum_possible_cost
            ):
                continue
            score = latest_score(run.run_id)
            score_filters = (
                ("fit", "fit"),
                ("evidence_strength", "evidence_strength"),
                ("capacity", "capacity_norm"),
                ("completeness", "completeness"),
            )
            rejected = False
            for public, attribute in score_filters:
                low = getattr(filters, f"minimum_{public}") if filters else None
                high = getattr(filters, f"maximum_{public}") if filters else None
                score_value = getattr(score, attribute) if score is not None else None
                if (low is not None and (score_value is None or score_value < low)) or (
                    high is not None and (score_value is None or score_value > high)
                ):
                    rejected = True
            if rejected or (
                filters and filters.tier and (score is None or score.tier.value != filters.tier)
            ):
                continue
            research = [
                row for row in self.research_runs.values() if row.evaluation_run_id == run.run_id
            ]
            if (
                filters
                and filters.identity_outcome
                and not any(
                    row.identity_status.value == filters.identity_outcome for row in research
                )
            ):
                continue
            if (
                filters
                and filters.review_outcome
                and not any(row.review_state.value == filters.review_outcome for row in research)
            ):
                continue
            if filters and filters.gate_outcome:
                render_outcomes = {
                    status.value
                    for render_id, (_doc, status) in self.renders.items()
                    if render_id in render_ids_by_run[run.run_id]
                }
                if (
                    not any(row.review_state.value == filters.gate_outcome for row in research)
                    and filters.gate_outcome not in render_outcomes
                ):
                    continue
            if filters and filters.feedback_label:
                if not any(
                    row.run_id == run.run_id and row.label == filters.feedback_label
                    for row in current_feedback_rows
                ):
                    continue
            if filters and filters.preferred is not None:
                preferred = any(
                    row.scope.value == "comparison"
                    and row.response.get("preferred_run_id") == run.run_id
                    for row in current_feedback_rows
                )
                if preferred != filters.preferred:
                    continue
            result.append(
                project_evaluation_run_summary(
                    run=run,
                    job=summary.job,
                    calls=calls_by_run[run.run_id],
                    inherited_cost=summary.inherited_cost,
                    subject_id=revision.subject_id,
                    subject_label=self.evaluation_subjects[revision.subject_id].display_name,
                )
            )
            if len(result) >= limit:
                break
        return result

    def archive_evaluation_run(self, run_id: EvaluationRunId) -> None:
        run = self.evaluation_runs[run_id]
        if not is_terminal_evaluation_state(run.state):
            raise ValueError("only terminal evaluation runs may be archived")
        self.evaluation_runs[run_id] = run.model_copy(
            update={"state": EvaluationRunState.archived, "archived_at": _now()}
        )

    def comparison_detail(
        self, comparison: EvaluationComparisonId
    ) -> EvaluationComparisonDetail | None:
        item = self.evaluation_comparisons.get(comparison)
        if item is None:
            return None
        return EvaluationComparisonDetail(
            comparison=item,
            runs=tuple(
                detail for run_id in item.run_ids if (detail := self.run_detail(run_id)) is not None
            ),
        )
