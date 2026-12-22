# `mip-llm` — the LLMService

Architecture **B.3** / **C.6**, Tech **§6**, MVP **§2** + **§4 step 2**.

One interface, per-task routing. This component owns routing, structured output, bounded
retry, cost accounting and the load-time no-self-grading assertion. It owns **no prompt
content** and makes no decision about *when* to call — producers own their prompts
(`research` owns the `12` prompts, `gates` owns the review rubric) and hand them in.

## Depth: REAL, but narrow

`complete()` serves **`research_r2`**, **`research_review`** and **`light_score`** and
nothing else. Every other `TaskKind` raises `NotInMVP` by design (MVP §2) — a service that
answered `dossier_prose` would be inventing prose nobody reviewed. `search()` likewise
raises rather than returning an empty result set, because "nothing found" is a finding and
this component has not looked.

`light_score` (Phase 2 step 2.7) is the Stage-1 screen — Tech §6 job 1, run over 100% of
the pool on a config-named cheap model, batched, and given **no search budget at all**. Two
rails are specific to it:

* it accepts `LightScorePayload` and nothing else. That type has no free-text field
  anywhere on it, so the pool-wide pass is structurally incapable of carrying a name, an
  address or a fact body (Tech tenet 2, F9.10);
* its reply validates against the frozen `light_score_output.schema.json` in `contracts`,
  not against the caller's model, so an invalid reply fails closed rather than reaching
  `scoring` as a corrupted feature.

`enrichment` owns the prompt and the batching (Architecture B.7). A private
OpenAI-compatible endpoint is selected only by a `local/<server-reported-model-id>` route
and the small `local_http` config block; the `local/` transport namespace is stripped
before dispatch and no model ID is supplied by code.

```python
from mip_contracts.enums import CallSite, TaskKind
from mip_contracts.research import ResearchOutput, ResearchTaskPayload
from mip_llm import MipLLMService, RenderedPrompt, load_llm_config

service = MipLLMService(load_llm_config("config.yaml"))

output = service.complete(
    TaskKind.research_r2,
    ResearchTaskPayload(
        seed=seed,  # the typed, closed-field ResearchSeed. Nothing else.
        call_site=CallSite.R2,
        prompt_version="12-v1",
        max_searches=25,  # F3.14 — every pass carries a ceiling
        max_tokens=60_000,
    ),
    ResearchOutput,  # validated against the frozen `12` §4 JSON Schema
    model=None,  # optional: pin a rung of the configured chain
    prompt=RenderedPrompt(system=..., user=...),  # research owns this content
)

report = service.cost_report()  # the FR7 provenance substrate
```

### Errors

| Error | Meaning | What the caller does |
|---|---|---|
| `LLMRefused` | Policy decline, or an empty body | **Never internally retried** for research (F3.13). The caller's routing chain advances. |
| `LLMSchemaError` | Still invalid after the bounded repair retries | Treat the run as failed; the attempts count is on the exception. |
| `LLMUnavailable` | Transport / outage / HTTP failure | Retry policy is the caller's. |
| `NotInMVP` | A task kind outside the narrow surface, or a research task with no prompt | A design error, not a missing feature. |
| `SelfGradingForbidden` | Reviewer model is also a producer model | The process does not start (F8.2b). |
| `TypeError` | A `dict` (or a non-`ResearchTaskPayload` model) passed to a research kind; anything but a `LightScorePayload` passed to `light_score` | Fix the call site — this is the F9.10 rail. |

## Configuration

Two halves, deliberately kept apart (Tech §1 "Secrets/config"):

* **`config.yaml`** — the routing table, model IDs, pricing, bounds, gateway-vs-direct.
  Start from [`config.example.yaml`](./config.example.yaml). **Model IDs are config values,
  never constants in code**: `12` §5 says pick the default chain on bench results, not
  preference.
* **Process environment** — the gateway and local-HTTP bearer keys only. Direct-provider
  keys can be supplied explicitly by an embedding application, but do not have live-path
  environment names.

The optional `local_http` block contains only `enabled` and its TLS `base_url`. Its bearer
credential is read from `MIP_LLM_LOCAL_HTTP_API_KEY`, and it reuses
`limits.request_timeout_s`. It may be enabled alongside the remote gateway: `local/*`
models use the private endpoint before gateway selection, while every other model retains
the existing gateway route. A disabled or missing local transport fails closed and never
falls through to the gateway. Local HTTP completions never receive search requests. Call
logs identify the transport as `local-http` without persisting its private address.

