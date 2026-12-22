"""Provider adapters, and the registry that turns a ``ModelRef`` into one of them.

``ModelRef`` is an opaque ``"vendor/model"`` string (``contracts.ids``). Direct routing
splits on the ``/`` and dispatches on the vendor; gateway routing sends the whole string
through unchanged, which is exactly why swapping between them is a config edit and not a
code change (Architecture B.3, Tech §1 "LLM gateway" row).
"""

from __future__ import annotations

from mip_contracts.errors import ConfigError
from mip_contracts.ids import ModelRef

from .anthropic_adapter import AnthropicAdapter
from .base import (
    Citation,
    ProviderAdapter,
    ProviderRequest,
    ProviderResponse,
    ProviderResponseError,
)
from .codex_cli import CodexCliAdapter
from .gateway import GatewayAdapter
from .gemini_adapter import GeminiAdapter
from .local_http import LocalHTTPAdapter

#: Vendors this build can reach without a gateway.
DIRECT_VENDORS: frozenset[str] = frozenset({"anthropic", "google"})

#: The key the gateway adapter registers under. Not a vendor — a route.
GATEWAY_KEY = "gateway"
LOCAL_HTTP_KEY = "local"


def vendor_of(model: ModelRef) -> str:
    """``"anthropic/claude-opus-5"`` -> ``"anthropic"``."""
    return str(model).split("/", 1)[0]


def model_id_of(model: ModelRef) -> str:
    """The provider-native id: the part after the vendor prefix, if there is one."""
    text = str(model)
    return text.split("/", 1)[1] if "/" in text else text


def build_adapters(config: object, secrets: object) -> dict[str, ProviderAdapter]:
    """Construct the adapters the configuration actually needs.

    Imported lazily by :class:`mip_llm.service.MipLLMService`; a build with no keys never
    calls it, which is what keeps the whole package importable and testable without
    credentials.
    """
    from mip_llm.settings import LLMConfig, ProviderSecrets

    assert isinstance(config, LLMConfig)
    assert isinstance(secrets, ProviderSecrets)

    adapters: dict[str, ProviderAdapter] = {}
    timeout = config.limits.request_timeout_s

    if config.execution.kind == "local":
        adapters["codex"] = CodexCliAdapter(
            executable=config.codex_cli.executable,
            minimum_version=config.codex_cli.minimum_version,
            search_mode=config.codex_cli.search_mode,
        )
        return adapters

    if config.local_http.enabled:
        key = secrets.reveal("local_http_api_key")
        if not key:
            raise ConfigError(
                "local_http.enabled is true but MIP_LLM_LOCAL_HTTP_API_KEY is not set"
            )
        assert config.local_http.base_url is not None
        adapters[LOCAL_HTTP_KEY] = LocalHTTPAdapter.from_key(
            key,
            base_url=str(config.local_http.base_url),
            timeout_s=timeout,
        )

    if config.gateway.enabled:
        key = secrets.reveal("gateway_api_key")
        if not key:
            raise ConfigError(
                "gateway.enabled is true but no gateway API key is set "
                "(MIP_LLM_GATEWAY_API_KEY or OPENROUTER_API_KEY)"
            )
        adapters[GATEWAY_KEY] = GatewayAdapter.from_key(
            key,
            base_url=config.gateway.base_url,
            online_suffix=config.gateway.online_suffix,
            referer=config.gateway.referer,
            title=config.gateway.title,
            timeout_s=timeout,
        )
        return adapters

    anthropic_key = secrets.reveal("anthropic_api_key")
    if anthropic_key:
        adapters["anthropic"] = AnthropicAdapter.from_key(
            anthropic_key,
            web_search_tool_type=config.anthropic.web_search_tool_type,
            search_engine=config.anthropic.search_engine,
            timeout_s=timeout,
        )
    gemini_key = secrets.reveal("gemini_api_key")
    if gemini_key:
        adapters["google"] = GeminiAdapter.from_key(
            gemini_key, search_engine=config.gemini.search_engine, timeout_s=timeout
        )

    if not adapters:
        raise ConfigError(
            "no provider credentials found. Pass direct-provider credentials explicitly "
            "through ProviderSecrets, or enable the configured gateway."
        )
    return adapters


__all__ = [
    "DIRECT_VENDORS",
    "GATEWAY_KEY",
    "LOCAL_HTTP_KEY",
    "AnthropicAdapter",
    "CodexCliAdapter",
    "Citation",
    "GatewayAdapter",
    "GeminiAdapter",
    "LocalHTTPAdapter",
    "ProviderAdapter",
    "ProviderRequest",
    "ProviderResponse",
    "ProviderResponseError",
    "build_adapters",
    "model_id_of",
    "vendor_of",
]
