"""Configuration for the LLMService (Tech §1 "Secrets/config", Tech §6).

Two halves, deliberately kept apart:

* :class:`ProviderSecrets` — gateway and local-HTTP credentials may come from the
  environment allowlist; direct-provider credentials require explicit programmatic
  injection. Keys never appear in a versioned config object (``AppConfig`` in
  ``contracts`` says the same).
* :class:`LLMConfig` — the ``config.yaml`` half: the routing table, per-model pricing,
  bounds, and the gateway-vs-direct decision. **Model IDs live here, never in code.**

:func:`load_llm_config` is where the F8.2b load-time refusal happens: a configuration whose
review policy is unqualified raises
:class:`~mip_contracts.errors.ReviewPolicyUnqualified` and the process does not start.
"""

from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, cast

import yaml
from mip_contracts.config import ReviewPolicyConfig, RoutingEntry, RoutingTable
from mip_contracts.enums import TaskKind
from mip_contracts.errors import ConfigError
from mip_contracts.ids import ModelRef, Money
from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)

#: The task kinds a config MUST route or the service cannot start. Deliberately narrower
#: than ``mip_llm.MVP_TASK_KINDS``: ``research_r1`` is *served* (Phase 2 step 2.8) but a
#: deployment that only runs the deep pass is still a valid deployment, and a required row
#: would break every existing config on upgrade. An unrouted served task raises
#: ``ConfigError`` when it is actually called, which is the honest moment.
_MVP_TASKS = (TaskKind.research_r2, TaskKind.research_review)

#: Served but not required. ``light_score`` (Phase 2 step 2.7) and ``research_r1`` (step
#: 2.8) are ladder rungs config turns on (step 2.9), so a config without them is a
#: legitimate deployment rather than a broken one — a config *with* them gets the same
#: serviceability check as everything else.
_OPTIONAL_TASKS = (
    TaskKind.light_score,
    TaskKind.research_r1,
    TaskKind.research_r2_panel,
    TaskKind.research_r3,
)

#: Kept in sync with orchestrator's profile selector without introducing an upward package
#: dependency: the standalone smoke and live-R2 utilities intentionally import only ``llm``.
LLM_COST_PROFILE_ENV_VAR = "MIP_LLM_COST_PROFILE"
DEFAULT_LLM_COST_PROFILE = "mid"

#: Subscription CLI model surface deliberately starts narrow. Model names stay explicit
#: so a typo or an OpenRouter-only route cannot silently cross into a local subscription.
CODEX_GPT_MODELS = frozenset({"gpt-5.6-luna", "gpt-5.6-terra", "gpt-5.6-sol"})


class ProviderSecrets(BaseModel):
    """Provider credentials, structurally separated by how they may be supplied.

    The shipped gateway and deliberately narrow local-HTTP transport may discover their
    allowlisted environment names. Direct Anthropic/Gemini credentials remain possible
    for an embedding application, but only as explicit constructor arguments.
    """

    model_config = ConfigDict(extra="forbid")

    anthropic_api_key: SecretStr | None = None
    gemini_api_key: SecretStr | None = None
    gateway_api_key: SecretStr | None = None
    local_http_api_key: SecretStr | None = None

    @classmethod
    def from_environment(cls) -> ProviderSecrets:
        """Read only the explicitly allowlisted live transport credentials."""
        key = os.getenv("MIP_LLM_GATEWAY_API_KEY") or os.getenv("OPENROUTER_API_KEY")
        local_key = os.getenv("MIP_LLM_LOCAL_HTTP_API_KEY")
        return cls(
            gateway_api_key=cast(SecretStr | None, key),
            local_http_api_key=cast(SecretStr | None, local_key),
        )

    def reveal(self, name: str) -> str | None:
        secret: SecretStr | None = getattr(self, name)
        return secret.get_secret_value() if secret is not None else None


