"""The two live acceptance criteria, as runnable artefacts.

MVP §4 step 2 has two ACs that cannot be met without provider credentials:

1. **The gateway smoke test** (Tech open Q4a): one ``:online`` call each to Claude and
   Gemini *through the gateway*, inspecting the ``url_citation`` annotations and the
   reported provider. `13` §3 says the docs promise native search survives the hop while
   the live ``supported_parameters`` list is ambiguous — "this is a 30-minute smoke test,
   and it should be the first thing you do". Both outcomes are a config difference behind
   the same interface, which is why the code above this module does not care.
2. **A live ``research_r2`` call** on the operator's own household, returning schema-valid
   JSON with resolving citations.

Neither can run in an environment with no keys, so both ship here as entry points an
operator runs once credentials exist. ``packages/llm/README.md`` says exactly what to set
and what to run. The same functions are driven by ``pytest -m live``, which skips itself
when the keys are absent.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from mip_contracts.enums import CallSite, Disambiguator, TaskKind
from mip_contracts.errors import LLMError, MipError
from mip_contracts.ids import ModelRef
from mip_contracts.research import ResearchOutput, ResearchSeed, ResearchTaskPayload

from .prompts import RenderedPrompt
from .providers import ProviderRequest
from .providers.gateway import GatewayAdapter
from .settings import LLMConfig, ProviderSecrets, load_llm_config

#: ``.../packages/llm/config.example.yaml`` — a starting point, not a shipped default.
DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / "config.example.yaml"


# --------------------------------------------------------------------------------------
# 1. Gateway smoke test (Tech open Q4a)
# --------------------------------------------------------------------------------------


@dataclass
class SmokeResult:
    """One model's answer to the only question Q4a asks."""

    model: str
    ok: bool
    native_search_survived: bool = False
    citation_count: int = 0
    citation_hosts: list[str] = field(default_factory=list)
    reported_provider: str | None = None
    reported_model: str = ""
    tokens_in: int = 0
    tokens_out: int = 0
    error: str | None = None

    def summary(self) -> str:
        if not self.ok:
            return f"  {self.model}: FAILED — {self.error}"
        verdict = "native search SURVIVED" if self.native_search_survived else "NO citations"
        hosts = ", ".join(self.citation_hosts[:5]) or "—"
        return (
            f"  {self.model}: {verdict} "
            f"({self.citation_count} url_citation annotations; provider="
            f"{self.reported_provider or '?'}; served={self.reported_model})\n"
            f"    hosts: {hosts}"
        )


#: A deliberately dull, non-person query. The smoke test is about transport, not research —
#: it must not put a real person's name through an unproven path.
SMOKE_QUERY = (
    "In one sentence, what is the current published population estimate for "
    "Larkspur County, New York, and which source states it? Cite the source."
)


def gateway_smoke_test(
    adapter: GatewayAdapter,
    models: list[str],
    *,
    max_output_tokens: int = 600,
) -> list[SmokeResult]:
    """One ``:online`` call per model; report whether ``url_citation`` came back."""
    results: list[SmokeResult] = []
    for model in models:
        request = ProviderRequest(
            model=model,
            system="You answer with one sentence and cite your source.",
            user=SMOKE_QUERY,
            max_output_tokens=max_output_tokens,
            max_searches=3,
        )
        try:
            response = adapter.complete(request, use_online_suffix=True)
        except MipError as exc:
            results.append(SmokeResult(model=model, ok=False, error=str(exc)))
            continue
        hosts = sorted({_host(c.url) for c in response.citations})
        results.append(
            SmokeResult(
                model=model,
                ok=True,
                native_search_survived=bool(response.citations),
                citation_count=len(response.citations),
                citation_hosts=hosts,
                reported_provider=response.reported_provider,
                reported_model=response.reported_model,
                tokens_in=response.tokens_in,
                tokens_out=response.tokens_out,
            )
        )
    return results


def _host(url: str) -> str:
    from urllib.parse import urlparse

    return urlparse(url).netloc or url


def gateway_smoke_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mip-llm-gateway-smoke",
        description=(
            "Tech open Q4a: does provider-native web search survive the gateway for "
            "Claude and Gemini? One :online call each; inspect url_citation annotations."
        ),
    )
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="path to config.yaml")
    parser.add_argument(
        "--llm-cost",
        choices=("high", "mid", "low"),
        default=None,
        help="select a named LLM-cost profile",
    )
    parser.add_argument(
        "--model",
        action="append",
        dest="models",
        help="repeatable; defaults to the first research_r2 model and the research_review model",
    )
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args(argv)

    config = load_llm_config(args.config, llm_cost_profile=args.llm_cost)
    secrets = ProviderSecrets.from_environment()
    key = secrets.reveal("gateway_api_key")
    if not key:
        print(
            "No gateway key. Set MIP_LLM_GATEWAY_API_KEY (or OPENROUTER_API_KEY) and retry.",
            file=sys.stderr,
        )
        return 2

    models = args.models or _default_smoke_models(config)
    adapter = GatewayAdapter.from_key(
        key,
        base_url=config.gateway.base_url,
        online_suffix=config.gateway.online_suffix,
        referer=config.gateway.referer,
        title=config.gateway.title,
        timeout_s=config.limits.request_timeout_s,
    )
    results = gateway_smoke_test(adapter, models)

    if args.json:
        print(json.dumps([asdict(r) for r in results], indent=2))
    else:
        print(f"Gateway smoke test — {config.gateway.base_url}")
        for result in results:
            print(result.summary())
        survived = [r.model for r in results if r.native_search_survived]
        print(
            "\nVerdict: native search survived the gateway for "
            f"{survived or 'NO models'}.\n"
            "If it survived for both, the gateway is viable and `gateway.enabled: true` "
            "is the whole change. If not, keep direct SDKs — same interface either way "
            "(Tech §1 'LLM gateway')."
        )
    return 0 if all(r.ok for r in results) else 1


