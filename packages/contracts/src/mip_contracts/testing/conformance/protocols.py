"""Fixture-driven conformance suites, one per protocol (Architecture F.2).

Every component ships two test layers: unit tests against fakes, and *contract tests* —
for each interface it implements, it must pass the suite here. Contract tests are what let
two agents meet at a seam with no conversation: both sides passed the same suite before
integration.

At step 0 every non-``contracts`` package is a stub, so each suite accepts
:class:`~mip_contracts.errors.NotInMVP` wherever the *stub* legitimately refuses to answer
— but never where the MVP depth map names a required behaviour. ``graph.strongest_member_tie``
must return ``None`` rather than raise, because "no tie" is the answer that exercises the
F4.4 asymmetry; ``entity_resolution.resolve`` must return ``Resolution(tier=unresolved)``
rather than raise, because an unresolved record sits visible in the deferred pool.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from pydantic import BaseModel

from mip_contracts.connectors import Found, Miss
from mip_contracts.domain import CanonicalRecord, ScoreRow, TieSummary
from mip_contracts.entity_resolution import DeedInstrument, Resolution
from mip_contracts.entry import CandidateEvent
from mip_contracts.enums import (
    EntityTier,
    RenderKind,
    SlotState,
    StageStatus,
    TaskKind,
    TTLClass,
)
from mip_contracts.errors import ConfigError, ConnectorUnavailable, DeliveryFailed, NotInMVP
from mip_contracts.gates import GATE_REJECT_CODES, GateVerdict
from mip_contracts.ids import (
    ChannelRef,
    DeedId,
    EventId,
    HouseholdId,
    PersonId,
    RenderId,
    SearchBackendRef,
)
from mip_contracts.ingest import CanonicalRow, DateRange, IngestSource, RawBatch
from mip_contracts.llm import SearchResults
from mip_contracts.render import AlertPayload, DeliveryReceipt, RenderDoc
from mip_contracts.research import (
    RESEARCH_COMPLETENESS,
    ResearchRunRecord,
)
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.stages import StageConfig, StageContext, StageResult
from mip_contracts.testing.golden import (
    GOLDEN_RESEARCH_RUNS,
    GOLDEN_RESEARCH_SEED,
    GOLDEN_SNAPSHOTS,
    HH_JORDAN,
)

_HH = HouseholdId("hh-conformance")


def _record() -> CanonicalRecord:
    return CanonicalRecord(household_id=_HH, label="Conformance Household")


# --------------------------------------------------------------------------------------
# Connector (C.4)
# --------------------------------------------------------------------------------------


def check_connector_conformance(connector: Any) -> None:
    """Any ``Connector`` implementation must pass this.

    The two rules a connector most often gets wrong: MISS is a *value*, not an exception,
    and ``completeness`` is what decides ABSENT vs UNKNOWN downstream — so it must be one
    of the two declared literals and never invented per call.
    """
    assert connector.tier in {
        "internal",
        "public",
        "paid_append",
        "person_research",
        "wealth",
    }, "'research' is not a Connector tier — the research pass has its own protocol (Tech §3)"
    assert connector.completeness in {"complete", "unestablished"}
    assert isinstance(connector.cost_per_call, (int, float))
    assert isinstance(connector.license_confirmed, bool)
    if connector.tier in {"paid_append", "person_research", "wealth"}:
        assert hasattr(connector, "license_confirmed"), (
            "paid connectors refuse production until license_confirmed (F9.3)"
        )

    results = connector.fetch(_record(), {"capacity_band", "definitely_absent_field"})
    assert isinstance(results, dict)
    for name, result in results.items():
        assert isinstance(result, (Found, Miss)), (
            f"field {name!r} returned {type(result).__name__}; MISS is a value, not an "
            "exception (Tech §3)"
        )


def connector_conformance(connector: Any) -> None:
    """**The suite every waterfall connector must pass** (Phase 2 steps 2.1–2.6).

    :func:`check_connector_conformance` above checks the frozen Tech §3 protocol.
    This one checks the strict extension the planner routes on
    (:class:`~mip_contracts.connectors.EnrichmentConnector`) plus the four shared
    invariants of Phase 2 §3, and it is the only thing a connector agent has to satisfy
    to merge:

    1. the three planner declarations — ``source_id``, ``provides``, ``ttl_class`` — are
       present, well-typed and non-empty;
    2. ``provides`` names slots that exist in the frozen inventory (no new slots in this
       phase, so a typo here is a silently dead connector otherwise);
    3. ``fetch`` answers **every** requested field with a ``Found`` or a ``Miss``, and
       invents no field it did not ``provide``;
    4. every ``Found`` carries the full provenance quartet, with a real ``source`` string
       and a confidence in range;
    5. ``completeness`` is a constant: two calls return the same declaration. It is the
       only door to ABSENT (Functional §4, H6), so a per-call value would make negative
       evidence a runtime accident.

    A connector is free to raise :class:`~mip_contracts.errors.ConnectorUnavailable` from
    ``fetch`` — that is the F3.7 path and the suite accepts it as a legal answer to a
    fixture call, because a cassette-backed connector with no cassette for the
    conformance household is exactly the outage case the planner is built to survive.
    """
    check_connector_conformance(connector)

    assert isinstance(getattr(connector, "source_id", None), str) and connector.source_id, (
        "a connector declares a stable source_id; it is the join key to "
        "config.feed_completeness, the fact's source_ref and the enrich_cache source column"
    )
    provides = getattr(connector, "provides", None)
    assert isinstance(provides, (tuple, list)) and provides, (
        "a connector declares the slot names it provides; an empty waterfall entry is a "
        "connector the planner will never call"
    )
    inventory = {spec.slot_name for spec in DEFAULT_SLOT_INVENTORY}
    unknown = sorted(set(provides) - inventory)
    assert not unknown, (
        f"{connector.source_id}: provides {unknown} which are not slots in the inventory. "
        "Phase 2 adds no slots — a connector maps its fields onto the existing fifteen "
        "(Phase 2 §4), and its own field→slot table belongs in its module docstring."
    )
    assert isinstance(getattr(connector, "ttl_class", None), TTLClass), (
        "ttl_class is a TTLClass member; the days are config (AppConfig.ttls), the class "
        "is a property of the source (F3.2)"
    )

    assert connector.completeness == connector.completeness, "completeness must be stable"
    declared = connector.completeness

    asked = set(provides)
    try:
        results = connector.fetch(_record(), asked)
    except ConnectorUnavailable:
        # The F3.7 path is a legal answer: the planner degrades the fields to UNKNOWN.
        return

    assert set(results) == asked, (
        f"{connector.source_id}: fetch() answered {sorted(set(results))} for a request of "
        f"{sorted(asked)}. Every requested field gets an answer and no field gets invented "
        "— an unanswered field is indistinguishable from a silent zero (F3.7)."
    )
    for name, result in results.items():
        assert isinstance(result, (Found, Miss))
        if isinstance(result, Found):
            assert result.source, (
                f"{name}: a Found carries {{value, source, as_of, confidence}}; a fact you "
                "cannot source does not get recorded"
            )
            assert 0.0 <= result.confidence <= 1.0

    assert connector.completeness == declared, (
        "completeness is a CONSTANT of the source, not a per-call judgement — it is the "
        "only route to an ABSENT resolution (Functional §4, H6)"
    )


# --------------------------------------------------------------------------------------
# ResearchConnector (C.5)
# --------------------------------------------------------------------------------------


def check_research_connector_conformance(connector: Any) -> None:
    """``completeness`` is a CONSTANT. This is the rail that keeps "we could not find them
    online" out of the score (FR8, F3.11)."""
    assert connector.tier == "research"
    assert connector.completeness == RESEARCH_COMPLETENESS == "unestablished", (
        "ResearchConnector.completeness is the constant 'unestablished'. A research pass "
        "can never establish absence."
    )
    assert connector.call_site is not None
    assert connector.max_searches > 0, "every pass carries a search ceiling (F3.14)"
    assert connector.max_tokens > 0, "every pass carries a token ceiling (F3.14)"
    assert list(connector.routing_chain), "one attempt per tier; the chain must be non-empty"

    try:
        run = connector.research(GOLDEN_RESEARCH_SEED, ttl_window="2026-H2")
    except NotInMVP:
        # Invoking a research pass that does not exist yet is a design error, not a
        # missing feature — so a stub raises rather than fabricating a run.
        return
    assert isinstance(run, ResearchRunRecord), (
        "research() returns a persisted run record, never raw model text (Tech §3)"
    )
    for claim in run.claims:
        assert claim.state.value in {"CONFIRMED", "CONTRADICTED"}


