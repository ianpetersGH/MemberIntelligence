"""The one provider interface behind which gateway-vs-direct is a config difference.

Architecture B.3 gives ``llm`` the "provider SDK / gateway adapters and the
gateway-vs-direct decision". Everything above this seam — routing, schema validation,
bounded retry, cost accounting — is provider-agnostic; everything below it is one vendor's
wire format.

Adapters raise only the two transport-shaped errors: :class:`LLMRefused` for a policy
decline (never internally retried for research tasks, F3.13) and :class:`LLMUnavailable`
for an outage. Schema problems are not an adapter's business.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from mip_contracts.errors import LLMUnavailable
from mip_contracts.ids import Money


@dataclass(frozen=True)
class Citation:
    """A source the provider says it used.

    Kept because the gateway smoke test (Tech open Q4a) is precisely a question about
    whether these survive, and because `13` §3 notes citation spans are *better*
    provenance than the `12` §4 schema currently asks for.
    """

    url: str
    title: str = ""
    snippet: str = ""


@dataclass(frozen=True)
class ProviderRequest:
    """A single provider call. Prompt content comes from the producer (see ``prompts``)."""

    model: str
    system: str
    user: str
    max_output_tokens: int
    #: 0 disables the provider's web-search tool entirely (F3.14 ceilings).
    max_searches: int = 0
    #: Gateway-normalized reasoning effort. ``None`` leaves the model's default intact.
    reasoning_effort: str | None = None
    #: Do not return an internal reasoning trace in a payload that may be persisted.
    exclude_reasoning: bool = True
    timeout_s: float = 600.0
    #: Provider-native structured-output constraint. API adapters may continue to rely on
    #: the service's validation/repair loop; the subscription CLI adapter writes this to a
    #: private schema file and passes it to ``codex exec --output-schema``.
    output_schema: dict[str, Any] | None = None
    #: Optional durable-worker cancellation boundary. Subprocess adapters poll it while a
    #: call is in flight so cancellation can terminate the whole child process group.
    cancellation_check: Callable[[], None] | None = None


@dataclass(frozen=True)
class ProviderResponse:
    """What every adapter must be able to say, whatever the vendor called it."""

    text: str
    tokens_in: int = 0
    tokens_out: int = 0
    searches_used: int = 0
    search_telemetry_source: str | None = None
    citations: tuple[Citation, ...] = field(default_factory=tuple)
    #: The model the provider says actually served the request.
    reported_model: str = ""
    #: ``None`` when talking to a provider directly.
    gateway: str | None = None
    search_engine: str | None = None
    #: Raw provider identifier where the gateway reports one (Tech open Q4a).
    reported_provider: str | None = None
    #: Gateway generation identity and billed total. Persisting both makes a later invoice
    #: reconciliation exact instead of a timestamp/token heuristic.
    provider_generation_id: str | None = None
    provider_reported_cost: Money | None = None
    provider_input_cost: Money | None = None
    provider_output_cost: Money | None = None
    provider_tool_cost: Money | None = None
    #: Overrides the service's normal provider-reported/configured-pricing label. Local
    #: subscription calls use this to retain modeled API-equivalent cost while recording
    #: zero marginal cash cost honestly.
    cost_source: str | None = None


class ProviderResponseError(LLMUnavailable):
    """A provider returned billable metadata but failed response validation.

    The response is operationally unusable, but its billing and generation metadata are
    still authoritative evidence about work that may have been charged. The service logs
    this response as an unknown provider outcome before converting the error for callers.
    """

    def __init__(self, provider: str, detail: str, *, response: ProviderResponse) -> None:
        super().__init__(provider, detail)
        self.response = response


@runtime_checkable
class ProviderAdapter(Protocol):
    """One vendor, one wire format, one interface."""

    name: str

    def complete(self, request: ProviderRequest) -> ProviderResponse: ...


__all__ = [
    "Citation",
    "ProviderAdapter",
    "ProviderRequest",
    "ProviderResponse",
    "ProviderResponseError",
]