def _default_smoke_models(config: LLMConfig) -> list[str]:
    picks: list[str] = []
    for task in (TaskKind.research_r2, TaskKind.research_review):
        chain = config.chain_for(task)
        if chain and str(chain[0]) not in picks:
            picks.append(str(chain[0]))
    return picks


# --------------------------------------------------------------------------------------
# 2. Live research_r2 (MVP §4 step 2 AC)
# --------------------------------------------------------------------------------------


def build_seed(
    *,
    name: str,
    municipality: str,
    age_band: str,
    spouse_name: str | None = None,
    occupation_hint: str | None = None,
) -> ResearchSeed:
    """The closed ``ResearchSeed`` fields, and no field for anything else (F9.10)."""
    return ResearchSeed(
        name=name,
        spouse_name=spouse_name,
        municipality=municipality,
        age_band=age_band,
        occupation_hint=occupation_hint,
        disambiguators=(Disambiguator.frequent_visitor,),
    )


def live_research_r2(
    service: Any,
    seed: ResearchSeed,
    prompt: RenderedPrompt,
    *,
    max_searches: int = 25,
    max_tokens: int = 60_000,
    prompt_version: str = "12-v1",
) -> ResearchOutput:
    """One real ``research_r2`` call, validated against the frozen `12` §4 schema."""
    payload = ResearchTaskPayload(
        seed=seed,
        call_site=CallSite.R2,
        prompt_version=prompt_version,
        max_searches=max_searches,
        max_tokens=max_tokens,
    )
    return service.complete(TaskKind.research_r2, payload, ResearchOutput, prompt=prompt)


def research_r2_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mip-llm-research-r2",
        description=(
            "Live research_r2 against the configured chain. Prompt content is NOT owned "
            "by llm — pass the rendered `12` prompt files (research owns them at step 5)."
        ),
    )
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument(
        "--llm-cost",
        choices=("high", "mid", "low"),
        default=None,
        help="select a named LLM-cost profile",
    )
    parser.add_argument("--name", required=True, help="primary name")
    parser.add_argument(
        "--municipality", required=True, help="town/region; a street address is a different field"
    )
    parser.add_argument("--age-band", required=True, help="a band, never a DOB")
    parser.add_argument("--spouse-name", default=None)
    parser.add_argument("--occupation-hint", default=None)
    parser.add_argument(
        "--system-prompt",
        required=True,
        help="path to the rendered `12` §2 system prompt",
    )
    parser.add_argument(
        "--user-prompt",
        required=True,
        help="path to the rendered `12` §3 user prompt for this household",
    )
    parser.add_argument("--model", default=None, help="pin a rung of the configured chain")
    parser.add_argument("--max-searches", type=int, default=25)
    args = parser.parse_args(argv)

    from .service import MipLLMService

    config = load_llm_config(args.config, llm_cost_profile=args.llm_cost)
    service = MipLLMService(config)
    prompt = RenderedPrompt(
        system=Path(args.system_prompt).read_text(encoding="utf-8"),
        user=Path(args.user_prompt).read_text(encoding="utf-8"),
    )
    seed = build_seed(
        name=args.name,
        municipality=args.municipality,
        age_band=args.age_band,
        spouse_name=args.spouse_name,
        occupation_hint=args.occupation_hint,
    )
    payload = ResearchTaskPayload(
        seed=seed,
        call_site=CallSite.R2,
        prompt_version="12-v1",
        max_searches=args.max_searches,
        max_tokens=60_000,
    )
    try:
        output = service.complete(
            TaskKind.research_r2,
            payload,
            ResearchOutput,
            model=ModelRef(args.model) if args.model else None,
            prompt=prompt,
        )
    except LLMError as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        _print_cost(service)
        return 1

    print(output.model_dump_json(indent=2))
    _print_cost(service)
    return 0


def _print_cost(service: Any) -> None:
    report = service.cost_report()
    print(
        f"\n--- call log: {len(report.calls)} call(s), total ${report.total_cost} ---",
        file=sys.stderr,
    )
    for entry in report.calls:
        print(
            f"  {entry.task} model={entry.model} gateway={entry.gateway} "
            f"search={entry.search_engine} in={entry.tokens_in} out={entry.tokens_out} "
            f"cost=${entry.cost} {entry.duration_ms}ms",
            file=sys.stderr,
        )


__all__ = [
    "SMOKE_QUERY",
    "SmokeResult",
    "build_seed",
    "gateway_smoke_main",
    "gateway_smoke_test",
    "live_research_r2",
    "research_r2_main",
]