# --------------------------------------------------------------------------------------
# LLMService (C.6)
# --------------------------------------------------------------------------------------


class _EmptySchema(BaseModel):
    pass


def check_llm_service_conformance(service: Any) -> None:
    """Structured output in, typed model out.

    A task the implementation does not serve may decline, two ways and no others: it raises
    :class:`NotInMVP` (outside the surface — the ``llm`` surface is deliberately narrow,
    MVP §2) or :class:`~mip_contracts.errors.ConfigError` (inside the surface, but this
    deployment's config routes no model to it — ``light_score`` is a ladder rung config
    turns on, Phase 2 §3 step 2.9). What it may never do is answer anyway.
    """
    for task in (TaskKind.research_r2, TaskKind.light_score):
        try:
            result = service.complete(
                task,
                _payload_for(task),
                _schema_for(task),
                model=None,
                prompt=None,
            )
        except (NotInMVP, ConfigError):
            continue
        assert isinstance(result, BaseModel), "complete() returns a validated model"

    try:
        results = service.search("alderbrook ny deed record", SearchBackendRef("fake"))
    except (NotInMVP, DeliveryFailed):
        pass
    else:
        assert isinstance(results, SearchResults)


def _payload_for(task: TaskKind) -> BaseModel:
    from mip_contracts.light_score import LightScorePayload, LightScoreRecord
    from mip_contracts.research import ResearchTaskPayload

    if task is TaskKind.light_score:
        # Phase 2 step 2.7: the screen takes this payload and nothing else, for the same
        # reason research takes ResearchTaskPayload and nothing else (F9.10).
        return LightScorePayload(records=(LightScoreRecord(household_id=_HH),))
    if task.value.startswith("research_"):
        return ResearchTaskPayload(
            seed=GOLDEN_RESEARCH_SEED,
            call_site=GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record.call_site,
            prompt_version="12-v1",
            max_searches=3,
            max_tokens=8000,
        )
    return _EmptySchema()


