"""``research`` — the research pass subsystem (Architecture B.8).

**MVP depth: REAL.** This is the heart of the MVP and the most rails-dense component in the
system: the seed builder, the ``ResearchConnector``, one deep call site under the full `12`
contract, a two-model routing chain from config, cache-before-call, bounded runs, the
identity-outcome state machine and the claim→slot mapper. Nearly all of its correctness
burden is already stated as testable rules (FR7–FR9, F3.9–F3.18, Core rails 1–8), so each
rail ships as a named test *before* the behaviour it guards.

The shape, and where each rail lives:

* :mod:`mip_research.seed` — the narrowing. The inlet collects more than the seed carries;
  ``ResearchSeed`` has nowhere to put the difference (rail 6, F9.10).
* :mod:`mip_research.prompts` — the `12` §2/§3 prompts as versioned package assets. Prompt
  content is owned here, not by ``llm``.
* :mod:`mip_research.routing` — the chain, its identity, the cache key, and review-policy
  validation (rails 3, 7).
* :mod:`mip_research.connector` — cache before any call, bounds, truncation, refusal
  falling through the chain one attempt per tier (rail 7).
* :mod:`mip_research.outcomes` — AMBIGUOUS parks, NOT_FOUND stays in rotation, and the two
  are never conflated (rail 2).
* :mod:`mip_research.mapper` — the five F3.17 conditions, quarantine with reasons,
  corroboration counted rather than merged, and no path that could write ABSENT (rails
  1, 4, 5, 8, 9, 10).
* :mod:`mip_research.service` — gate → mapper in one transaction; the only path by which
  web research touches a score.
* :mod:`mip_research.registry` — one contract, four wired call sites: R1 (Phase 2), R2,
  R3's generate-only entity hypotheses (Phase 4.3), and R4's watch sweep (Phase 4.5).
  :mod:`mip_research.panel` owns the bounded Phase 4.4 completeness fan-out.
* :mod:`mip_research.stages` — the registered ladder entry points: ``research_deep`` (R2)
  and ``research_r1`` (Stage 1.5's triage, which routes spend and never cuts a record).

The live path (real API keys, a real model, a real household) runs through ``mip_llm`` and
is exercised at the step-9 bench; everything here is built and tested against the
``contracts`` fakes and the five golden research runs.
"""

from __future__ import annotations

from mip_contracts.enums import CallSite
from mip_contracts.research import RESEARCH_COMPLETENESS

from .connector import DeepResearchConnector
from .evaluation import EvaluationResearchReuser
from .hypotheses import (
    R3_MAX_TOKENS,
    R3_PROMPT_VERSION,
    EntityHypothesisRunner,
    build_hypothesis_source,
    render_hypothesis_prompt,
)
from .mapper import (
    F3_17_CONDITIONS,
    QUARANTINE_REASONS,
    MappingPlan,
    apply_plan_to_claims,
    candidate_slots,
    is_blocklisted,
    plan_mapping,
)
from .note_context import (
    NoteContextSelectionReceipt,
    NoteResearchContextProjection,
    NoteSelectionOmission,
    NoteSelectionOmissionReason,
    effective_context_for_household,
    effective_context_for_profile,
    effective_contexts_for_profile,
    project_note_context,
    research_context_cache_binding,
)
from .note_measurement import (
    NoteMeasurementHandoff,
    NoteMeasurementHandoffReason,
    NoteMeasurementProducer,
    NoteMeasurementProposal,
    VerifiedNoteContextProjector,
    qualify_note_measurements,
)
from .outcomes import OutcomeDecision, decide
from .panel import PanelResult, reserve_weekly_panel_slot, run_panel, should_run_panel
from .profile_orchestration import (
    ProfileBudgetLedger,
    ProfileMetric,
    ProfileResearchBudget,
    ProfileResearchMetrics,
    ProfileResearchOrchestrator,
    ProfileResearchResult,
    posture_for_deep_run,
    profiles_due_for_refresh,
    superseded_profile_ids_for,
)
from .prompts import (
    PROMPT_VERSION,
    RenderedPrompt,
    load_prompts,
    render_prompt,
    render_triage_prompt,
    render_user_prompt,
)
from .registry import (
    CALL_SITE_REGISTRY,
    MVP_CALL_SITES,
    CallSiteSpec,
    require,
    should_fan_out,
)
from .retrieval_interpretation import (
    PersonResearchRunInterpretation,
    PersonResearchUnion,
    ResolvedAnchor,
    interpret_person_research_run,
    union_person_research_runs,
)
from .retrieval_request import (
    PERSON_RESEARCH_REQUEST_VERSION,
    PERSON_RESEARCH_SCHEMA_CHECKSUM,
    PERSON_RESEARCH_SCHEMA_ID,
    PERSON_RESEARCH_SCHEMA_VERSION,
    PERSON_RESEARCH_SEED_FIELDS,
    PERSON_RESEARCH_V1_SCHEMA_CHECKSUM,
    PERSON_RESEARCH_V1_SCHEMA_ID,
    PERSON_RESEARCH_V1_SCHEMA_VERSION,
    PERSON_RESEARCH_V2_SCHEMA_CHECKSUM,
    PERSON_RESEARCH_V2_SCHEMA_ID,
    PERSON_RESEARCH_V2_SCHEMA_VERSION,
    PERSON_RESEARCH_V3_SCHEMA_CHECKSUM,
    PERSON_RESEARCH_V3_SCHEMA_ID,
    PERSON_RESEARCH_V3_SCHEMA_VERSION,
    build_person_research_request,
    build_person_research_request_for_tier,
)
from .routing import (
    MVP_R1_CHAIN,
    MVP_R2_CHAIN,
    MVP_R3_CHAIN,
    MVP_REVIEW_CHAIN,
    assert_review_policies_valid,
    cache_key,
    chain_for,
    chain_id,
    mvp_research_config,
    mvp_routing_table,
)
from .seed import (
    build_seed,
    seed_from_first_party_subject,
    seed_from_profile,
    seed_from_record,
    seed_from_snapshot,
    with_anchor,
)
from .service import (
    ROUTE_ONLY_CALL_SITES,
    SUPERSEDED_VERDICT_PREFIX,
    RereviewOutcome,
    ResearchPass,
    RetainOnlyOutcome,
    retained_reasons,
)
from .stages import (
    ProfileRefreshAttempt,
    ProfileRefreshReport,
    profile_ladder_reservation_admission,
    research_deep,
    research_panel,
    research_r1,
    run_due_profile_refreshes,
)
from .transaction import research_transaction

