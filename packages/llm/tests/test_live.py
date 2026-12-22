"""The two live acceptance criteria (MVP §4 step 2).

Both are **deferred pending operator API keys** — there is no ``.env`` and no provider key
in this build environment. They ship as runnable artefacts instead:

* ``uv run mip-llm-gateway-smoke`` (Tech open Q4a);
* ``uv run mip-llm-research-r2`` (a live ``research_r2`` on the operator's own household);
* these tests, under ``pytest -m live``, which skip themselves when the keys are absent.

``packages/llm/README.md`` §"Running the live checks" lists the exact env vars.

The *logic* of both paths is covered without keys: :func:`gateway_smoke_test` is exercised
below over a recorded transport, so only the network hop is untested.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from conftest import CONFIG_EXAMPLE, has_key

from mip_llm.live import (
    SMOKE_QUERY,
    build_seed,
    gateway_smoke_test,
)
from mip_llm.providers import GatewayAdapter
from mip_llm.settings import load_llm_config

# --------------------------------------------------------------------------------------
# Offline: the smoke-test logic itself
# --------------------------------------------------------------------------------------


def _gateway(handler: Any) -> GatewayAdapter:
    return GatewayAdapter(
        httpx.Client(transport=httpx.MockTransport(handler)),
        base_url="https://openrouter.test/api/v1",
    )


def _reply(citations: list[str], provider: str) -> dict[str, Any]:
    return {
        "model": "x",
        "provider": provider,
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "content": "Larkspur County had about 48,000 residents.",
                    "annotations": [
                        {"type": "url_citation", "url_citation": {"url": u, "title": "t"}}
                        for u in citations
                    ],
                },
            }
        ],
        "usage": {
            "prompt_tokens": 40,
            "completion_tokens": 20,
            "server_tool_use": {"web_search_requests": 1},
        },
    }


def test_the_smoke_test_reports_survival_per_model() -> None:
    bodies = {
        "anthropic/claude-opus-5:online": _reply(
            ["https://www.census.gov/a", "https://data.ny.gov/b"], "Anthropic"
        ),
        "google/gemini-2.5-pro:online": _reply([], "Google"),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        return httpx.Response(200, json=bodies[model])

    results = gateway_smoke_test(
        _gateway(handler), ["anthropic/claude-opus-5", "google/gemini-2.5-pro"]
    )

    assert [r.native_search_survived for r in results] == [True, False]
    assert results[0].citation_count == 2
    assert results[0].citation_hosts == ["data.ny.gov", "www.census.gov"]
    assert results[0].reported_provider == "Anthropic"
    assert "SURVIVED" in results[0].summary()
    assert "NO citations" in results[1].summary()


def test_a_failing_model_is_reported_rather_than_raised() -> None:
    """One dead model must not hide the other's answer — the point is the comparison."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="no endpoints found for this model")

    results = gateway_smoke_test(_gateway(handler), ["anthropic/claude-opus-5"])
    assert results[0].ok is False
    assert "404" in (results[0].error or "")


def test_the_smoke_query_never_names_a_person() -> None:
    """The smoke test settles a transport question. Putting a real household through an
    unproven path to answer it would be exactly backwards (F9.10)."""
    lowered = SMOKE_QUERY.lower()
    assert "larkspur county" in lowered
    assert "name" not in lowered and "person" not in lowered


def test_the_smoke_test_defaults_to_the_configured_chain_heads() -> None:
    from mip_llm.live import _default_smoke_models

    config = load_llm_config(CONFIG_EXAMPLE)
    models = _default_smoke_models(config)
    assert len(models) == 2, "one Claude, one Gemini — the two `12` §5 tier-1 seats"
    assert models[0].startswith("anthropic/")
    assert models[1].startswith("google/")


def test_the_seed_builder_carries_the_closed_fields_and_nothing_else() -> None:
    seed = build_seed(name="Jane Doe", municipality="Brooklyn, NY", age_band="40s")
    assert seed.name == "Jane Doe"
    assert seed.municipality == "Brooklyn, NY"
    # The live builder takes no address; the typed field stays empty rather than absent.
    assert seed.street_address is None
    assert not hasattr(seed, "spend")