class ModelPricing(BaseModel):
    """Per-model rates, in dollars. Data, so a price change is a config edit (E.10)."""

    model_config = ConfigDict(extra="forbid")

    input_per_mtok: Decimal = Decimal(0)
    output_per_mtok: Decimal = Decimal(0)
    #: Provider-native search is billed per request on some providers, per call on others.
    per_search: Decimal = Decimal(0)
    #: Some providers switch both token rates once the prompt reaches a context tier.
    #: Keeping the threshold with the rates prevents a plausible-looking flat estimate
    #: from silently undercounting long research calls.
    high_context_threshold_tokens: int | None = Field(default=None, gt=0)
    high_context_input_per_mtok: Decimal | None = None
    high_context_output_per_mtok: Decimal | None = None

    @model_validator(mode="after")
    def _high_context_tier_is_complete(self) -> ModelPricing:
        tier = (
            self.high_context_threshold_tokens,
            self.high_context_input_per_mtok,
            self.high_context_output_per_mtok,
        )
        if any(value is not None for value in tier) and not all(
            value is not None for value in tier
        ):
            raise ValueError("high-context pricing requires a threshold and both token rates")
        return self

    def token_rates(self, *, tokens_in: int) -> tuple[Decimal, Decimal]:
        if (
            self.high_context_threshold_tokens is not None
            and tokens_in >= self.high_context_threshold_tokens
        ):
            # Completeness is guaranteed by the validator above.
            return (
                cast(Decimal, self.high_context_input_per_mtok),
                cast(Decimal, self.high_context_output_per_mtok),
            )
        return self.input_per_mtok, self.output_per_mtok


class ModelReasoning(BaseModel):
    """Per-model reasoning controls sent through a capable gateway.

    This deliberately belongs to the model routing configuration rather than to a prompt or
    call site.  A model is the unit OpenRouter advertises as supporting a given effort level,
    while tasks retain ownership of when that model is called.  Direct-provider adapters do
    not yet expose this portable control, so the value is simply unused outside the gateway
    path.
    """

    model_config = ConfigDict(extra="forbid")

    effort: Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]
    #: Keep internal reasoning out of the response payload and its durable call records.
    #: It still occurs, and is still billed as output tokens by providers that charge for it.
    exclude: bool = True