### Cost profiles

The project `config.yaml` carries `high`, `mid`, and `low` profiles. `low` is the default and
uses `deepseek/deepseek-v4-flash-0731` for all ordinary producer work. It keeps independent
panel/review identities and sends GPT-5.6 Luna and Terra with `xhigh` reasoning. `mid`
preserves the previous production chain; `high` currently aliases it.

### Local vs remote execution

The execution selector is now explicit:

* `remote` keeps the existing OpenRouter path and the selected low/mid/high routing profile;
* `local` selects the checked-in `local` profile and invokes the installed `codex exec`
  using the current ChatGPT login. The first local surface is GPT-only:
  `codex/gpt-5.6-luna`, `codex/gpt-5.6-terra`, and `codex/gpt-5.6-sol`.

In the local workbench, choose **Remote** or **Local CLI** before preflight. The choice and
the resulting routes are frozen into the immutable execution snapshot. For the regular CLI:

```bash
uv run mip --config config.yaml --llm-execution local run
```

`MIP_LLM_EXECUTION=local` is the process-level equivalent. Remote remains the default.
The local profile uses Sol for research/prose, Luna for light scoring and research review,
and Terra for render review, preserving the repository's no-self-grading rule. Panel is
not routed in this first GPT-only profile.

Each local invocation runs with `--ephemeral`, `--ignore-user-config`, `--ignore-rules`, an
empty private working directory, a read-only sandbox, no MCP servers or plugins, and the
task's frozen JSON Schema. Prompt content travels over stdin. The child environment removes
OpenAI, Codex, OpenRouter, and Anthropic API-key variables so the subscription lane cannot
silently become a paid API call. The installed CLI must report `Logged in using ChatGPT`.

Local pricing is explicitly zero for tokens and searches because these calls are covered by
the operator's existing subscription. Call rows therefore record `cost=0`, `modeled_cost=0`,
and `cost_source=subscription_included`; preflight reservations and immutable pricing
snapshots use the same zero-dollar accounting. Do not use `launch-gui.command` for a real
local backfill; use the Postgres-backed workbench and serial worker described in the
production runbook.

Use `mip --config config.yaml --llm-cost low <command>` for one invocation, or set
`MIP_LLM_COST_PROFILE=low` to select it for a process. The standalone live utilities accept
the same `--llm-cost` option.

### Environment variables

| Variable | Alternative | Used for |
|---|---|---|
| `MIP_LLM_GATEWAY_API_KEY` | `OPENROUTER_API_KEY` | The gateway lane (Tech open Q4a) |
| `MIP_LLM_LOCAL_HTTP_API_KEY` | — | Bearer credential for the private OpenAI-compatible endpoint |
| `MIP_LLM_COST_PROFILE` | — | Select `high`, `mid`, or `low` from the project config |
| `MIP_LLM_EXECUTION` | — | Select `remote` (default) or `local` Codex CLI execution |

### The rail this component exists to hold

`config.yaml` must pin `research_review` to a model that is **not** in any `research_r*`
chain. Overlap anywhere in the chains — not just at the head — makes the process refuse to
start with `SelfGradingForbidden` (F8.2b; R4 is included deliberately, because its output
reaches Member Follower Signal renders).

Named test: `test_config_with_a_reviewer_that_is_also_the_producer_refuses_to_start`
(`packages/llm/tests/test_config.py`).

## Running the live checks

> **These are the two acceptance criteria that need real credentials, and they have not been
> run.** There is no provider key in the build environment, so everything in
> this package is tested against recorded transport (`httpx.MockTransport` under the real
> `anthropic` / `google-genai` clients) plus the golden fixtures in `contracts`. **Live
> verification is deferred pending operator API keys.**

### 1. Gateway smoke test — Tech open Q4a

Does provider-native web search survive a gateway for Claude *and* Gemini? One `:online`
call to each, inspecting the `url_citation` annotations and the reported provider (`13` §3:
"this is a 30-minute smoke test, and it should be the first thing you do").

```bash
export MIP_LLM_GATEWAY_API_KEY=sk-or-...            # or OPENROUTER_API_KEY
uv run mip-llm-gateway-smoke --config packages/llm/config.example.yaml
# machine-readable:
uv run mip-llm-gateway-smoke --config packages/llm/config.example.yaml --json
# or as a test:
uv run pytest packages/llm -m live -k gateway -s
```

