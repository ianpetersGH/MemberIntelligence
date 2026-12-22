"""Production-path truth table for all five evaluation run modes."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from mip_contracts.config import AppConfig, StageSpec
from mip_contracts.enums import EvaluationRunMode, TaskKind
from mip_contracts.evaluation import EvaluationRequest, SeedIdentity, unknown_evaluation_assertions
from mip_contracts.ids import ModelRef, Money, ProviderCallId
from mip_contracts.llm import CallLogEntry
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.testing import FakeLLMService
from mip_gates import ReviewGates
from mip_ingest.evaluation import EvaluationSeedMaterializer
from mip_orchestrator.bridges import dossier_stage, make_result_sink
from mip_orchestrator.evaluation import (
    EvaluationApplicationService,
    EvaluationCallLogSink,
    EvaluationWorker,
)
from mip_orchestrator.modes import ProductionEvaluationModeExecutor
from mip_orchestrator.registry import StageRegistry
from mip_orchestrator.run_state import StoreRunStateStore
from mip_orchestrator.runner import Runner
from mip_research import EvaluationResearchReuser
from mip_research import stages as research_stages
from mip_scoring import ScoringEngine
from mip_scoring.stages import score as score_stage
from mip_store import PostgresStore
from mip_workbench import WorkbenchSettings, create_app
from mip_workbench.commands import WorkbenchCommands


def _config() -> AppConfig:
    return AppConfig.model_validate(
        {
            "routing": {
                "entries": [
                    {"task": "research_r2", "chain": ["producer/research"]},
                    {"task": "research_review", "chain": ["review/research"]},
                    {"task": "dossier_prose", "chain": ["producer/prose"]},
                    {"task": "render_review", "chain": ["review/render"]},
                ]
            },
            "dossier_prose_enabled": True,
            "adversarial_render_review_enabled": True,
        }
    )


def _recorded_llm(store, call_context):
    fake = FakeLLMService(
        model=ModelRef("producer/research"),
        reviewer_model=ModelRef("review/research"),
        responses={
            TaskKind.research_review: {
                "findings": [],
                "grounding_ok": True,
                "identity_discipline_ok": True,
                "tone_ok": True,
                "unknowns_complete": True,
                "notes": "mode truth pass",
            },
            TaskKind.dossier_prose: {"sentences": []},
        },
    )
    sink = EvaluationCallLogSink(store=store)

    class RecordedLLM:
        def __init__(self) -> None:
            self.ordinals: dict[tuple[str, int], int] = {}

        def complete(self, task, payload, schema, **kwargs):
            model = ModelRef(
                "review/render"
                if task is TaskKind.render_review
                else "review/research"
                if task is TaskKind.research_review
                else "producer/prose"
                if task is TaskKind.dossier_prose
                else str(kwargs.get("model") or "producer/research")
            )
            context = call_context(task, model)
            key = (str(context["evaluation_stage"]), int(context["evaluation_attempt"]))
            ordinal = self.ordinals.get(key, 0) + 1
            self.ordinals[key] = ordinal
            call_id = ProviderCallId(str(uuid4()))
            base = CallLogEntry(
                task=task,
                model=model,
                evaluation_run_id=context["evaluation_run_id"],
                evaluation_stage=context["evaluation_stage"],
                evaluation_attempt=context["evaluation_attempt"],
                provider_call_id=call_id,
                provider_attempt_ordinal=ordinal,
            )
            sink.record_call_intent(base)
            result = fake.complete(task, payload, schema, **kwargs)
            sink.record_call(
                base.model_copy(
                    update={
                        "tokens_in": 100,
                        "tokens_out": 50,
                        "cost": Money("0.01"),
                        "outcome": "completed",
                        "at": datetime.now(tz=UTC),
                    }
                )
            )
            return result

        def search(self, query, backend):
            return fake.search(query, backend)

        def cost_report(self):
            return fake.cost_report()

    return RecordedLLM()


async def _request(app, method: str, path: str, *, body: bytes = b"", headers=()):
    sent = []
    events = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        return events.pop(0)

    async def send(event):
        sent.append(event)

    await app(
        {"type": "http", "method": method, "path": path, "headers": list(headers)},
        receive,
        send,
    )
    return sent


def _scenario(pg_store: PostgresStore, tmp_path: Path):
    config = _config()
    commands = WorkbenchCommands(store=pg_store)
    subject = commands.create_subject("all mode truth table")
    revision = commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
    )
    service = EvaluationApplicationService(store=pg_store, config=config, code_version="mode-test")
    app = create_app(
        service=service,
        reader=pg_store,
        commands=commands,
        settings=WorkbenchSettings(auth_token="mode-token"),
    )
    login = asyncio.run(_request(app, "POST", "/login", body=b"token=mode-token"))
    cookie = dict(login[0]["headers"])[b"set-cookie"].split(b";", 1)[0]
    login_html = login[1]["body"].decode()
    csrf = login_html.split("id='csrf-token' value='", 1)[1].split("'", 1)[0].encode()
    headers = (
        (b"cookie", cookie),
        (b"x-csrf-token", csrf),
        (b"content-type", b"application/json"),
    )

    ladder = (
        StageSpec(
            name="research_deep",
            stage_fn_entrypoint="mip_research.stages:research_deep",
            semantics="route",
        ),
        StageSpec(name="score", stage_fn_entrypoint="mip_scoring.stages:score", semantics="route"),
        StageSpec(
            name="dossier",
            stage_fn_entrypoint="mip_assembler.stages:dossier",
            semantics="route",
        ),
    )

    def runner_factory(snapshot, call_context, _cancel):
        llm = _recorded_llm(pg_store, call_context)
        gates = ReviewGates(
            llm,
            config=config,
            reviewer_routes={
                task: tuple(config.routing.chain_for(task))
                for task in (TaskKind.research_review, TaskKind.render_review)
            },
        )
        return Runner(
            store=pg_store,
            run_state=StoreRunStateStore(pg_store),
            registry=StageRegistry(
                overrides={
                    ladder[0].stage_fn_entrypoint: research_stages.research_deep,
                    ladder[1].stage_fn_entrypoint: score_stage,
                    ladder[2].stage_fn_entrypoint: dossier_stage,
                },
                strict=True,
            ),
            ladder=ladder,
            stage_settings={
                "research_deep": {
                    "store": pg_store,
                    "llm": llm,
                    "gates": gates,
                    "app_config": config,
                    "ttl_window": snapshot.cache_generation,
                },
                "dossier": {
                    "store": pg_store,
                    "out_dir": tmp_path,
                    "app_config": config,
                    "llm": llm,
                },
            },
            on_result=make_result_sink(pg_store),
        )

    def mode_executor_factory(_snapshot, call_context, _cancel):
        return ProductionEvaluationModeExecutor(
            store=pg_store,
            config=config,
            llm=_recorded_llm(pg_store, call_context),
            out_dir=tmp_path,
            research_reuser=EvaluationResearchReuser(pg_store),
            scoring_engine_factory=ScoringEngine,
        )

    worker = EvaluationWorker(
        store=pg_store,
        materializer=EvaluationSeedMaterializer(store=pg_store),
        runner_factory=runner_factory,
        mode_executor_factory=mode_executor_factory,
        worker_id="all-mode-worker",
    )

    def queue(mode: EvaluationRunMode, source=None):
        request = EvaluationRequest(
            seed_revision_id=revision.revision_id,
            profile="low",
            mode=mode,
            source_run_id=source,
        )
        request_payload = request.model_dump(mode="json")
        preflight_response = asyncio.run(
            _request(
                app,
                "POST",
                "/preflight",
                body=json.dumps(request_payload).encode(),
                headers=headers,
            )
        )
        assert preflight_response[0]["status"] == 200
        fingerprint = json.loads(preflight_response[1]["body"])["fingerprint"]
        queue_response = asyncio.run(
            _request(
                app,
                "POST",
                "/queue",
                body=json.dumps(
                    {
                        "request": request_payload,
                        "preflight_fingerprint": fingerprint,
                    }
                ).encode(),
                headers=headers,
            )
        )
        assert queue_response[0]["status"] == 202
        run_id = json.loads(queue_response[1]["body"])["run_id"]
        assert worker.run_once() == run_id
        detail = pg_store.run_detail(run_id)
        assert detail is not None
        return detail

    full = queue(EvaluationRunMode.full)
    details = {EvaluationRunMode.full: full}
    for mode in (
        EvaluationRunMode.reuse,
        EvaluationRunMode.replicate,
        EvaluationRunMode.rerender,
        EvaluationRunMode.replay,
    ):
        details[mode] = queue(mode, full.run.run_id)
    return details


def _assert_truth_table(details) -> None:
    expected_tasks = {
        EvaluationRunMode.full: {
            TaskKind.research_r2,
            TaskKind.research_review,
            TaskKind.dossier_prose,
            TaskKind.render_review,
        },
        EvaluationRunMode.reuse: {TaskKind.dossier_prose, TaskKind.render_review},
        EvaluationRunMode.replicate: {
            TaskKind.research_r2,
            TaskKind.research_review,
            TaskKind.dossier_prose,
            TaskKind.render_review,
        },
        EvaluationRunMode.rerender: {TaskKind.dossier_prose, TaskKind.render_review},
        EvaluationRunMode.replay: set(),
    }
    for mode, detail in details.items():
        assert {call.task for call in detail.calls} == expected_tasks[mode]
        assert (detail.run.sandbox is not None) == detail.run.snapshot.mode_plan.creates_sandbox
        assert bool(detail.artifacts)
    assert details[EvaluationRunMode.replicate].run.snapshot.cache_generation.startswith(
        "replicate-"
    )
    assert (
        details[EvaluationRunMode.replicate].run.snapshot.cache_generation
        != details[EvaluationRunMode.full].run.snapshot.cache_generation
    )
    assert (
        details[EvaluationRunMode.reuse].inherited_cost
        == details[EvaluationRunMode.full].actual_cost
    )
    assert details[EvaluationRunMode.replay].actual_cost == Money(0)


def test_every_run_mode_matches_its_provider_call_and_artifact_truth_table(
    pg_store: PostgresStore, tmp_path: Path
) -> None:
    _assert_truth_table(_scenario(pg_store, tmp_path))


def test_reuse_links_eligible_research_into_a_new_sandbox_with_zero_marginal_research_spend(
    pg_store: PostgresStore, tmp_path: Path
) -> None:
    details = _scenario(pg_store, tmp_path)
    source = details[EvaluationRunMode.full]
    reused = details[EvaluationRunMode.reuse]
    assert reused.run.sandbox != source.run.sandbox
    assert reused.research_run_ids
    assert all(call.task is not TaskKind.research_r2 for call in reused.calls)
    assert reused.run.snapshot.eligible_reused_artifact_ids
    assert any(artifact.parent_artifact_id for artifact in reused.artifacts)


def test_fresh_replicate_changes_cache_generation_and_makes_new_calls(
    pg_store: PostgresStore, tmp_path: Path
) -> None:
    details = _scenario(pg_store, tmp_path)
    replicated = details[EvaluationRunMode.replicate]
    assert replicated.run.snapshot.cache_policy == "fresh"
    assert any(call.task is TaskKind.research_r2 for call in replicated.calls)


def test_rerender_only_makes_no_research_enrichment_mapper_or_score_call(
    pg_store: PostgresStore, tmp_path: Path
) -> None:
    rerendered = _scenario(pg_store, tmp_path)[EvaluationRunMode.rerender]
    assert rerendered.run.sandbox is None
    assert rerendered.research_run_ids == ()
    assert rerendered.score_count == 0
    assert {call.task for call in rerendered.calls} == {
        TaskKind.dossier_prose,
        TaskKind.render_review,
    }


def test_deterministic_replay_makes_zero_provider_and_adversarial_review_calls(
    pg_store: PostgresStore, tmp_path: Path
) -> None:
    replayed = _scenario(pg_store, tmp_path)[EvaluationRunMode.replay]
    assert replayed.calls == ()
    assert replayed.actual_cost == Money(0)
    assert replayed.artifacts[0].kind.value == "replay"


def test_replay_labels_loaded_and_recomputed_values_with_both_version_sets(
    pg_store: PostgresStore, tmp_path: Path
) -> None:
    replayed = _scenario(pg_store, tmp_path)[EvaluationRunMode.replay]
    event = next(
        event for event in replayed.stages if event.stage == "replay" and event.completed_at
    )
    assert event.detail["loaded_values"]
    assert event.detail["recomputed_values"]
    assert event.detail["source_versions"]
    assert event.detail["current_versions"]


def test_cache_reuse_never_exposes_the_source_sandbox_mutable_snapshot(
    pg_store: PostgresStore, tmp_path: Path
) -> None:
    details = _scenario(pg_store, tmp_path)
    source = details[EvaluationRunMode.full]
    reused = details[EvaluationRunMode.reuse]
    assert source.run.sandbox.household_id != reused.run.sandbox.household_id
    source_snapshot = pg_store.snapshot(source.run.sandbox.household_id)
    reused_snapshot = pg_store.snapshot(reused.run.sandbox.household_id)
    assert source_snapshot is not reused_snapshot
    assert {fact.fact_id for fact in source_snapshot.facts}.isdisjoint(
        {fact.fact_id for fact in reused_snapshot.facts}
    )
