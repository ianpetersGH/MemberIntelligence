"""``DeepResearchConnector`` — the R2 call site under the full `12` contract.

Semantics the runner enforces, each of them a rail rather than a nicety (Tech §3):

* **cache lookup before ANY call** (F3.15). The lookup is the first statement of
  :meth:`DeepResearchConnector.research`, not a branch inside the call path.
* **observable run bounds** (F3.14 / ADR-0016) — ``max_searches`` and ``max_tokens`` ride
  on every payload and label returned usage. They can prevent a later fallback call, but
  cannot interrupt one provider call; an overrun is recorded distinctly from a clean stop.
* **refusal falls through, one attempt per tier** (F3.13). A refusing model is never
  retried; the chain advances. All tiers refusing yields ``outcome='exhausted'`` — a
  completeness statement, never evidence about the person.
* **every run persists, whatever its outcome** — refusals and ambiguities are completeness
  information and prompt-tuning signal, not failures to discard.

Two seams with ``llm`` are worth naming, because the frozen protocol signature shows
neither:

* **The chain is entirely this component's.** ``llm`` never walks it for research tasks; it
  raises :class:`LLMRefused` / :class:`LLMUnavailable` / :class:`LLMSchemaError` and the
  loop below decides whether to advance. Each attempt pins its rung by passing ``model=``
  when the service accepts one; against the frozen three-argument protocol (and the
  ``contracts`` fakes) the call degrades to the plain signature and the realised model is
  read back off the call log instead. Either way FR7's "the producing model is provenance"
  lands on the run record.
* **``llm`` renders no prompt content.** The `12` §2/§3 text is this component's asset, so a
  rendered ``prompt=`` is handed over when the service accepts one
  (:func:`mip_research.prompts.render_prompt`).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Literal

from mip_contracts.call_attribution import attributed_calls
from mip_contracts.config import AppConfig
from mip_contracts.enums import (
    CallSite,
    DateStatus,
    IdentityStatus,
    ResearchClaimState,
    ReviewState,
    RunOutcome,
)
from mip_contracts.errors import (
    LLMError,
    LLMProviderOutcomeUnknown,
    LLMRefused,
    LLMSchemaError,
    LLMUnavailable,
)
from mip_contracts.ids import (
    ClaimId,
    EvaluationRunId,
    HouseholdId,
    ModelRef,
    Money,
    PersonId,
    ProfileId,
    RunId,
)
from mip_contracts.llm import CallLogEntry, LLMService
from mip_contracts.research import (
    RESEARCH_COMPLETENESS,
    FootprintTriageOutput,
    ResearchClaim,
    ResearchOutput,
    ResearchOutputClaim,
    ResearchRunRecord,
    ResearchSeed,
    ResearchTaskPayload,
    standing_refresh_days,
)
from mip_contracts.store import ResearchRunStore

from .note_context import research_context_cache_binding
from .prompts import PROMPT_VERSION, RenderedPrompt, render_prompt, render_triage_prompt
from .routing import (
    TASK_FOR_CALL_SITE,
    assert_review_policies_valid,
    cache_key,
    chain_for,
    chain_id,
)

#: The literal a `12` §4 claim uses when the page carries no date. Distinct from a missing
#: field, which is a broken run (F3.18).
UNDATED = "undated"

#: Preset quarantine reason for a claim whose date field is present but unusable. The claim
#: still lands in ``research_claim`` for inspection; it can never resolve a slot.
BROKEN_DATE_REASON = "claim_missing_date_field"


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _new_run_id() -> RunId:
    return RunId(f"run-{uuid.uuid4().hex[:12]}")


class DeepResearchConnector:
    """A ``ResearchConnector`` (Tech §3) for one household and one call site.

    Bound to a household at construction: the frozen ``research(seed, ttl_window)``
    signature carries no household, and the run record, the cache key and the store writes
    all need one. Constructing per household is the honest reading — it is also what
    :mod:`mip_research.stages` does, once per record.
    """

    tier = "research"
    #: CONSTANT. There is no configuration under which a research pass produces a negative
    #: (FR8, F3.11).
    completeness = RESEARCH_COMPLETENESS

    def __init__(
        self,
        *,
        household: HouseholdId,
        llm: LLMService,
        runs: ResearchRunStore,
        config: AppConfig,
        call_site: CallSite = CallSite.R2,
        prompt_version: str | None = None,
        clock: Callable[[], datetime] = _now,
        run_id_factory: Callable[[], RunId] = _new_run_id,
        evaluation_run_id: EvaluationRunId | None = None,
        profile_id: ProfileId | None = None,
        person_id: PersonId | None = None,
        legacy_household_cache_key: bool = False,
        anchor_digest: str | None = None,
        parent_run_id: RunId | None = None,
        generation: int = 0,
    ) -> None:
        assert_review_policies_valid(config.routing, config.review)
        bounds = config.research
        self.household = household
        self.call_site = call_site
        self.config = config
        self.prompt_version = prompt_version or bounds.prompt_version or PROMPT_VERSION
        if call_site is CallSite.R1:
            self.max_searches, self.max_tokens = bounds.r1_max_searches, bounds.r1_max_tokens
        elif call_site is CallSite.R4:
            self.max_searches, self.max_tokens = bounds.r4_max_searches, bounds.r4_max_tokens
        else:
            self.max_searches, self.max_tokens = bounds.r2_max_searches, bounds.r2_max_tokens
        self.routing_chain: list[ModelRef] = chain_for(config, call_site)
        self.chain_id = chain_id(self.routing_chain)
        self._llm = llm
        self._runs = runs
        self._clock = clock
        self._new_run_id = run_id_factory
        self.evaluation_run_id = evaluation_run_id
        if (profile_id is None) is not (person_id is None):
            raise ValueError("a profiled connector requires both profile_id and person_id")
        self.profile_id = profile_id
        self.person_id = person_id
        # Migration-origin/singleton passes are durably attributed to their sole profile,
        # but retain the pre-#283 household key so an existing cache remains the exact
        # same prompt/model result rather than being needlessly repurchased.
        self.legacy_household_cache_key = legacy_household_cache_key
        self.anchor_digest = anchor_digest
        self.parent_run_id = parent_run_id
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
            raise ValueError("generation must be a non-negative integer")
        self.generation = generation
        #: Populated per run: one entry per tier attempted, in order. Operational, never
        #: evidential (F3.13) — it exists so the reviewer loop can see what the chain did.
        self.last_attempts: list[tuple[ModelRef, str]] = []
        self._last_failure_kinds: list[Literal["refused", "unavailable"]] = []
        self.last_cache_hit: bool = False
        #: Whether the last pass's provider calls carried their run id into the durable
        #: call log. False against an ``LLMService`` without the optional scope — the calls
        #: still happen and are still logged, they are just uncorrelated (issue #103).
        self.last_calls_attributed: bool = False

    # -- the pass ------------------------------------------------------------------------

    def cache_key_for(self, ttl_window: str, *, seed: ResearchSeed | None = None) -> str:
        """The ADR-0017 research cache dimension for this pass.

        **Deliberately profile-local; a successor does not inherit its predecessor's cache**
        (issue #295 slice 5). This is the one place in the "when was this person last
        researched" population where walking lineage would be actively wrong: the cached run
        was produced against the predecessor's *seed*, which carries its household's address,
        parcel and neighbours, so serving it to a successor would answer a question about one
        household with research bought about another. ADR-0024 §2's joint-instrument
        paragraph refuses the same reach for the same reason.

        The consequence is a cost, not a defect: a merge successor that becomes due re-buys
        research the store holds against the same person under a different key. ADR-0024 §2
        keeps that honest by inheriting the *clock*, so the successor is not due sooner than
        the predecessor would have been.
        """

        if self.profile_id is not None and not self.legacy_household_cache_key:
            if self.anchor_digest is not None:
                subject = f"{self.household}|profile:{self.profile_id}|anchors:{self.anchor_digest}"
            else:
                subject = f"{self.household}|profile:{self.profile_id}"
        else:
            subject = str(self.household)
        if self.generation > 0:
            subject = f"{subject}|gen:{self.generation}"
        context_binding = research_context_cache_binding(seed) if seed is not None else None
        if context_binding is not None:
            subject = f"{subject}|context:{context_binding}"

        return cache_key(
            subject,
            self.call_site,
            self.prompt_version,
            self.chain_id,
            ttl_window,
        )

    def research(self, seed: ResearchSeed, ttl_window: str) -> ResearchRunRecord:
        """Returns a persisted run record — never raw model text."""
        key = self.cache_key_for(ttl_window, seed=seed)

        # F3.15: look up before ANY call. Non-determinism is contained by caching, not by
        # hoping, and a household is not re-researched inside its TTL window.
        cached = self._runs.lookup(key)
        if cached is not None and self._cache_entry_is_fresh(cached, ttl_window):
            self.last_cache_hit = True
            self.last_attempts = []
            return cached
        if cached is not None:
            # ``cache_key`` is unique (F3.15), while every run must remain persisted. A
            # stale entry — a transient exhaustion, or a standing run past its ADR-0017
            # refresh window — therefore relinquishes the logical key under a
            # run-id-qualified audit key before the replacement attempt is made.
            self._retire_stale_cache_entry(cached, key)

        self.last_cache_hit = False
        self.last_attempts = []
        self._last_failure_kinds = []
        run_id = self._new_run_id()
        started_at = self._clock()
        run_telemetry_mark = self._telemetry_mark()

        # The scope opens before the chain, not after an answer: a refusal, an outage and
        # an exhausted schema budget each cost money and each lands a call-log row, and the
        # `research_run` row does not exist until below. Stamping at dispatch is what keeps
        # that spend joinable to the run it was spent on (issue #103).
        with attributed_calls(self._llm, run_id) as attributed:
            self.last_calls_attributed = attributed
            for model in self.routing_chain:
                telemetry = self._telemetry_since(run_telemetry_mark)
                if telemetry.tokens_in + telemetry.tokens_out >= self.max_tokens:
                    return self._persist(
                        self._bounded_stop_run(
                            run_id=run_id,
                            key=key,
                            started_at=started_at,
                            telemetry=telemetry,
                        )
                    )
                try:
                    output = self._attempt(seed, model)
                except LLMProviderOutcomeUnknown:
                    raise
                except LLMRefused as refusal:
                    # One attempt per tier. The chain advances; the same model is never
                    # retried (F3.13, `12` §5).
                    self.last_attempts.append((model, f"refused: {refusal.reason}"))
                    self._last_failure_kinds.append("refused")
                    continue
                except LLMUnavailable as outage:
                    self.last_attempts.append((model, f"unavailable: {outage.detail}"))
                    self._last_failure_kinds.append("unavailable")
                    continue
                except LLMSchemaError as schema_error:
                    self.last_attempts.append((model, f"schema: {schema_error.detail}"))
                    self._last_failure_kinds.append("unavailable")
                    continue
                except LLMError as other:  # pragma: no cover - defensive
                    self.last_attempts.append((model, f"error: {other}"))
                    self._last_failure_kinds.append("unavailable")
                    continue

                self.last_attempts.append((model, "answered"))
                return self._persist(
                    self._normalise(
                        output,
                        run_id=run_id,
                        key=key,
                        started_at=started_at,
                        telemetry=self._telemetry_since(run_telemetry_mark),
                    )
                )

            return self._persist(self._exhausted_run(run_id=run_id, key=key, started_at=started_at))

    def _cache_entry_is_fresh(self, run: ResearchRunRecord, ttl_window: str = "") -> bool:
        """Whether a persisted row may satisfy the logical research-window lookup.

        Successful and refusal-dominated rows retain the caller-supplied TTL window, and
        under ADR-0017 a *standing* window is a real duration rather than an open-ended
        one: a standing run at or past ``research.refresh_days`` ages out and the next
        sweep pays for a fresh one. Only exhausted rows explicitly classified
        ``unavailable``/``mixed`` age out sooner than that. ``None`` is a legacy row and
        deliberately behaves as ``refused``.
        """
        completed = run.completed_at or run.started_at
        if run.outcome is RunOutcome.exhausted and run.exhaustion_cause in {
            "unavailable",
            "mixed",
        }:
            if completed is None:
                return True
            recheck_at = completed + timedelta(hours=self.config.research.outage_recheck_hours)
            return self._clock() < recheck_at
        refresh_days = standing_refresh_days(ttl_window)
        if refresh_days is None or completed is None:
            return True
        return self._clock() < completed + timedelta(days=refresh_days)

    def _retire_stale_cache_entry(self, run: ResearchRunRecord, key: str) -> None:
        reason = "transient-exhaustion" if run.outcome is RunOutcome.exhausted else "refresh-window"
        retired_key = f"{key}|{reason}:{run.run_id}"
        self._runs.persist(run.model_copy(update={"cache_key": retired_key}))

    # -- attempts ------------------------------------------------------------------------

    @property
    def output_model(self) -> type[ResearchOutput]:
        """The schema this call site's answer is validated into.

        R1 answers a different question and therefore returns a different shape — the
        `12` §4 object plus ``footprint_verdict`` and ``source_leads`` (F3.9). ``llm``
        picks the matching frozen JSON Schema off the task kind, so the two halves of the
        validation agree without either side importing the other.
        """
        return FootprintTriageOutput if self.call_site is CallSite.R1 else ResearchOutput

    def _attempt(self, seed: ResearchSeed, model: ModelRef) -> ResearchOutput:
        payload = ResearchTaskPayload(
            seed=seed,
            call_site=self.call_site,
            prompt_version=self.prompt_version,
            # Every pass carries a search and token ceiling. No unbounded agent loops
            # anywhere (F3.14).
            max_searches=self.max_searches,
            max_tokens=self.max_tokens,
        )
        return self._llm.complete(
            TASK_FOR_CALL_SITE[self.call_site],
            payload,
            self.output_model,
            model=model,
            prompt=self.rendered_prompt(seed),
        )

    def rendered_prompt(self, seed: ResearchSeed) -> RenderedPrompt:
        """The `12` prompt this connector would send for a seed. Prompt content is owned
        here, never by ``llm``.

        R1 gets the same §2 rails and the same §3 seed template with the triage task block
        appended: one contract, four call sites (Core, Tech tenet 7).
        """
        if self.call_site is CallSite.R1:
            return render_triage_prompt(seed, self.prompt_version)
        return render_prompt(seed, self.prompt_version)

    # -- telemetry -----------------------------------------------------------------------

    def _telemetry_mark(self) -> int:
        return len(self._call_log())

    def _call_log(self) -> list[CallLogEntry]:
        try:
            return list(self._llm.cost_report().calls)
        except Exception:  # pragma: no cover - a cost report must never fail a run
            return []

    def _telemetry_since(self, mark: int) -> _Telemetry:
        calls = self._call_log()[mark:]
        return _Telemetry(
            model=calls[-1].model if calls else None,
            gateway=calls[-1].gateway if calls else None,
            search_engine=calls[-1].search_engine if calls else None,
            tokens_in=sum(entry.tokens_in for entry in calls),
            tokens_out=sum(entry.tokens_out for entry in calls),
            cost=Money(sum((entry.cost for entry in calls), Money(0))),
            searches_used=sum(entry.searches_used for entry in calls),
        )

    # -- normalisation --------------------------------------------------------------------

    def _normalise(
        self,
        output: ResearchOutput,
        *,
        run_id: RunId,
        key: str,
        started_at: datetime,
        telemetry: _Telemetry,
    ) -> ResearchRunRecord:
        claims = [
            self._claim(run_id, index, raw) for index, raw in enumerate(output.claims, start=1)
        ]
        token_total = telemetry.tokens_in + telemetry.tokens_out
        token_hit = token_total >= self.max_tokens
        search_hit = telemetry.searches_used >= self.max_searches > 0
        truncated = token_hit or search_hit
        truncation_axis: Literal["search", "token"] | None = (
            "token" if token_hit else "search" if search_hit else None
        )
        truncation_mode: Literal["truncated_at_bound", "overran_bound"] | None = (
            "overran_bound"
            if token_total > self.max_tokens
            else "truncated_at_bound"
            if truncated
            else None
        )
        return ResearchRunRecord(
            run_id=run_id,
            evaluation_run_id=self.evaluation_run_id,
            household_id=self.household,
            profile_id=self.profile_id,
            person_id=self.person_id,
            call_site=self.call_site,
            prompt_version=self.prompt_version,
            model=telemetry.model,
            gateway=telemetry.gateway or self._configured_gateway(),
            search_engine=telemetry.search_engine or self._configured_search_backend(),
            identity_status=output.identity_status,
            identity_anchors_used=list(output.identity_anchors_used),
            ambiguous_candidates=list(output.ambiguous_candidates)
            if output.identity_status is IdentityStatus.AMBIGUOUS
            else [],
            # Present on an R1 answer, absent everywhere else. Note what is NOT here: the
            # exhausted-run path below leaves both unset, because "every tier declined" is
            # not a `none_found` verdict — conflating them would turn an outage into a
            # statement about the household (F3.13, FR8).
            footprint_verdict=getattr(output, "footprint_verdict", None),
            source_leads=list(getattr(output, "source_leads", ())),
            # Exhaustion returns what it has, flagged truncated; truncation lowers
            # completeness and is visible in the record (F3.14, F7.10).
            outcome=RunOutcome.truncated if truncated else RunOutcome.completed,
            searches_used=telemetry.searches_used,
            tokens_in=telemetry.tokens_in,
            tokens_out=telemetry.tokens_out,
            truncation_axis=truncation_axis,
            truncation_mode=truncation_mode,
            cost=telemetry.cost,
            claims=claims,
            claims_returned=len(claims),
            review_state=ReviewState.pending,
            parent_run_id=self.parent_run_id,
            cache_key=key,
            narrative=output.narrative,
            unknowns=list(output.unknowns),
            contradictions=list(output.contradictions),
            sources_checked_but_empty=list(output.sources_checked_but_empty),
            started_at=started_at,
            completed_at=self._clock(),
        )

    def _bounded_stop_run(
        self,
        *,
        run_id: RunId,
        key: str,
        started_at: datetime,
        telemetry: _Telemetry,
    ) -> ResearchRunRecord:
        """Stop before another provider call once prior attempts consumed the token bound."""
        return ResearchRunRecord(
            run_id=run_id,
            evaluation_run_id=self.evaluation_run_id,
            household_id=self.household,
            profile_id=self.profile_id,
            person_id=self.person_id,
            call_site=self.call_site,
            prompt_version=self.prompt_version,
            model=telemetry.model,
            gateway=telemetry.gateway or self._configured_gateway(),
            search_engine=telemetry.search_engine or self._configured_search_backend(),
            identity_status=IdentityStatus.NOT_FOUND,
            identity_anchors_used=[],
            outcome=RunOutcome.truncated,
            searches_used=telemetry.searches_used,
            tokens_in=telemetry.tokens_in,
            tokens_out=telemetry.tokens_out,
            truncation_axis="token",
            truncation_mode="truncated_at_bound",
            cost=telemetry.cost,
            claims=[],
            claims_returned=0,
            review_state=ReviewState.pending,
            parent_run_id=self.parent_run_id,
            cache_key=key,
            narrative="",
            unknowns=[
                "routing stopped before the next provider call because prior attempts "
                "consumed the token bound"
            ],
            started_at=started_at,
            completed_at=self._clock(),
        )

    def _claim(self, run_id: RunId, index: int, raw: ResearchOutputClaim) -> ResearchClaim:
        source_date, date_status, broken = _parse_source_date(raw.source_date)
        return ResearchClaim(
            claim_id=ClaimId(f"{run_id}-c{index}"),
            run_id=run_id,
            category=raw.category,
            state=raw.state,
            claim=raw.claim,
            source_url=raw.source_url,
            source_title=raw.source_title,
            source_date=source_date,
            date_status=date_status,
            confidence=raw.confidence,
            anchors=list(raw.anchors),
            # Carried across as the producer wrote it. Validating it against the inventory is
            # the mapper's job, not the connector's: this component transports, it does not
            # decide what resolves (F3.17).
            slot=raw.slot,
            # Issue #321. Same discipline as ``slot``: transported, not judged. Whether the
            # payload types a storable record — and whether its anchor belongs to the profile
            # being mapped — are both the mapper's decisions.
            education=raw.education,
            contact=raw.contact,
            family=raw.family,
            quarantine_reason=BROKEN_DATE_REASON if broken else None,
        )

    def _exhausted_run(self, *, run_id: RunId, key: str, started_at: datetime) -> ResearchRunRecord:
        """Every tier refused or could not answer.

        The result is UNKNOWN plus ``research_exhausted`` — completeness information, never
        evidence about the person (F3.13, Core rail 3). ``identity_status`` is NOT_FOUND
        only because the schema offers no other value: consumers branch on ``outcome``
        first, and this run is not a finding that the household could not be found.
        """
        reason = "; ".join(f"{model}: {detail}" for model, detail in self.last_attempts)
        refused = "refused" in self._last_failure_kinds
        unavailable = "unavailable" in self._last_failure_kinds
        exhaustion_cause: Literal["refused", "unavailable", "mixed"]
        if refused and unavailable:
            exhaustion_cause = "mixed"
        elif unavailable:
            exhaustion_cause = "unavailable"
        else:
            exhaustion_cause = "refused"
        return ResearchRunRecord(
            run_id=run_id,
            evaluation_run_id=self.evaluation_run_id,
            household_id=self.household,
            profile_id=self.profile_id,
            person_id=self.person_id,
            call_site=self.call_site,
            prompt_version=self.prompt_version,
            model=None,
            gateway=self._configured_gateway(),
            search_engine=self._configured_search_backend(),
            identity_status=IdentityStatus.NOT_FOUND,
            identity_anchors_used=[],
            outcome=RunOutcome.exhausted,
            exhaustion_cause=exhaustion_cause,
            claims=[],
            claims_returned=0,
            review_state=ReviewState.pending,
            parent_run_id=self.parent_run_id,
            cache_key=key,
            narrative="",
            unknowns=[
                "all categories — every tier of the routing chain declined or could not "
                "answer; no research was performed"
            ],
            refusal_reason=reason or "routing chain exhausted",
            started_at=started_at,
            completed_at=self._clock(),
        )

    def _persist(self, run: ResearchRunRecord) -> ResearchRunRecord:
        """Persist every run, whatever its outcome (Tech §3).

        An exhausted run initially occupies the logical cache key. Refusal exhaustion
        keeps it for the full research window; transient exhaustion relinquishes it only
        after the bounded recheck interval. Either way the audit row remains persisted.
        """
        self._runs.persist(run)
        return run

    def _configured_gateway(self) -> str | None:
        entry = self._routing_entry()
        return entry.gateway if entry else None

    def _configured_search_backend(self) -> str | None:
        entry = self._routing_entry()
        return entry.search_backend if entry else None

    def _routing_entry(self):  # type: ignore[no-untyped-def]
        task = TASK_FOR_CALL_SITE[self.call_site]
        for entry in self.config.routing.entries:
            if entry.task is task:
                return entry
        return None


class _Telemetry:
    """What the call log knows about one attempt. FR7's provenance substrate."""

    __slots__ = (
        "cost",
        "gateway",
        "model",
        "search_engine",
        "searches_used",
        "tokens_in",
        "tokens_out",
    )

    def __init__(
        self,
        *,
        model: ModelRef | None,
        gateway: str | None,
        search_engine: str | None,
        tokens_in: int,
        tokens_out: int,
        cost: Money,
        searches_used: int,
    ) -> None:
        self.model = model
        self.gateway = gateway
        self.search_engine = search_engine
        self.tokens_in = tokens_in
        self.tokens_out = tokens_out
        self.cost = cost
        self.searches_used = searches_used


def _parse_source_date(raw: str) -> tuple[date | None, DateStatus, bool]:
    """``"YYYY-MM-DD"`` | ``"undated"`` | anything else.

    "The page carries no date" is information and is admitted at capped confidence; a date
    field that is present but unusable is a broken run and is marked for quarantine here so
    it can never reach a slot (F3.18).
    """
    text = (raw or "").strip()
    if text.lower() == UNDATED:
        return None, DateStatus.undated, False
    try:
        return date.fromisoformat(text), DateStatus.dated, False
    except ValueError:
        # Represented as undated so the record is constructible, flagged broken so the
        # mapper quarantines it. The two are different things and stay different.
        return None, DateStatus.undated, True


#: Claim states the pass may produce. ABSENT is not among them and has no member to be.
PRODUCIBLE_CLAIM_STATES: frozenset[ResearchClaimState] = frozenset(ResearchClaimState)

__all__ = [
    "BROKEN_DATE_REASON",
    "PRODUCIBLE_CLAIM_STATES",
    "UNDATED",
    "DeepResearchConnector",
]