def _schema_for(task: TaskKind) -> type[BaseModel]:
    from mip_contracts.light_score import LightScoreOutput
    from mip_contracts.research import ResearchOutput

    if task is TaskKind.light_score:
        return LightScoreOutput
    return ResearchOutput if task.value.startswith("research_") else _EmptySchema


# --------------------------------------------------------------------------------------
# Gates (C.7)
# --------------------------------------------------------------------------------------


def check_gates_conformance(gates: Any) -> None:
    """Gates never raise on content — only on infrastructure. Every reason code must be in
    the registry, so the reviewer loop has a stable vocabulary to tune against (F8.6)."""
    for name, fixture in GOLDEN_RESEARCH_RUNS.items():
        verdict = gates.review_research(fixture.record, fixture.record.claims)
        assert isinstance(verdict, GateVerdict), f"{name}: gates return verdicts"
        assert verdict.reviewer_model, "a verdict names its reviewer model (F8.2b)"
        for reason in verdict.reasons:
            assert reason.code in GATE_REJECT_CODES, (
                f"{name}: reject code {reason.code!r} is not in the registry"
            )

    verdict = gates.review_render(RenderDoc(kind=RenderKind.dossier, household=HH_JORDAN))
    assert isinstance(verdict, GateVerdict)
    for reason in verdict.reasons:
        assert reason.code in GATE_REJECT_CODES