The query is deliberately dull and names no person — the smoke test settles a *transport*
question, and putting a real household through an unproven path to answer it would be
exactly backwards (F9.10).

**Reading the result.** If both models come back with `url_citation` annotations, the
gateway is viable and `gateway.enabled: true` is the entire change. If either comes back
with none, keep direct SDKs. Both outcomes are one line of config behind the same
interface — nothing above `providers/` changes either way.

### 2. Live `research_r2`

The MVP §4 step-2 AC: *"a live `research_r2` call on the operator's own household returns
schema-valid JSON with resolving citations."*

`llm` owns no prompt content, so this needs the rendered `12` prompts. Until `research`
ships its renderer (step 5), put `12` §2 and `12` §3 in two files:

```bash
export MIP_LLM_GATEWAY_API_KEY=sk-or-...   # or OPENROUTER_API_KEY

uv run mip-llm-research-r2 \
  --config config.yaml \
  --system-prompt ./prompts/12-system.txt \
  --user-prompt   ./prompts/12-user.txt \
  --name "Jane Doe" \
  --municipality "Brooklyn, NY" \
  --age-band "40s" \
  --occupation-hint "fintech founder" \
  --max-searches 8
```

It prints the validated `ResearchOutput` on stdout and the call log (model, gateway, search
engine, tokens, cost, duration) on stderr. `--model` pins a rung of the configured chain.

As a test instead:

```bash
export MIP_LLM_GATEWAY_API_KEY=sk-or-...   # or OPENROUTER_API_KEY
export MIP_LLM_LIVE_SYSTEM_PROMPT=./prompts/12-system.txt
export MIP_LLM_LIVE_USER_PROMPT=./prompts/12-user.txt
export MIP_LLM_LIVE_NAME="Jane Doe"
export MIP_LLM_LIVE_MUNICIPALITY="Brooklyn, NY"
export MIP_LLM_LIVE_AGE_BAND="40s"
uv run pytest packages/llm -m live -s
```

`pytest -m live` skips itself when the relevant key is absent, so it is safe in CI.

## Providers

| Adapter | Search | Domain filtering | Notes |
|---|---|---|---|
| `AnthropicAdapter` | `web_search` server tool | **None** (#465) | Tool version is config (`web_search_20260209` on current models; `web_search_20250305` on older ones). |
| `GeminiAdapter` | Google Search grounding | **None** (`13` §3) | Citations come from `grounding_metadata.grounding_chunks`. |
| `GatewayAdapter` | `:online` / the `web` plugin | **None** (#465) | OpenRouter-shaped; reads standardized `url_citation` annotations. |
| `CodexCliAdapter` | Codex web-search events | **None** (#465) | Local ChatGPT subscription; GPT-5.6 Luna/Terra/Sol only; zero-dollar subscription accounting. |
| `LocalHTTPAdapter` | **Unsupported; fails before dispatch** | **None** | Authenticated `/v1/chat/completions` subset for `local/*`; model ID comes from the route. |

Domain exclusion policy is retired per #465 (2026-08-29). No `blocked_domains`, `exclude_domains`,
or `include_domains` parameters are sent to LLM providers. Any syntactically valid public source domain
flows through when content-privacy (phone/email), identity, citation, and date rails pass.

Structured output is prompt-instructed and then validated by this component, not delegated
to a provider JSON mode: those are model-generation dependent and several are mutually
exclusive with citations, and the validator is the rail either way (Tech §6).

## Call log

Every provider call — including attempts that failed validation, because money spent is
money spent — produces a `CallLogEntry` with `{task, model, gateway, search_engine,
tokens_in/out, cost, duration_ms, at}`.

Architecture B.3 wants those rows in a call-log table via `store`, but `llm` may depend on
nothing but `contracts` (E.1). The seam is therefore duck-typed:

```python
from mip_llm import MipLLMService, sink_for_store

service = MipLLMService(config, call_log=sink_for_store(store))
```

`sink_for_store` returns a sink if the object exposes `record_call(entry)`, and `None`
otherwise — in which case the typed records stay in `MemoryCallLog` for the orchestrator to
persist. Either way `cost_report()` keeps answering; the service always keeps its own copy.
