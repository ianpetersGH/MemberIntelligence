"""The routing chain, its identity, and the cache key (F3.13, F3.15, Tech §2).

Three things live here, all of them small and all of them load-bearing:

* **The chain** — the ordered model list a call site attempts, read from config. One
  attempt per tier; a refusal advances the chain and never retries the same model.
* **The chain's identity** (:func:`chain_id`) — a stable name for the *chain*, which is
  what the cache key uses. Keying on the realised model would make "look up before
  calling" impossible, because the realised model is only known after fallthrough, and
  would silently re-roll every run the chain did not answer on tier 1 (Tech §2).
* **The review-policy assertion** — ``research`` decides when a reviewer runs, so it
  checks the declared qualification it depends on rather than assuming someone upstream did.
"""

from __future__ import annotations

import hashlib

from mip_contracts.config import AppConfig, ReviewPolicyConfig, RoutingEntry, RoutingTable
from mip_contracts.enums import CallSite, TaskKind
from mip_contracts.errors import ConfigError
from mip_contracts.ids import ModelRef

#: Which producer task kind each call site routes to (Tech §6).
TASK_FOR_CALL_SITE: dict[CallSite, TaskKind] = {
    CallSite.R1: TaskKind.research_r1,
    CallSite.R2: TaskKind.research_r2,
    CallSite.R3: TaskKind.research_r3,
    CallSite.R4: TaskKind.research_r4,
}

#: The MVP's two-model R2 chain and its distinct reviewer (`12` §5). Data, not code: the
#: step-9 bench picks the default chain on results, and that is a config edit.
MVP_R2_CHAIN: tuple[ModelRef, ...] = (
    ModelRef("anthropic/claude-sonnet-4"),
    ModelRef("x-ai/grok-4"),
)
MVP_REVIEW_CHAIN: tuple[ModelRef, ...] = (ModelRef("x-ai/grok-4.3"),)
#: R1 is not wired in the MVP (the registry refuses it), but its chain is config the moment
#: Stage 1.5 arrives — a local model plus a search harness, at ~$0 marginal (`12` §5).
MVP_R1_CHAIN: tuple[ModelRef, ...] = (ModelRef("local/qwen3-30b"),)
# ASSUMPTION(Phase 4.3): the plan permits any cheap model for R3. Flash-lite is already
# the shipped low-cost structured-output lane and R3 receives no search budget.
MVP_R3_CHAIN: tuple[ModelRef, ...] = (ModelRef("google/gemini-2.5-flash-lite"),)


def mvp_routing_table() -> RoutingTable:
    """The MVP routing table: a two-model R2 chain, reviewed by a third, distinct model."""
    return RoutingTable(
        entries=[
            RoutingEntry(
                task=TaskKind.research_r1,
                chain=list(MVP_R1_CHAIN),
                search_backend="brave",
            ),
            RoutingEntry(
                task=TaskKind.research_r2,
                chain=list(MVP_R2_CHAIN),
                gateway="openrouter",
                search_backend="provider_native",
            ),
            RoutingEntry(task=TaskKind.research_r3, chain=list(MVP_R3_CHAIN)),
            RoutingEntry(
                task=TaskKind.research_r4,
                chain=[ModelRef("anthropic/claude-sonnet-5")],
                gateway="openrouter",
                search_backend="provider_native",
            ),
            RoutingEntry(task=TaskKind.research_review, chain=list(MVP_REVIEW_CHAIN)),
        ]
    )


def mvp_research_config(**overrides: object) -> AppConfig:
    """An :class:`AppConfig` wired for the MVP research pass."""
    settings: dict[str, object] = {"routing": mvp_routing_table()}
    settings.update(overrides)
    return AppConfig(**settings)  # type: ignore[arg-type]


def assert_review_policies_valid(routing: RoutingTable, review: ReviewPolicyConfig) -> None:
    """Delegate review-route qualification to the contracts-owned policy validator."""
    from mip_contracts.config import assert_review_policies_valid as validate

    validate(routing, review)


def chain_for(config: AppConfig, call_site: CallSite) -> list[ModelRef]:
    """The ordered chain for a call site. An empty chain is a configuration error."""
    if call_site is CallSite.RETRIEVAL:
        raise ConfigError("retrieval runs are never routed through LLMService")
    chain = config.routing.chain_for(TASK_FOR_CALL_SITE[call_site])
    if not chain:
        raise ConfigError(
            f"no routing chain configured for {TASK_FOR_CALL_SITE[call_site]}; a research "
            "pass with nowhere to route is a config error, not an empty result"
        )
    return list(chain)


def chain_id(chain: list[ModelRef] | tuple[ModelRef, ...]) -> str:
    """A stable, order-sensitive identity for a routing chain.

    Order matters: ``[claude, grok]`` and ``[grok, claude]`` are different chains that will
    answer differently, so they must not share a cache entry.
    """
    if not chain:
        raise ConfigError("a routing chain must have at least one tier")
    joined = "|".join(str(model) for model in chain)
    digest = hashlib.sha256(joined.encode()).hexdigest()
    return f"chain-{digest[:12]}"


def cache_key(
    household: str,
    call_site: CallSite,
    prompt_version: str,
    chain: str,
    window: str,
) -> str:
    """``(household, call_site, prompt_version, chain_id, window)`` — Tech §2.

    ``call_site`` is in the key because R1 and R2 can terminate on the same local model.
    ``prompt_version`` is in the key because a prompt bump *should* re-research (F3.15,
    MVP step 10) rather than serve output the new prompt never produced.
    """
    return f"{household}|{call_site.value}|{prompt_version}|{chain}|{window}"


__all__ = [
    "MVP_R1_CHAIN",
    "MVP_R2_CHAIN",
    "MVP_R3_CHAIN",
    "MVP_REVIEW_CHAIN",
    "TASK_FOR_CALL_SITE",
    "assert_review_policies_valid",
    "cache_key",
    "chain_for",
    "chain_id",
    "mvp_research_config",
    "mvp_routing_table",
]