# --------------------------------------------------------------------------------------
# Graph (C.9)
# --------------------------------------------------------------------------------------


def check_graph_conformance(graph: Any) -> None:
    """``None`` and ``[]`` are answers, not failures.

    An undetected tie is UNKNOWN, never a negative (F4.4) — so a graph that raised here
    would turn a missing tie into an error the scorer has to interpret.
    """
    tie = graph.strongest_member_tie(HH_JORDAN)
    assert tie is None or isinstance(tie, TieSummary)
    ties = graph.ties(HH_JORDAN)
    assert isinstance(ties, list)
    for entry in ties:
        assert isinstance(entry, TieSummary)
        assert 0.0 <= entry.normalized_weight <= 1.0
        assert not hasattr(entry, "relationship_type"), (
            "a TieSummary never asserts a relationship type (F5.3)"
        )


# --------------------------------------------------------------------------------------
# Entity resolution (C.10)
# --------------------------------------------------------------------------------------


def check_entity_resolution_conformance(service: Any) -> None:
    """Unresolved is an answer: the record sits visible in the deferred pool, never
    discarded (F3.8)."""
    resolution = service.resolve(
        "Hemlock Ridge Holdings LLC",
        DeedInstrument(
            deed_id=DeedId("deed-conformance"),
            instrument_id="2024-000123",
            grantee_name="Hemlock Ridge Holdings LLC",
            recorded_on=date(2024, 6, 3),
        ),
    )
    assert isinstance(resolution, Resolution)
    if resolution.tier is EntityTier.confirmed:
        assert resolution.household is not None
        assert len(resolution.corroborations) >= 2
    else:
        assert resolution.household is None, (
            "only Confirmed carries a household binding; below Confirmed renders as "
            "unresolved, flagged, never presented as fact (F3.8)"
        )


# --------------------------------------------------------------------------------------
# Scoring (C.8)
# --------------------------------------------------------------------------------------


def check_scoring_engine_conformance(engine: Any) -> None:
    """Deterministic, and structurally incapable of recommending a sales action."""
    snapshot = GOLDEN_SNAPSHOTS["researched_thin"]
    try:
        first = engine.score_household(snapshot)
    except NotInMVP:
        return
    second = engine.score_household(snapshot)
    assert isinstance(first, ScoreRow)
    assert first.model_dump() == second.model_dump(), (
        "same snapshot in, same score out — this is what lets backtest replay history "
        "through unmodified code (C.8)"
    )
    assert first.model_version, "every row is stamped with its model version"
    fields = set(ScoreRow.model_fields)
    assert not fields & {"recommended_action", "next_action", "eligibility", "eligible"}

    research_free = engine.score_household(snapshot, include_research=False)
    assert research_free.include_research is False


# --------------------------------------------------------------------------------------
# Entry (C.11)
# --------------------------------------------------------------------------------------


def check_detector_conformance(detector: Any) -> None:
    """Detectors are pure functions over store reads and must be safe to call twice."""
    since = datetime(2020, 1, 1, tzinfo=UTC)
    first = list(detector.detect(since))
    second = list(detector.detect(since))
    assert [e.model_dump() for e in first] == [e.model_dump() for e in second], (
        "detect() is pure over store reads (C.11)"
    )
    for event in first:
        assert isinstance(event, CandidateEvent)
        assert event.kind is detector.kind
        assert event.surfaced_by, "every entry carries its human-readable reason"


# --------------------------------------------------------------------------------------
# Ingest (C.12)
# --------------------------------------------------------------------------------------


