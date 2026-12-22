"""``DeepResearchConnector`` — cache, chain, bounds, truncation, provenance (Tech §3)."""

from __future__ import annotations

from research_doubles import ChainLLM, golden_payload, outage, refusal, serving

from mip_contracts.config import ResearchBounds
from mip_contracts.enums import CallSite, IdentityStatus, ReviewState, RunOutcome, TaskKind
from mip_contracts.ids import ModelRef, PersonId, ProfileId, RunId
from mip_contracts.research import RESEARCH_COMPLETENESS
from mip_contracts.testing import GOLDEN_MANUAL_SEED
from mip_contracts.testing.conformance import check_research_connector_conformance
from mip_contracts.testing.golden import HH_JORDAN, PRODUCER_MODEL
from mip_research import DeepResearchConnector, build_seed, chain_id, mvp_research_config
from mip_research.prompts import PROMPT_VERSION

CONFIG = mvp_research_config()
SEED = build_seed(GOLDEN_MANUAL_SEED)


def _connector(store, llm, config=None, call_site=CallSite.R2) -> DeepResearchConnector:
    return DeepResearchConnector(
        household=HH_JORDAN,
        llm=llm,
        runs=store,
        config=config or CONFIG,
        call_site=call_site,
    )


def test_connector_conformance(store, llm) -> None:
    check_research_connector_conformance(_connector(store, llm))


def test_completeness_is_the_constant_unestablished(store, llm) -> None:
    """There is no configuration under which a research pass produces a negative (F3.11)."""
    connector = _connector(store, llm)
    assert connector.completeness == RESEARCH_COMPLETENESS == "unestablished"
    assert DeepResearchConnector.completeness == "unestablished"


def test_the_cache_key_is_chain_shaped_not_model_shaped(store, llm) -> None:
    """Keying on the realised model would make look-up-before-calling impossible, because
    the model is only known after fallthrough (Tech §2)."""
    connector = _connector(store, llm)
    key = connector.cache_key_for("2026-H2")

    assert key == (
        f"{HH_JORDAN}|R2|{PROMPT_VERSION}|"
        f"{chain_id(list(CONFIG.routing.chain_for(TaskKind.research_r2)))}|2026-H2"
    )
    assert str(PRODUCER_MODEL) not in key


def test_cache_generation_is_additive_and_zero_preserves_the_legacy_key(store, llm) -> None:
    legacy = _connector(store, llm)
    explicit_zero = DeepResearchConnector(
        household=HH_JORDAN,
        llm=llm,
        runs=store,
        config=CONFIG,
        generation=0,
    )
    bumped = DeepResearchConnector(
        household=HH_JORDAN,
        llm=llm,
        runs=store,
        config=CONFIG,
        generation=1,
    )

    assert legacy.cache_key_for("2026-H2") == (
        "hh-jordan-vale|R2|12-v2.9|chain-4cf4e0d0bb59|2026-H2"
    )
    assert explicit_zero.cache_key_for("2026-H2") == legacy.cache_key_for("2026-H2")
    assert bumped.cache_key_for("2026-H2") == (
        "hh-jordan-vale|gen:1|R2|12-v2.9|chain-4cf4e0d0bb59|2026-H2"
    )


def test_identical_seed_and_anchor_generation_reuses_one_dispatch(store, llm) -> None:
    first = DeepResearchConnector(
        household=HH_JORDAN,
        llm=llm,
        runs=store,
        config=CONFIG,
        profile_id=ProfileId("prof-generation"),
        person_id=PersonId("person-generation"),
        anchor_digest="abcdef123456",
        generation=1,
    )
    duplicate = DeepResearchConnector(
        household=HH_JORDAN,
        llm=llm,
        runs=store,
        config=CONFIG,
        profile_id=ProfileId("prof-generation"),
        person_id=PersonId("person-generation"),
        anchor_digest="abcdef123456",
        generation=1,
    )

    first_run = first.research(SEED, "2026-H2")
    duplicate_run = duplicate.research(SEED, "2026-H2")

    assert duplicate_run.run_id == first_run.run_id
    assert duplicate.last_cache_hit is True
    assert len(llm.calls) == 1


def test_a_cache_hit_short_circuits_before_the_first_call(store, llm) -> None:
    connector = _connector(store, llm)
    first = connector.research(SEED, "2026-H2")
    assert connector.last_cache_hit is False

    second = connector.research(SEED, "2026-H2")

    assert connector.last_cache_hit is True
    assert second.run_id == first.run_id
    assert len(llm.calls) == 1