#: The four call sites. One contract, one schema, one gate, four depths (Core).
#: Model-routed call sites. ``CallSite.RETRIEVAL`` is deliberately excluded: it is a
#: persisted promotion artifact and never dispatches through ``ResearchPass``.
CALL_SITES: tuple[CallSite, ...] = (CallSite.R1, CallSite.R2, CallSite.R3, CallSite.R4)

__all__ = [
    "CALL_SITES",
    "CALL_SITE_REGISTRY",
    "F3_17_CONDITIONS",
    "MVP_CALL_SITES",
    "MVP_R1_CHAIN",
    "MVP_R2_CHAIN",
    "MVP_R3_CHAIN",
    "MVP_REVIEW_CHAIN",
    "NoteContextSelectionReceipt",
    "NoteMeasurementHandoff",
    "NoteMeasurementHandoffReason",
    "NoteMeasurementProducer",
    "NoteMeasurementProposal",
    "VerifiedNoteContextProjector",
    "NoteResearchContextProjection",
    "NoteSelectionOmission",
    "NoteSelectionOmissionReason",
    "PROMPT_VERSION",
    "PERSON_RESEARCH_REQUEST_VERSION",
    "PERSON_RESEARCH_SCHEMA_CHECKSUM",
    "PERSON_RESEARCH_SCHEMA_ID",
    "PERSON_RESEARCH_SCHEMA_VERSION",
    "PERSON_RESEARCH_SEED_FIELDS",
    "PERSON_RESEARCH_V1_SCHEMA_CHECKSUM",
    "PERSON_RESEARCH_V1_SCHEMA_ID",
    "PERSON_RESEARCH_V1_SCHEMA_VERSION",
    "PERSON_RESEARCH_V2_SCHEMA_CHECKSUM",
    "PERSON_RESEARCH_V2_SCHEMA_ID",
    "PERSON_RESEARCH_V2_SCHEMA_VERSION",
    "PERSON_RESEARCH_V3_SCHEMA_CHECKSUM",
    "PERSON_RESEARCH_V3_SCHEMA_ID",
    "PERSON_RESEARCH_V3_SCHEMA_VERSION",
    "PersonResearchRunInterpretation",
    "PersonResearchUnion",
    "ResolvedAnchor",
    "R3_MAX_TOKENS",
    "R3_PROMPT_VERSION",
    "QUARANTINE_REASONS",
    "RESEARCH_COMPLETENESS",
    "ROUTE_ONLY_CALL_SITES",
    "SUPERSEDED_VERDICT_PREFIX",
    "CallSiteSpec",
    "DeepResearchConnector",
    "EntityHypothesisRunner",
    "EvaluationResearchReuser",
    "build_hypothesis_source",
    "MappingPlan",
    "OutcomeDecision",
    "PanelResult",
    "ProfileBudgetLedger",
    "ProfileMetric",
    "ProfileResearchBudget",
    "ProfileResearchMetrics",
    "ProfileResearchOrchestrator",
    "ProfileResearchResult",
    "ProfileRefreshAttempt",
    "ProfileRefreshReport",
    "RenderedPrompt",
    "RetainOnlyOutcome",
    "RereviewOutcome",
    "ResearchPass",
    "apply_plan_to_claims",
    "assert_review_policies_valid",
    "build_seed",
    "build_person_research_request",
    "build_person_research_request_for_tier",
    "cache_key",
    "candidate_slots",
    "chain_for",
    "chain_id",
    "decide",
    "effective_context_for_household",
    "effective_context_for_profile",
    "effective_contexts_for_profile",
    "is_blocklisted",
    "interpret_person_research_run",
    "load_prompts",
    "mvp_research_config",
    "mvp_routing_table",
    "plan_mapping",
    "posture_for_deep_run",
    "profile_ladder_reservation_admission",
    "profiles_due_for_refresh",
    "project_note_context",
    "qualify_note_measurements",
    "render_prompt",
    "render_hypothesis_prompt",
    "render_triage_prompt",
    "render_user_prompt",
    "research_context_cache_binding",
    "reserve_weekly_panel_slot",
    "require",
    "retained_reasons",
    "research_deep",
    "research_panel",
    "research_r1",
    "run_due_profile_refreshes",
    "superseded_profile_ids_for",
    "research_transaction",
    "run_panel",
    "seed_from_record",
    "seed_from_first_party_subject",
    "seed_from_profile",
    "seed_from_snapshot",
    "should_fan_out",
    "should_run_panel",
    "stages",
    "with_anchor",
    "union_person_research_runs",
]