def check_ingest_source_conformance(source: Any) -> None:
    """Raw lands in the vault before parse; the parsed output is the frozen contract."""
    assert isinstance(source, IngestSource)
    assert source.source_id
    assert source.completeness in {"complete", "unestablished"}
    window = DateRange(start=date(2026, 1, 1), end=date(2026, 1, 31))
    try:
        batch = source.pull(window)
    except NotInMVP:
        return
    assert isinstance(batch, RawBatch)
    assert batch.vault_path, "every raw batch lands in vault/ before parse (Tech §2)"
    rows = source.parse(batch)
    assert all(isinstance(row, CanonicalRow) for row in rows)


# --------------------------------------------------------------------------------------
# Stage functions (C.3)
# --------------------------------------------------------------------------------------


def check_stage_fn_conformance(stage_fn: Any, *, stage: str = "conformance") -> None:
    """A stage returns a ``StageResult``; a failure is a status, not an exception."""
    ctx = StageContext(
        record=GOLDEN_SNAPSHOTS["fresh_seed"],
        stage=stage,
        budget=None,
        config=StageConfig(name=stage),
    )
    try:
        result = stage_fn(ctx)
    except NotInMVP:
        return
    assert isinstance(result, StageResult)
    assert isinstance(result.status, StageStatus)


# --------------------------------------------------------------------------------------
# Delivery (C.14)
# --------------------------------------------------------------------------------------


def check_delivery_conformance(service: Any) -> None:
    """There is no send path to a subject anywhere in this interface (F9.7)."""
    try:
        receipt = service.deliver(RenderId("render-conformance"), ChannelRef("file"))
    except (NotInMVP, DeliveryFailed):
        pass
    else:
        assert isinstance(receipt, DeliveryReceipt)

    alert = AlertPayload(event_id=EventId("event-1"), person=PersonId("person-1"))
    try:
        pushed = service.push_alert(alert)
    except (NotInMVP, DeliveryFailed):
        pass
    else:
        assert isinstance(pushed, DeliveryReceipt)


# --------------------------------------------------------------------------------------
# Store, at stub depth
# --------------------------------------------------------------------------------------


def check_store_protocol_conformance(store: Any) -> None:
    """Shape-level check for a store that is not yet the real thing.

    Reads must answer (empty is an answer); writes may raise ``NotInMVP`` rather than
    silently pretending a row landed — a stub store that accepted writes would let a caller
    believe work happened.
    """
    for method in (
        "append",
        "corroborate",
        "resolve",
        "initialize",
        "fire",
        "persist",
        "lookup",
        "create_draft",
        "transition",
        "record_appearance",
        "record_outcome",
        "set",
        "get",
        "list_dials",
        "run_state_rows",
        "snapshot",
        "record",
        "replace_edges",
        "record_score",
        "replace_anchor_index",
        "read_anchor_index",
        "operator_bucket",
        "facts_for",
        "write_enrich_cache",
        "read_enrich_cache",
    ):
        assert callable(getattr(store, method, None)), f"store is missing {method}()"

    snapshot = store.snapshot(_HH)
    assert snapshot.household_id == _HH
    for slot in snapshot.slots:
        assert slot.state is SlotState.UNKNOWN

    assert store.lookup("no-such-cache-key") is None
    assert store.facts_for(_HH) == []
    assert store.read_enrich_cache(_HH, "capacity_band", "no-such-source") is None
    assert store.list_dials() == []
    assert store.run_state_rows() == []
    assert store.operator_bucket() == []


__all__ = [
    "check_connector_conformance",
    "connector_conformance",
    "check_delivery_conformance",
    "check_detector_conformance",
    "check_entity_resolution_conformance",
    "check_gates_conformance",
    "check_graph_conformance",
    "check_ingest_source_conformance",
    "check_llm_service_conformance",
    "check_research_connector_conformance",
    "check_scoring_engine_conformance",
    "check_stage_fn_conformance",
    "check_store_protocol_conformance",
]