def test_a_different_window_is_a_different_run(store, llm) -> None:
    connector = _connector(store, llm)
    first = connector.research(SEED, "2026-H1")
    second = connector.research(SEED, "2026-H2")

    assert first.run_id != second.run_id
    assert len(llm.calls) == 2


def test_an_outage_advances_the_chain_exactly_like_a_refusal(store) -> None:
    llm = ChainLLM([outage("m/one"), golden_payload("confirmed_substantial")])
    run = _connector(store, llm).research(SEED, "2026-H2")

    assert llm.attempts == 2
    assert run.identity_status is IdentityStatus.CONFIRMED


def test_the_attempt_log_records_what_each_tier_did(store) -> None:
    llm = ChainLLM([refusal("m/one"), golden_payload("confirmed_substantial")])
    connector = _connector(store, llm)
    connector.research(SEED, "2026-H2")

    assert [detail.split(":")[0] for _, detail in connector.last_attempts] == [
        "refused",
        "answered",
    ]
    assert connector.last_attempts[0][0] == connector.routing_chain[0]


def test_the_producing_model_is_provenance(store) -> None:
    """FR7 / Core rail 4: the model that produced a claim is provenance, not metadata."""
    llm = serving("confirmed_substantial", model=ModelRef("anthropic/claude-sonnet-4"))
    run = _connector(store, llm).research(SEED, "2026-H2")

    assert run.model == ModelRef("anthropic/claude-sonnet-4")
    assert run.gateway == "openrouter"
    assert run.search_engine == "provider_native"
    assert run.tokens_in and run.tokens_out
    assert run.prompt_version == PROMPT_VERSION


def test_a_run_persists_before_the_caller_ever_sees_it(store, llm) -> None:
    run = _connector(store, llm).research(SEED, "2026-H2")

    assert store.lookup(run.cache_key) is not None
    assert run.review_state is ReviewState.pending, "the gate has not run yet"


def test_a_source_supplied_title_survives_the_production_connector_and_store(store) -> None:
    payload = golden_payload("confirmed_substantial")
    payload["claims"][0]["source_title"] = "Authoritative synthetic filing title"
    run = _connector(store, ChainLLM([payload])).research(SEED, "2026-H2")

    assert run.claims[0].source_title == "Authoritative synthetic filing title"
    persisted = store.lookup(run.cache_key)
    assert persisted is not None
    assert persisted.claims[0].source_title == "Authoritative synthetic filing title"


def test_a_bounded_run_that_hits_its_search_ceiling_is_truncated(store) -> None:
    config = mvp_research_config(research=ResearchBounds(r2_max_searches=3))
    llm = serving("truncated_partial", searches_used=3)

    run = _connector(store, llm, config=config).research(SEED, "2026-H2")

    assert run.outcome is RunOutcome.truncated
    assert run.searches_used == 3
    assert run.claims_returned == 2


def test_a_bounded_run_that_hits_its_token_ceiling_is_truncated(store, llm) -> None:
    config = mvp_research_config(research=ResearchBounds(r2_max_tokens=120))

    run = _connector(store, llm, config=config).research(SEED, "2026-H2")

    assert run.outcome is RunOutcome.truncated
    assert run.tokens_in + run.tokens_out >= 120


def test_the_r1_call_site_carries_its_own_tighter_bounds(store, llm) -> None:
    connector = _connector(store, llm, call_site=CallSite.R1)

    assert connector.max_searches == CONFIG.research.r1_max_searches
    assert connector.max_tokens == CONFIG.research.r1_max_tokens
    assert connector.max_searches < CONFIG.research.r2_max_searches


def test_each_attempt_pins_its_own_rung_and_carries_the_rendered_prompt(store) -> None:
    """The real ``mip_llm`` widens ``complete`` with ``model=`` and ``prompt=``: the chain
    is walked here, one rung pinned per attempt, and the `12` prompt is handed over rather
    than rendered downstream."""

    class WideningLLM:
        def __init__(self) -> None:
            self.seen: list[tuple[ModelRef, str]] = []
            self._inner = serving("confirmed_substantial")

        def complete(self, task, payload, schema, *, model=None, prompt=None):
            self.seen.append((model, prompt.system))
            if len(self.seen) == 1:
                raise refusal(str(model))
            return self._inner.complete(task, payload, schema)

        def cost_report(self):
            return self._inner.cost_report()

    llm = WideningLLM()
    connector = _connector(store, llm)
    connector.research(SEED, "2026-H2")

    assert [model for model, _ in llm.seen] == connector.routing_chain
    system = connector.rendered_prompt(SEED).system
    assert all(seen == system for _, seen in llm.seen)
    assert "PUBLIC SOURCES AND CITATION PROVENANCE" in system