# --------------------------------------------------------------------------------------
# Live: skipped without keys
# --------------------------------------------------------------------------------------


@pytest.mark.live
@pytest.mark.skipif(
    not has_key("MIP_LLM_GATEWAY_API_KEY", "OPENROUTER_API_KEY"),
    reason="no gateway key — set MIP_LLM_GATEWAY_API_KEY (see packages/llm/README.md)",
)
def test_live_gateway_smoke() -> None:
    """Tech open Q4a, for real. Prints the verdict; asserts only that both calls landed."""
    from mip_llm.live import _default_smoke_models
    from mip_llm.settings import ProviderSecrets

    config = load_llm_config(CONFIG_EXAMPLE)
    adapter = GatewayAdapter.from_key(
        ProviderSecrets.from_environment().reveal("gateway_api_key") or "",
        base_url=config.gateway.base_url,
        online_suffix=config.gateway.online_suffix,
        timeout_s=config.limits.request_timeout_s,
    )
    results = gateway_smoke_test(adapter, _default_smoke_models(config))
    for result in results:
        print(result.summary())
    assert all(r.ok for r in results), [r.error for r in results if not r.ok]


@pytest.mark.live
@pytest.mark.skipif(
    not has_key("MIP_LLM_GATEWAY_API_KEY", "OPENROUTER_API_KEY"),
    reason="no gateway key — set MIP_LLM_GATEWAY_API_KEY (see packages/llm/README.md)",
)
def test_live_research_r2_returns_schema_valid_json() -> None:
    """The MVP §4 step-2 AC: "a live ``research_r2`` call on the operator's own household
    returns schema-valid JSON with resolving citations."

    ``llm`` owns no prompt content, so this needs the rendered `12` prompts. Until
    ``research`` ships them (step 5), point ``MIP_LLM_LIVE_SYSTEM_PROMPT`` and
    ``MIP_LLM_LIVE_USER_PROMPT`` at files holding `12` §2 and `12` §3.
    """
    import os

    from mip_contracts.enums import CallSite, TaskKind
    from mip_contracts.research import ResearchOutput, ResearchTaskPayload
    from mip_llm.prompts import RenderedPrompt
    from mip_llm.service import MipLLMService

    system = os.environ.get("MIP_LLM_LIVE_SYSTEM_PROMPT")
    user = os.environ.get("MIP_LLM_LIVE_USER_PROMPT")
    if not (system and user):
        pytest.skip(
            "set MIP_LLM_LIVE_SYSTEM_PROMPT and MIP_LLM_LIVE_USER_PROMPT to files "
            "holding the rendered `12` §2 / §3 prompts (research owns them)"
        )

    from pathlib import Path

    config = load_llm_config(Path(__file__).resolve().parents[3] / "config.yaml")
    service = MipLLMService(config)
    payload = ResearchTaskPayload(
        seed=build_seed(
            name=os.environ.get("MIP_LLM_LIVE_NAME", "Jane Doe"),
            municipality=os.environ.get("MIP_LLM_LIVE_MUNICIPALITY", "Brooklyn, NY"),
            age_band=os.environ.get("MIP_LLM_LIVE_AGE_BAND", "40s"),
        ),
        call_site=CallSite.R2,
        prompt_version="12-v1",
        max_searches=int(os.environ.get("MIP_LLM_LIVE_MAX_SEARCHES", "8")),
        max_tokens=60_000,
    )
    output = service.complete(
        TaskKind.research_r2,
        payload,
        ResearchOutput,
        prompt=RenderedPrompt(
            system=Path(system).read_text(encoding="utf-8"),
            user=Path(user).read_text(encoding="utf-8"),
        ),
    )
    assert isinstance(output, ResearchOutput)
    for claim in output.claims:
        assert claim.source_url, "every claim carries a source (`12` §2 rule 4)"
        assert claim.source_date, "…and a date state, undated included (F3.18)"
    report = service.cost_report()
    assert report.calls and report.calls[0].tokens_in > 0
    print(output.model_dump_json(indent=2))