class GatewayConfig(BaseModel):
    """Tech open Q4a. Gateway-vs-direct is a config difference behind one interface."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    base_url: str = "https://openrouter.ai/api/v1"
    #: The gateway's "run this model with native web search" marker.
    online_suffix: str = ":online"
    #: Sent as OpenRouter's attribution headers; harmless elsewhere.
    referer: str | None = None
    title: str | None = "Membership Intelligence Program"


class LocalHTTPConfig(BaseModel):
    """The small authenticated OpenAI-compatible transport used by ``local/*`` routes."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = False
    #: OpenAI-compatible API root, including ``/v1``. No host is assumed by the package.
    base_url: AnyHttpUrl | None = None

    @model_validator(mode="after")
    def _enabled_transport_has_a_tls_base_url(self) -> LocalHTTPConfig:
        if not self.enabled:
            return self
        if not self.base_url:
            raise ValueError("local_http.enabled requires base_url")
        if self.base_url.scheme != "https":
            raise ValueError("local_http.base_url must use https")
        if self.base_url.username is not None or self.base_url.password is not None:
            raise ValueError("local_http.base_url must not contain userinfo credentials")
        if self.base_url.query is not None:
            raise ValueError("local_http.base_url must not contain a query")
        if self.base_url.fragment is not None:
            raise ValueError("local_http.base_url must not contain a fragment")
        return self


class AnthropicProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: The server-side web-search tool version. A config value because the accepted
    #: string is model-generation dependent.
    web_search_tool_type: str = "web_search_20260209"
    search_engine: str = "anthropic_web_search"


class GeminiProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    search_engine: str = "google_search_grounding"


class LLMExecutionConfig(BaseModel):
    """Where an LLM call executes: OpenRouter/API remotely or Codex on this Mac."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["remote", "local"] = "remote"
    #: Kept explicit in the serialized config/snapshot. The local adapter is never a
    #: production multi-user transport and may only be composed by the loopback workbench.
    local_only: bool = True

    @model_validator(mode="after")
    def _local_execution_is_local_only(self) -> LLMExecutionConfig:
        if self.kind == "local" and not self.local_only:
            raise ValueError("local LLM execution is fixed local_only=true")
        return self


class CodexCliConfig(BaseModel):
    """Local subscription CLI settings; auth remains owned by the installed CLI."""

    model_config = ConfigDict(extra="forbid")

    executable: str = Field(default="codex", min_length=1)
    minimum_version: str = Field(default="0.146.0", pattern=r"^\d+\.\d+\.\d+$")
    search_mode: Literal["live", "indexed", "cached"] = "live"


class Limits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: Bounded retry on schema mismatch (Tech §6, Architecture B.3). Total provider calls
    #: for one ``complete()`` is ``1 + max_schema_retries``.
    max_schema_retries: int = Field(default=2, ge=0, le=5)
    request_timeout_s: float = Field(default=600.0, gt=0)
    #: Provider/deployment hard ceiling for output tokens. This is independent of a
    #: research run's total input-plus-output budget carried by its payload.
    provider_output_ceiling: int = Field(default=60_000, gt=0)
    #: Configured output cap sent to the provider after the provider ceiling is applied.
    max_output_tokens: int = Field(default=8_000, gt=0)


class LLMConfig(BaseModel):
    """The ``config.yaml`` ``llm:`` block, as a schema."""

    model_config = ConfigDict(extra="forbid")

    routing: RoutingTable
    review: ReviewPolicyConfig = Field(default_factory=ReviewPolicyConfig)
    execution: LLMExecutionConfig = Field(default_factory=LLMExecutionConfig)
    limits: Limits = Field(default_factory=Limits)
    gateway: GatewayConfig = Field(default_factory=GatewayConfig)
    local_http: LocalHTTPConfig = Field(default_factory=LocalHTTPConfig)
    anthropic: AnthropicProviderConfig = Field(default_factory=AnthropicProviderConfig)
    gemini: GeminiProviderConfig = Field(default_factory=GeminiProviderConfig)
    codex_cli: CodexCliConfig = Field(default_factory=CodexCliConfig)
    pricing: dict[ModelRef, ModelPricing] = Field(default_factory=dict)
    #: Optional per-model reasoning settings.  The gateway emits the standard OpenRouter
    #: ``reasoning`` object only for models named here, avoiding unsupported parameters for
    #: cheaper non-reasoning models.
    model_reasoning: dict[ModelRef, ModelReasoning] = Field(default_factory=dict)
    #: Domain exclusion policy has been retired per #465 (2026-08-29). LLM provider requests
    #: do not send blocked_domains, exclude_domains, or include_domains.
    blocked_domains: tuple[str, ...] = ()

    @field_validator("blocked_domains")
    @classmethod
    def _validate_blocked_domains_empty(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if v:
            raise ValueError(
                "blocked_domains has been retired per #465 and must remain empty; "
                "providers receive no domain-exclusion policy."
            )
        return ()

    @model_validator(mode="after")
    def _mvp_surface_is_configured(self) -> LLMConfig:
        from mip_llm import assert_review_policies_valid

        assert_review_policies_valid(
            self.routing,
            self.review,
            local_execution=self.execution.kind == "local",
        )
        for task in _MVP_TASKS:
            if not self.routing.chain_for(task):
                raise ValueError(
                    f"routing has no chain for {task}; the MVP llm surface serves "
                    f"{[t.value for t in _MVP_TASKS]} and cannot start without both"
                )
        configured = {model for entry in self.routing.entries for model in entry.chain}
        local_models = {model for model in configured if str(model).startswith("local/")}
        malformed_local = sorted(
            str(model) for model in local_models if not str(model).split("/", 1)[1]
        )
        if self.local_http.enabled and malformed_local:
            raise ValueError(f"local/* routes require the server model ID: {malformed_local}")
        missing = sorted(str(model) for model in configured - set(self.pricing))
        if missing:
            raise ValueError(f"configured model(s) have no pricing row: {missing}")
        if self.execution.kind == "local":
            if self.gateway.enabled:
                raise ValueError("local LLM execution cannot enable the remote gateway")
            unsupported = sorted(
                str(model)
                for model in configured
                if not str(model).startswith("codex/")
                or str(model).split("/", 1)[-1] not in CODEX_GPT_MODELS
            )
            if unsupported:
                raise ValueError(
                    "local LLM execution currently supports only "
                    f"{sorted(CODEX_GPT_MODELS)} under the codex/ namespace; got {unsupported}"
                )
        return self

    def chain_for(self, task: TaskKind) -> list[ModelRef]:
        return self.routing.chain_for(task)

    def entry_for(self, task: TaskKind) -> RoutingEntry | None:
        for entry in self.routing.entries:
            if entry.task is task:
                return entry
        return None

    def price(self, model: ModelRef) -> ModelPricing:
        try:
            return self.pricing[model]
        except KeyError as exc:
            raise ConfigError(f"model {model!r} has no pricing row") from exc

    def reasoning_for(self, model: ModelRef) -> ModelReasoning | None:
        return self.model_reasoning.get(model)

    def cost_of(
        self, model: ModelRef, *, tokens_in: int, tokens_out: int, searches: int = 0
    ) -> Money:
        rates = self.price(model)
        input_rate, output_rate = rates.token_rates(tokens_in=tokens_in)
        million = Decimal(1_000_000)
        total = (
            Decimal(tokens_in) / million * input_rate
            + Decimal(tokens_out) / million * output_rate
            + Decimal(searches) * rates.per_search
        )
        return Money(total.quantize(Decimal("0.000001")))


def assert_mvp_routing_is_serviceable(config: LLMConfig, providers: set[str]) -> None:
    """Every model in an MVP chain must name a provider this build can actually reach.

    A chain entry that silently could not be dispatched would surface as an outage in the
    middle of a research run rather than at start-up, which is exactly backwards.
    """
    if config.execution.kind == "local":
        return
    for task in (*_MVP_TASKS, *_OPTIONAL_TASKS):
        for model in config.chain_for(task):
            vendor = str(model).split("/", 1)[0]
            if vendor == "local":
                if not config.local_http.enabled:
                    raise ConfigError(f"{task}: local/* routing requires local_http.enabled")
                continue
            if config.gateway.enabled:
                continue
            if vendor not in providers:
                raise ConfigError(
                    f"{task}: no direct adapter for vendor {vendor!r} (model {model!r}); "
                    f"known vendors are {sorted(providers)}. Enable the gateway or pin a "
                    "model this build can route."
                )


def load_llm_config(
    path: str | Path,
    *,
    section: str = "llm",
    llm_cost_profile: str | None = None,
) -> LLMConfig:
    """Load ``config.yaml`` and refuse unqualified review policies at start-up.

    The routing table is constructed without pydantic's final model validation first, so
    the policy assertion can consistently raise ``ReviewPolicyUnqualified``.
    """

    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: expected a mapping at the top level")
    block = _selected_llm_block(raw, section=section, llm_cost_profile=llm_cost_profile)
    if not isinstance(block, dict):
        raise ConfigError(f"{path}: {section!r} must be a mapping")

    return build_llm_config(block)


def _selected_llm_block(
    document: dict[str, Any], *, section: str, llm_cost_profile: str | None
) -> dict[str, Any] | Any:
    """Read this component's block from a flat file or the root profile container.

    ``mip_llm`` deliberately cannot import orchestrator just to read a configuration file:
    its smoke-test and live-R2 entry points are independent delivery artefacts.  They still
    need to honor the same operator profile as the composed CLI, so this small reader only
    extracts the selected profile's ``llm`` mapping; cross-component profile consistency is
    validated by orchestrator when it composes a complete application config.
    """
    profile_container = document.get("llm_profiles")
    if profile_container is None:
        return document.get(section, document)
    if section != "llm":
        return document.get(section, document)
    if not isinstance(profile_container, dict):
        raise ConfigError("llm_profiles must be a mapping")
    profiles = profile_container.get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        raise ConfigError("llm_profiles.profiles must be a non-empty mapping")
    selected = (
        llm_cost_profile
        or os.getenv(LLM_COST_PROFILE_ENV_VAR)
        or profile_container.get("default", DEFAULT_LLM_COST_PROFILE)
    )
    if not isinstance(selected, str) or not selected:
        raise ConfigError("llm cost profile must be a non-empty string")
    profile = profiles.get(selected)
    if not isinstance(profile, dict):
        raise ConfigError(
            f"unknown LLM cost profile {selected!r}; available profiles: {sorted(profiles)}"
        )
    seen = {selected}
    while set(profile) == {"alias_of"}:
        target = profile["alias_of"]
        if not isinstance(target, str) or not target or target in seen:
            raise ConfigError(f"invalid LLM cost profile alias {selected!r}")
        seen.add(target)
        target_profile = profiles.get(target)
        if not isinstance(target_profile, dict):
            raise ConfigError(
                f"LLM cost profile alias {selected!r} names unknown profile {target!r}"
            )
        profile = target_profile
    llm = profile.get("llm")
    if isinstance(llm, dict) and "routing" in llm:
        raise ConfigError(
            f"LLM cost profile {selected!r} still declares dead key 'llm.routing'; "
            "remove it because the service routing is derived from 'routing.entries'"
        )
    app_routing = profile.get("routing")
    if isinstance(llm, dict) and isinstance(app_routing, dict) and "entries" in app_routing:
        llm = dict(llm)
        llm["routing"] = app_routing["entries"]
    if isinstance(llm, dict) and "review" in profile:
        llm = dict(llm)
        llm["review"] = profile["review"]
    return llm


def build_llm_config(block: dict[str, Any]) -> LLMConfig:
    """The parsed-mapping half of :func:`load_llm_config`, exposed for tests."""
    from mip_llm import assert_review_policies_valid

    payload = dict(block)
    raw_routing = payload.pop("routing", None)
    if raw_routing is None:
        raise ConfigError("llm config has no 'routing' block; there is nothing to route")

    try:
        entries = [RoutingEntry.model_validate(item) for item in raw_routing]
    except Exception as exc:  # pragma: no cover - message shape only
        raise ConfigError(f"invalid routing entry: {exc}") from exc

    try:
        review = ReviewPolicyConfig.model_validate(payload.pop("review", {}))
        execution = LLMExecutionConfig.model_validate(payload.get("execution", {}))
    except ValueError as exc:
        raise ConfigError(f"invalid review policy: {exc}") from exc

    # Assert before the final config model so callers receive the typed policy refusal.
    assert_review_policies_valid(
        RoutingTable.model_construct(entries=entries),
        review,
        local_execution=execution.kind == "local",
    )

    try:
        return LLMConfig(routing=RoutingTable(entries=entries), review=review, **payload)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


__all__ = [
    "AnthropicProviderConfig",
    "CODEX_GPT_MODELS",
    "CodexCliConfig",
    "GatewayConfig",
    "GeminiProviderConfig",
    "LLMConfig",
    "LLMExecutionConfig",
    "LocalHTTPConfig",
    "LLM_COST_PROFILE_ENV_VAR",
    "Limits",
    "ModelReasoning",
    "ModelPricing",
    "ProviderSecrets",
    "assert_mvp_routing_is_serviceable",
    "build_llm_config",
    "load_llm_config",
]