def test_the_frozen_three_argument_signature_still_works(store, llm) -> None:
    """``contracts``' own fake implements the frozen protocol exactly. The connector must
    not require the widened one."""
    run = _connector(store, llm).research(SEED, "2026-H2")
    assert run.identity_status is IdentityStatus.CONFIRMED


def test_an_undated_source_is_admitted_as_a_state_not_a_rejection(store, llm) -> None:
    run = _connector(store, llm).research(SEED, "2026-H2")
    undated = [claim for claim in run.claims if claim.date_status.value == "undated"]

    assert len(undated) == 1
    assert undated[0].source_date is None
    assert undated[0].quarantine_reason is None, "undated is admitted at capped confidence"


def test_cache_key_anchor_digest_composition_and_legacy_household(store, llm) -> None:
    prof_id = ProfileId("prof-ck-test")
    person_id = PersonId("person-ck-test")

    # 1. Profiled connector without anchor digest: byte-identical to standard key
    conn_no_anchor = DeepResearchConnector(
        household=HH_JORDAN,
        llm=llm,
        runs=store,
        config=CONFIG,
        profile_id=prof_id,
        person_id=person_id,
    )
    key_no_anchor = conn_no_anchor.cache_key_for("2026-H2")
    assert key_no_anchor.startswith(f"{HH_JORDAN}|profile:{prof_id}|")
    assert "anchors:" not in key_no_anchor

    # 2. Profiled connector with anchor digest: appends |anchors:{digest}
    conn_with_anchor = DeepResearchConnector(
        household=HH_JORDAN,
        llm=llm,
        runs=store,
        config=CONFIG,
        profile_id=prof_id,
        person_id=person_id,
        anchor_digest="abcdef123456",
    )
    key_with_anchor = conn_with_anchor.cache_key_for("2026-H2")
    assert key_with_anchor.startswith(f"{HH_JORDAN}|profile:{prof_id}|anchors:abcdef123456|")
    assert key_with_anchor != key_no_anchor

    # 3. Legacy household cache key: unaffected by anchor_digest
    conn_legacy = DeepResearchConnector(
        household=HH_JORDAN,
        llm=llm,
        runs=store,
        config=CONFIG,
        profile_id=prof_id,
        person_id=person_id,
        legacy_household_cache_key=True,
        anchor_digest="abcdef123456",
    )
    key_legacy = conn_legacy.cache_key_for("2026-H2")
    assert key_legacy.startswith(f"{HH_JORDAN}|")
    assert "anchors:" not in key_legacy
    assert "profile:" not in key_legacy


def test_lineage_parent_run_id_persisted_on_records(store) -> None:
    parent_id = RunId("run-parent-123456")
    prof_id = ProfileId("prof-lineage")
    person_id = PersonId("person-lineage")

    # 1. Success run records parent_run_id
    llm_ok = serving("confirmed_substantial")
    conn_ok = DeepResearchConnector(
        household=HH_JORDAN,
        llm=llm_ok,
        runs=store,
        config=CONFIG,
        profile_id=prof_id,
        person_id=person_id,
        parent_run_id=parent_id,
    )
    run_ok = conn_ok.research(SEED, "2026-H2")
    assert run_ok.parent_run_id == parent_id
    persisted_ok = store.get_run(run_ok.run_id)
    assert persisted_ok is not None
    assert persisted_ok.parent_run_id == parent_id

    # 2. Bounded stop run records parent_run_id
    config_trunc = mvp_research_config(research=ResearchBounds(r2_max_tokens=10))
    llm_trunc = serving("confirmed_substantial")
    conn_trunc = DeepResearchConnector(
        household=HH_JORDAN,
        llm=llm_trunc,
        runs=store,
        config=config_trunc,
        profile_id=prof_id,
        person_id=person_id,
        parent_run_id=parent_id,
    )
    run_trunc = conn_trunc.research(SEED, "2026-H1")
    assert run_trunc.parent_run_id == parent_id

    # 3. Exhausted run records parent_run_id
    llm_exhausted = ChainLLM([refusal("m1"), refusal("m2")])
    conn_exhausted = DeepResearchConnector(
        household=HH_JORDAN,
        llm=llm_exhausted,
        runs=store,
        config=CONFIG,
        profile_id=prof_id,
        person_id=person_id,
        parent_run_id=parent_id,
    )
    run_exhausted = conn_exhausted.research(SEED, "2026-H3")
    assert run_exhausted.outcome is RunOutcome.exhausted
    assert run_exhausted.parent_run_id == parent_id
