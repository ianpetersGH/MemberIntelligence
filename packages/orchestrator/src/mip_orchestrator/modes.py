"""Typed planning and execution for the five evaluation run modes."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from mip_contracts.enums import ArtifactKind, EvaluationRunMode
from mip_contracts.evaluation import (
    ArtifactLineage,
    EvaluationModePlan,
    EvaluationModeResult,
    EvaluationRun,
    EvaluationRunDetail,
    EvaluationSandbox,
)

from .bridges import latest_score, render_dossier

MODE_PLANS: dict[EvaluationRunMode, EvaluationModePlan] = {
    EvaluationRunMode.full: EvaluationModePlan(
        mode=EvaluationRunMode.full,
        creates_sandbox=True,
        runs_research=True,
        reuses_research=False,
        runs_scoring=True,
        runs_render=True,
        allows_provider_calls=True,
        allows_adversarial_review=True,
        forces_fresh_cache_generation=False,
    ),
    EvaluationRunMode.reuse: EvaluationModePlan(
        mode=EvaluationRunMode.reuse,
        creates_sandbox=True,
        runs_research=False,
        reuses_research=True,
        runs_scoring=True,
        runs_render=True,
        allows_provider_calls=True,
        allows_adversarial_review=True,
        forces_fresh_cache_generation=False,
    ),
    EvaluationRunMode.replicate: EvaluationModePlan(
        mode=EvaluationRunMode.replicate,
        creates_sandbox=True,
        runs_research=True,
        reuses_research=False,
        runs_scoring=True,
        runs_render=True,
        allows_provider_calls=True,
        allows_adversarial_review=True,
        forces_fresh_cache_generation=True,
    ),
    EvaluationRunMode.rerender: EvaluationModePlan(
        mode=EvaluationRunMode.rerender,
        creates_sandbox=False,
        runs_research=False,
        reuses_research=False,
        runs_scoring=False,
        runs_render=True,
        allows_provider_calls=True,
        allows_adversarial_review=True,
        forces_fresh_cache_generation=False,
    ),
    EvaluationRunMode.replay: EvaluationModePlan(
        mode=EvaluationRunMode.replay,
        creates_sandbox=False,
        runs_research=False,
        reuses_research=False,
        runs_scoring=True,
        runs_render=False,
        allows_provider_calls=False,
        allows_adversarial_review=False,
        forces_fresh_cache_generation=False,
    ),
}


def plan_for(mode: EvaluationRunMode) -> EvaluationModePlan:
    return MODE_PLANS[mode]


class ProductionEvaluationModeExecutor:
    """Execute derived modes without exposing forbidden collaborators."""

    def __init__(
        self,
        *,
        store: Any,
        config: Any,
        llm: Any,
        out_dir: Path | str,
        research_reuser: Any,
        scoring_engine_factory: Any,
    ) -> None:
        self.store = store
        self.config = config
        self.llm = llm
        self.out_dir = Path(out_dir)
        self.research_reuser = research_reuser
        self.scoring_engine_factory = scoring_engine_factory

    def reuse(
        self,
        run: EvaluationRun,
        source: EvaluationRunDetail,
        sandbox: EvaluationSandbox,
    ) -> EvaluationModeResult:
        source_sandbox = self._source_sandbox(source)
        copied_runs, inherited_cost = self.research_reuser.reuse(
            source_household=source_sandbox.household_id,
            source_research_run_ids=source.research_run_ids,
            target_run_id=run.run_id,
            target_household=sandbox.household_id,
            target_person=sandbox.person_id,
        )
        artifact_ids: list[str] = []
        for artifact in source.artifacts:
            artifact_id = f"reuse:{run.run_id}:{artifact.artifact_id}"
            self.store.append_artifact_lineage(
                ArtifactLineage(
                    run_id=run.run_id,
                    kind=artifact.kind,
                    artifact_id=artifact_id,
                    parent_artifact_id=artifact.artifact_id,
                    checksum=artifact.checksum,
                    location=artifact.location,
                )
            )
            artifact_ids.append(artifact_id)
        return EvaluationModeResult(
            mode=run.mode,
            source_run_id=source.run.run_id,
            sandbox=sandbox,
            inherited_research_run_ids=copied_runs,
            artifact_ids=tuple(artifact_ids),
            loaded_values={"research_outcomes": self._research_outcomes(source)},
            source_versions=self._versions(source),
            current_versions=self._versions_from_run(run),
            inherited_cost=inherited_cost,
        )

    def rerender(self, run: EvaluationRun, source: EvaluationRunDetail) -> EvaluationModeResult:
        source_sandbox = self._source_sandbox(source)
        snapshot = self.store.snapshot(source_sandbox.household_id)
        parent = source.artifacts[-1].artifact_id if source.artifacts else None
        outcome = render_dossier(
            source_sandbox.household_id,
            snapshot,
            store=self.store,
            config=self.config,
            llm=self.llm,
            out_dir=self.out_dir,
            evaluation_run_id=run.run_id,
            parent_artifact_id=parent,
        )
        if not outcome.passed or outcome.render_id is None:
            raise RuntimeError(f"re-render was rejected: {list(outcome.reasons)}")
        detail = self.store.run_detail(run.run_id)
        artifact_ids = (
            () if detail is None else tuple(item.artifact_id for item in detail.artifacts)
        )
        return EvaluationModeResult(
            mode=run.mode,
            source_run_id=source.run.run_id,
            artifact_ids=artifact_ids,
            loaded_values={
                "research_run_ids": [str(item) for item in source.research_run_ids],
                "score_present": source.score_count > 0,
            },
            source_versions=self._versions(source),
            current_versions=self._versions_from_run(run),
            inherited_cost=source.actual_cost + source.inherited_cost,
        )

    def replay(self, run: EvaluationRun, source: EvaluationRunDetail) -> EvaluationModeResult:
        source_sandbox = self._source_sandbox(source)
        snapshot = self.store.snapshot(source_sandbox.household_id)
        loaded_score = latest_score(self.store, source_sandbox.household_id)
        recomputed = self.scoring_engine_factory(self.config).score_household(snapshot)
        payload: dict[str, Any] = {
            "source_run_id": str(source.run.run_id),
            "loaded": {
                "score": loaded_score.model_dump(mode="json") if loaded_score else None,
                "research_run_ids": [str(item) for item in source.research_run_ids],
            },
            "recomputed": {"score": recomputed.model_dump(mode="json")},
            "source_versions": self._versions(source),
            "current_versions": self._versions_from_run(run),
        }
        data = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        self.out_dir.mkdir(parents=True, exist_ok=True)
        path = self.out_dir / f"evaluation-replay-{run.run_id}.json"
        path.write_bytes(data)
        parent = source.artifacts[-1].artifact_id if source.artifacts else None
        artifact_id = f"replay:{run.run_id}"
        self.store.append_artifact_lineage(
            ArtifactLineage(
                run_id=run.run_id,
                kind=ArtifactKind.replay,
                artifact_id=artifact_id,
                parent_artifact_id=parent,
                checksum=hashlib.sha256(data).hexdigest(),
                location=str(path.resolve()),
            )
        )
        return EvaluationModeResult(
            mode=run.mode,
            source_run_id=source.run.run_id,
            artifact_ids=(artifact_id,),
            loaded_values=payload["loaded"],
            recomputed_values=payload["recomputed"],
            source_versions=payload["source_versions"],
            current_versions=payload["current_versions"],
            inherited_cost=source.actual_cost + source.inherited_cost,
        )

    @staticmethod
    def _source_sandbox(source: EvaluationRunDetail) -> EvaluationSandbox:
        if source.run.sandbox is None:
            raise ValueError("derived mode source has no isolated sandbox")
        return source.run.sandbox

    def _research_outcomes(self, source: EvaluationRunDetail) -> list[str]:
        outcomes = []
        for run_id in source.research_run_ids:
            record = self.store.get_run(run_id)
            if record is not None:
                outcomes.append(record.outcome.value)
        return outcomes

    @staticmethod
    def _versions(detail: EvaluationRunDetail) -> dict[str, str]:
        return ProductionEvaluationModeExecutor._versions_from_run(detail.run)

    @staticmethod
    def _versions_from_run(run: EvaluationRun) -> dict[str, str]:
        return {
            "code": run.snapshot.code_version,
            "schema": run.snapshot.schema_version,
            "score": run.snapshot.score_version,
            "prompts": json.dumps(run.snapshot.prompt_versions, sort_keys=True),
        }


__all__ = ["MODE_PLANS", "ProductionEvaluationModeExecutor", "plan_for"]
