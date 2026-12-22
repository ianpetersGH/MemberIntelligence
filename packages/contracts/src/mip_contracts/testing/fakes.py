"""Fake implementations of every protocol (Architecture B.1, F.2).

Each agent's dependencies arrive as a fake plus golden fixtures. These are *behaviourally
honest* rather than empty: ``FakeLLMService`` serves the golden research JSON and can be
told to refuse; ``FakeGates`` can be told to reject with named reasons; ``FakeGraph``
returns ``None`` by default, which is the MVP's real behaviour and exercises the F4.4
asymmetry (a missing tie never penalises) for free.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, TypeVar

from pydantic import BaseModel

from mip_contracts.connectors import FieldResult, Found, Miss
from mip_contracts.domain import (
    CanonicalRecord,
    HouseholdSnapshot,
    ModelVersion,
    OutcomeLabel,
    ReasonCode,
    ScoreRow,
    TieSummary,
)
from mip_contracts.entity_resolution import DeedInstrument, Resolution
from mip_contracts.entry import CandidateEvent
from mip_contracts.enums import (
    CallSite,
    EntityTier,
    EntryKind,
    Quadrant,
    TaskKind,
    Tier,
    TTLClass,
)
from mip_contracts.errors import LLMRefused, LLMUnavailable, NotInMVP
from mip_contracts.gates import GateVerdict, RejectReason
from mip_contracts.ids import (
    ChannelRef,
    DeedId,
    HouseholdId,
    ModelRef,
    Money,
    RenderId,
    RunId,
    SearchBackendRef,
)
from mip_contracts.ingest import CanonicalRow, DateRange, RawBatch
from mip_contracts.llm import CallLogEntry, CostReport, SearchResult, SearchResults
from mip_contracts.render import AlertPayload, DeliveryReceipt, RenderDoc
from mip_contracts.research import (
    EntityHypothesis,
    MappingReport,
    ResearchRunRecord,
    ResearchSeed,
)
from mip_contracts.retrieval import (
    DateBasis,
    ProviderRetrievalResult,
    RawArtifactPayload,
    RawArtifactReceipt,
    RetrievalError,
    RetrievalMode,
    RetrievalModeCapabilities,
    RetrievalProviderCapabilities,
    RetrievalRequest,
    RetrievalTier,
    RetrievedSource,
    VendorProduct,
)
from mip_contracts.stages import StageContext, StageResult
from mip_contracts.testing.golden import (
    GOLDEN_R1_RUNS,
    GOLDEN_RESEARCH_RUNS,
    PRODUCER_MODEL,
    REVIEWER_MODEL,
)

T = TypeVar("T", bound=BaseModel)


def _now() -> datetime:
    return datetime.now(tz=UTC)


# --------------------------------------------------------------------------------------
# LLM
# --------------------------------------------------------------------------------------


class FakeLLMService:
    """Serves canned structured output per task kind.

    Defaults to the CONFIRMED golden payload for research tasks. ``refuse_tasks`` makes the
    fake raise :class:`LLMRefused`, which is how a caller's routing chain (F3.13) gets
    exercised without a provider.
    """

    def __init__(
        self,
        *,
        responses: dict[TaskKind, dict[str, Any]] | None = None,
        refuse_tasks: set[TaskKind] | None = None,
        unavailable_tasks: set[TaskKind] | None = None,
        searches_used: int = 0,
        model: ModelRef = PRODUCER_MODEL,
        reviewer_model: ModelRef = REVIEWER_MODEL,
    ) -> None:
        self.responses = responses or {}
        self.refuse_tasks = refuse_tasks or set()
        self.unavailable_tasks = unavailable_tasks or set()
        self.model = model
        self.reviewer_model = reviewer_model
        self._searches_used = searches_used
        self.calls: list[tuple[TaskKind, BaseModel]] = []
        #: The prompt each call carried, positionally aligned with ``calls``. ``None`` means
        #: the caller supplied none — which the real service treats as a hard error, because
        #: it owns no prompt content of its own (Architecture B.3). Recorded rather than
        #: ignored so a producer that forgets its prompt fails a test here instead of
        #: degrading silently in production.
        self.prompts: list[Any] = []
        self.searches: list[str] = []
        self._log: list[CallLogEntry] = []

    def register(self, task: TaskKind, handler: Any) -> None:
        self.responses[task] = handler

    def complete(
        self,
        task: TaskKind,
        payload: BaseModel,
        schema: type[T],
        *,
        model: Any = None,
        prompt: Any = None,
    ) -> T:
        # ``model=`` and ``prompt=`` are the widenings ``mip_llm`` adds to the frozen
        # protocol. The fake accepts both so it stands in for the real service faithfully:
        # a fake with a narrower signature makes the producer's call look fine in tests and
        # raise in production.
        self.calls.append((task, payload))
        self.prompts.append(prompt)
        if task in self.refuse_tasks:
            raise LLMRefused(str(self.model), "policy refusal (fake)")
        if task in self.unavailable_tasks:
            raise LLMUnavailable(str(self.model), "transport failure (fake)")
        self._log.append(
            CallLogEntry(
                task=task,
                model=self.reviewer_model
                if task in {TaskKind.research_review, TaskKind.render_review}
                else self.model,
                tokens_in=100,
                tokens_out=50,
                cost=Money("0.01"),
                searches_used=self._searches_used,
                at=_now(),
            )
        )
        if task in self.responses:
            val = self.responses[task]
            if callable(val):
                res = val(payload)
                return schema.model_validate(res)
            return schema.model_validate(val)
        if task is TaskKind.research_r1:
            # R1 answers a different question and returns a different shape (F3.9), so the
            # default fixture is a triage, not a dossier.
            return schema.model_validate(GOLDEN_R1_RUNS["r1_substantial"].payload)
        if task.value.startswith("research_r"):
            return schema.model_validate(GOLDEN_RESEARCH_RUNS["confirmed_substantial"].payload)
        if task is TaskKind.render_review:
            return schema.model_validate(
                {
                    "passed": True,
                    "grounding_ok": True,
                    "identity_discipline_ok": True,
                    "tone_ok": True,
                    "unknowns_complete": True,
                    "reasons": [],
                    "notes": "golden pass",
                }
            )
        return schema.model_validate({})

    def search(self, query: str, backend: SearchBackendRef) -> SearchResults:
        self.searches.append(query)
        return SearchResults(
            query=query,
            backend=backend,
            results=[SearchResult(url="https://example.gov/record", title="Record")],
        )

    def cost_report(self) -> CostReport:
        return CostReport(
            calls=list(self._log),
            total_cost=Money(sum((entry.cost for entry in self._log), Money(0))),
        )


# --------------------------------------------------------------------------------------
# Connectors
# --------------------------------------------------------------------------------------


#: Sentinel for "derive one from ``source_id``", so ``checked_url=None`` can mean the thing
#: it needs to mean: a MISS that cites nothing.
_DERIVE_CHECKED_URL = "<derive>"


class FakeConnector:
    """An ``EnrichmentConnector`` whose per-field answers are handed in.

    MISS is a value: a fake that raises on a missing field would teach callers the wrong
    lesson (Tech §3). ``raises`` is the F3.7 outage lever — hand it a
    :class:`~mip_contracts.errors.ConnectorUnavailable` and the planner must degrade this
    connector's fields to UNKNOWN while every other field keeps resolving.

    Extended at Phase 2 step 2.0 with the three planner declarations (``source_id``,
    ``provides``, ``ttl_class``). ``provides`` defaults to the answer keys, so existing
    callers keep working and a fake built for the planner needs no extra ceremony.

    Its MISSes cite a query URL derived from ``source_id`` by default, because a real
    connector's do (``Miss.checked_url``) and an ABSENT resolution now requires one. Pass
    ``checked_url=None`` to build the fake that *cannot* be cited — the one the waterfall
    must refuse to resolve ABSENT.
    """

    def __init__(
        self,
        *,
        tier: str = "public",
        cost_per_call: float = 0.0,
        license_confirmed: bool = True,
        completeness: str = "unestablished",
        answers: dict[str, Any] | None = None,
        raises: Exception | None = None,
        source_id: str = "fake_connector",
        provides: tuple[str, ...] | None = None,
        ttl_class: TTLClass = TTLClass.property,
        confidence: float = 0.8,
        as_of: datetime | None = None,
        checked_url: str | None = _DERIVE_CHECKED_URL,
        presence_likely: bool = False,
    ) -> None:
        self.tier = tier
        self.cost_per_call = cost_per_call
        self.license_confirmed = license_confirmed
        self.completeness = completeness
        self.answers = answers or {}
        self.raises = raises
        self.source_id = source_id
        self.provides: tuple[str, ...] = (
            tuple(provides) if provides is not None else tuple(self.answers)
        )
        self.ttl_class = ttl_class
        self.confidence = confidence
        self.as_of = as_of
        self.checked_url = (
            f"https://fake.invalid/{self.source_id}?checked=1"
            if checked_url is _DERIVE_CHECKED_URL
            else checked_url
        )
        self.presence_likely = presence_likely
        #: Every call, in order — the planner's cache and stop-at-first-hit tests read this.
        self.calls: list[tuple[str, frozenset[str]]] = []

    def fetch(self, record: CanonicalRecord, fields: set[str]) -> dict[str, FieldResult]:
        self.calls.append((record.household_id, frozenset(fields)))
        if self.raises is not None:
            raise self.raises
        out: dict[str, FieldResult] = {}
        for field_name in fields:
            if field_name in self.answers:
                out[field_name] = Found(
                    value=self.answers[field_name],
                    source=f"fake:{self.source_id}",
                    as_of=self.as_of or _now(),
                    confidence=self.confidence,
                )
            else:
                out[field_name] = Miss(
                    checked_url=self.checked_url, presence_likely=self.presence_likely
                )
        return out


class FakeResearchConnector:
    """A ``ResearchConnector`` returning a named golden run.

    ``completeness`` is the constant ``"unestablished"`` — the fake cannot be configured
    otherwise, because the constant is the rule (FR8, F3.11).
    """

    tier = "research"
    completeness = "unestablished"

    def __init__(
        self,
        *,
        call_site: CallSite = CallSite.R2,
        run_name: str = "confirmed_substantial",
        max_searches: int = 25,
        max_tokens: int = 60_000,
        routing_chain: list[ModelRef] | None = None,
    ) -> None:
        self.call_site = call_site
        self.run_name = run_name
        self.max_searches = max_searches
        self.max_tokens = max_tokens
        self.routing_chain = routing_chain or [PRODUCER_MODEL]
        self.seeds_seen: list[ResearchSeed] = []

    def research(self, seed: ResearchSeed, ttl_window: str) -> ResearchRunRecord:
        self.seeds_seen.append(seed)
        return GOLDEN_RESEARCH_RUNS[self.run_name].record


class FakeResearchService:
    """The ``research`` component's public surface, faked for ``enrichment`` /
    ``entity_resolution`` tests."""

    def __init__(self, *, run_name: str = "confirmed_substantial") -> None:
        self.run_name = run_name
        self.hypotheses: list[EntityHypothesis] = []

    def research(
        self, seed: ResearchSeed, call_site: CallSite, ttl_window: str
    ) -> ResearchRunRecord:
        return GOLDEN_RESEARCH_RUNS[self.run_name].record

    def map_passed_run(self, run_id: RunId) -> MappingReport:
        return MappingReport(run_id=run_id, claims_returned=0, claims_mapped=0)

    def hypothesize_entities(self, entity_name: str, deed_id: DeedId) -> list[EntityHypothesis]:
        return list(self.hypotheses)

    def sweep(self, folio_anchors: list[Any]) -> ResearchRunRecord:
        return GOLDEN_RESEARCH_RUNS[self.run_name].record


# --------------------------------------------------------------------------------------
# Gates / graph / entity resolution / scoring / delivery
# --------------------------------------------------------------------------------------


class FakeGates:
    """Verdict in, verdict out. Never raises on content (Architecture C.7)."""

    def __init__(
        self,
        *,
        passes: bool = True,
        reasons: list[RejectReason] | None = None,
        reviewer_model: str = str(REVIEWER_MODEL),
    ) -> None:
        self.passes = passes
        self.reasons = reasons or []
        self.reviewer_model = reviewer_model
        self.research_reviews: list[ResearchRunRecord] = []
        self.render_reviews: list[RenderDoc] = []

    def _verdict(self) -> GateVerdict:
        return GateVerdict(
            passed=self.passes,
            reasons=[] if self.passes else list(self.reasons),
            reviewer_model=self.reviewer_model,
            at=_now(),
        )

    def review_research(self, run: ResearchRunRecord, claims: list[Any]) -> GateVerdict:
        self.research_reviews.append(run)
        return self._verdict()

    def review_render(self, doc: RenderDoc) -> GateVerdict:
        self.render_reviews.append(doc)
        return self._verdict()

    def persist_render_verdict(self, store: Any, render_id: Any, verdict: GateVerdict) -> Any:
        from mip_contracts.enums import RenderStatus

        store.transition(
            render_id,
            RenderStatus.review_passed if verdict.passed else RenderStatus.draft,
            by=verdict.reviewer_model,
        )
        return render_id


class FakeGraph:
    """Defaults to no tie, which is also the MVP's real behaviour (MVP §2).

    A missing tie is UNKNOWN: no boost, and never a penalty (F4.4).
    """

    def __init__(self, *, ties: dict[HouseholdId, list[TieSummary]] | None = None) -> None:
        self._ties = ties or {}

    def rebuild(self) -> int:
        return sum(len(v) for v in self._ties.values())

    def strongest_member_tie(self, household: HouseholdId) -> TieSummary | None:
        ties = self._ties.get(household) or []
        return max(ties, key=lambda t: t.normalized_weight, default=None)

    def ties(self, household: HouseholdId) -> list[TieSummary]:
        return list(self._ties.get(household) or [])


class FakeEntityResolution:
    """Defaults to ``unresolved`` — the record sits visible in the deferred pool, never
    discarded (F3.8)."""

    def __init__(self, *, resolution: Resolution | None = None) -> None:
        self.resolution = resolution or Resolution(tier=EntityTier.unresolved)
        self.calls: list[str] = []

    def resolve(self, grantee_name: str, instrument: DeedInstrument) -> Resolution:
        self.calls.append(grantee_name)
        return self.resolution


class FakeScoringEngine:
    """Deterministic and trivial: it exists so ``orchestrator`` and ``outcomes`` can be
    tested without importing ``scoring``."""

    def __init__(self, *, model_version: str = "fake-0") -> None:
        self.model_version = model_version

    def score_household(
        self, snapshot: HouseholdSnapshot, *, include_research: bool = True
    ) -> ScoreRow:
        resolved = [
            slot
            for slot in snapshot.slots
            if slot.state.value != "UNKNOWN"
            and slot.applicable
            and (include_research or not slot.research_contributed)
        ]
        applicable = [slot for slot in snapshot.slots if slot.applicable]
        completeness = len(resolved) / len(applicable) if applicable else 0.0
        return ScoreRow(
            household_id=snapshot.household_id,
            fit=0.0,
            evidence_strength=float(len(resolved)),
            completeness=completeness,
            quadrant=Quadrant.unknown,
            tier=Tier.watch,
            families_evidenced=len({slot.family for slot in resolved}),
            model_version=self.model_version,
            include_research=include_research,
            # Deliberately unstamped: the fake must be byte-deterministic so the
            # conformance suite's "same snapshot in, same score out" check is meaningful.
            computed_at=None,
        )

    def score_batch(
        self, snapshots: list[HouseholdSnapshot], *, include_research: bool = True
    ) -> list[ScoreRow]:
        return [self.score_household(s, include_research=include_research) for s in snapshots]

    def retrain(self, labels: list[OutcomeLabel]) -> ModelVersion:
        return ModelVersion(version=self.model_version, label_count=len(labels))

    def explain(self, row: ScoreRow) -> list[ReasonCode]:
        return list(row.reason_codes)


class FakeDelivery:
    """Records receipts. There is no send path to a subject, in the fake either (F9.7)."""

    def __init__(self, *, allowlist: tuple[str, ...] = ("operator", "salesperson")) -> None:
        self.allowlist = allowlist
        self.delivered: list[DeliveryReceipt] = []
        self.alerts: list[AlertPayload] = []

    def deliver(self, render_id: RenderId, channel: ChannelRef) -> DeliveryReceipt:
        receipt = DeliveryReceipt(render_id=render_id, channel=str(channel), delivered_at=_now())
        self.delivered.append(receipt)
        return receipt

    def push_alert(self, alert: AlertPayload) -> DeliveryReceipt:
        self.alerts.append(alert)
        return DeliveryReceipt(
            render_id=RenderId(f"alert-{alert.event_id}"), channel="push", delivered_at=_now()
        )


# --------------------------------------------------------------------------------------
# Orchestration, entry, ingest
# --------------------------------------------------------------------------------------


class FakeLease:
    def __init__(self, reserved: Money) -> None:
        self.lease_id = f"lease-{id(self)}"
        self.reserved = reserved
        self.committed: Money | None = None
        self.released = False

    def commit(self, actual: Money) -> None:
        self.committed = actual

    def release(self) -> None:
        self.released = True


class FakeBudgetLease:
    """Reserve-then-reconcile, the semantics research needs (Tech tenet 7)."""

    def __init__(self, *, ceiling: Money = Money("5.00")) -> None:
        self.ceiling = ceiling
        self.leases: list[FakeLease] = []

    def reserve(self, estimate: Money) -> FakeLease:
        lease = FakeLease(estimate)
        self.leases.append(lease)
        return lease


class FakeStageFn:
    """Exercises the cut / route / defer / budget / resume paths without a domain component."""

    def __init__(self, *, result: StageResult | None = None, name: str = "fake_stage") -> None:
        from mip_contracts.enums import StageStatus

        self.name = name
        self.result = result or StageResult(status=StageStatus.advanced)
        self.contexts: list[StageContext] = []

    def __call__(self, ctx: StageContext) -> StageResult:
        self.contexts.append(ctx)
        return self.result


class FakeEntryDetector:
    def __init__(
        self, *, kind: EntryKind = EntryKind.manual_seed, events: list[CandidateEvent] | None = None
    ) -> None:
        self.kind = kind
        self.events = events or []

    def detect(self, since: datetime) -> list[CandidateEvent]:
        return [event for event in self.events if event.fired_at >= since]


class FakeIngestSource:
    def __init__(
        self,
        *,
        source_id: str = "fake_source",
        completeness: str = "unestablished",
        rows: list[CanonicalRow] | None = None,
    ) -> None:
        self.source_id = source_id
        self.completeness = completeness
        self.rows = rows or []

    def pull(self, window: DateRange) -> RawBatch:
        return RawBatch(
            source_id=self.source_id,
            window=window,
            vault_path=f"vault/{self.source_id}/{window.start}.json",
            row_count=len(self.rows),
        )

    def parse(self, raw: RawBatch) -> list[CanonicalRow]:
        return list(self.rows)


class FakeAssembler:
    def __init__(self, *, doc: RenderDoc | None = None) -> None:
        from mip_contracts.enums import RenderKind

        self.doc = doc or RenderDoc(kind=RenderKind.dossier)
        self.calls: list[tuple[str, Any]] = []

    def assemble_digest(self, period: DateRange) -> RenderDoc:
        self.calls.append(("digest", period))
        return self.doc

    def assemble_dossier(self, household: HouseholdId, emphasis: Any) -> RenderDoc:
        self.calls.append(("dossier", household))
        return self.doc


class RaisingNotInMVP:
    """A callable that raises :class:`NotInMVP`. Handy where a *call* is a design error."""

    def __init__(self, surface: str, arrives_at: str | None = None) -> None:
        self.surface = surface
        self.arrives_at = arrives_at

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        raise NotInMVP(self.surface, self.arrives_at)


class FakeRetrievalProvider:
    """A minimal, behaviourally honest :class:`RetrievalProvider` (issue #465 C4).

    Satisfies the C3 protocol with contracts types only — no vendor-specific fields.
    Scriptable: pass ``plan`` (a callable from request to result) or ``error`` (a
    :class:`~mip_contracts.retrieval.RetrievalError` instance to raise) to simulate
    provider behavior; by default it returns a small admitted-shaped result.

    Records every request it received so tests can assert exactly-one-operation
    semantics per ``retrieve`` call.
    """

    def __init__(
        self,
        name: str = "fake-provider",
        capabilities: RetrievalProviderCapabilities | None = None,
        *,
        plan: Callable[[RetrievalRequest], ProviderRetrievalResult] | None = None,
        error: RetrievalError | None = None,
    ) -> None:
        self.name = name
        self.capabilities = capabilities or _fake_provider_capabilities(name)
        self.plan = plan
        self._error = error
        self.requests: list[RetrievalRequest] = []

    def retrieve(self, request: RetrievalRequest) -> ProviderRetrievalResult:
        self.requests.append(request)
        if self._error is not None:
            raise self._error
        if self.plan is not None:
            return self.plan(request)
        return ProviderRetrievalResult(
            provider_name=self.name,
            status="completed",
            mode=RetrievalMode.search,
            tier=RetrievalTier.standard,
            provider_request_id=f"{self.name}-req-{len(self.requests)}",
            sources=(
                RetrievedSource(url="https://example.com/fake", date_basis=DateBasis.undated),
            ),
        )


class FakeRawArtifactSink:
    """A minimal in-memory :class:`RawArtifactSink`.

    Stores raw payload bytes verbatim and returns content-addressed immutable
    receipts (SHA-256 over the stored bytes). No encryption — the fake is honest
    about being memory-only; the real sink (G1) encrypts.
    """

    def __init__(self) -> None:
        self.stored: dict[str, bytes] = {}

    def put_raw_artifact(self, call_id: str, payload: RawArtifactPayload) -> RawArtifactReceipt:
        artifact_id = f"{call_id}:{payload.kind.value}:{len(self.stored)}"
        self.stored[artifact_id] = payload.body
        return RawArtifactReceipt(
            artifact_id=artifact_id,
            checksum=hashlib.sha256(payload.body).hexdigest(),
            byte_size=len(payload.body),
            created_at=_now(),
        )


def _fake_provider_capabilities(provider: str) -> RetrievalProviderCapabilities:
    return RetrievalProviderCapabilities(
        provider=provider,
        modes={
            RetrievalMode.search: RetrievalModeCapabilities(
                tier_products={RetrievalTier.standard: VendorProduct(name=f"{provider}-standard")},
                supports_after_date=False,
                per_field_citations=False,
                returns_publish_dates=False,
                supports_structured_output=False,
            )
        },
    )


__all__ = [
    "FakeAssembler",
    "FakeBudgetLease",
    "FakeConnector",
    "FakeDelivery",
    "FakeEntityResolution",
    "FakeEntryDetector",
    "FakeGates",
    "FakeGraph",
    "FakeIngestSource",
    "FakeLLMService",
    "FakeLease",
    "FakeResearchConnector",
    "FakeResearchService",
    "FakeRetrievalProvider",
    "FakeRawArtifactSink",
    "FakeScoringEngine",
    "FakeStageFn",
    "RaisingNotInMVP",
]
