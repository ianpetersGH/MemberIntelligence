"""Fake-executable contract tests for the local subscription CLI adapter."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from mip_contracts.errors import (
    EvaluationCancellationRequested,
    LLMPreDispatchFailure,
    LLMTimeout,
    LLMUnavailable,
)
from mip_llm import CodexCliAdapter, ProviderRequest


def _fake_codex(
    tmp_path: Path,
    *,
    auth: str = "chatgpt",
    mode: str = "ok",
    version: str = "0.146.0-test",
) -> Path:
    executable = tmp_path / "codex-fake"
    executable.write_text(
        "#!/usr/bin/env python3\n"
        f"AUTH = {auth!r}\n"
        f"CAPTURE = {str(tmp_path / 'capture.json')!r}\n"
        f"MODE = {mode!r}\n"
        f"VERSION = {version!r}\n"
        """
import json, os, pathlib, sys, time
if "--version" in sys.argv:
    print("codex-cli " + VERSION)
    raise SystemExit(0)
if sys.argv[1:] == ["login", "status"]:
    if AUTH == "api":
        print("Logged in using an API key")
    else:
        print("Logged in using ChatGPT")
    raise SystemExit(0)
prompt = sys.stdin.read()
schema_arg = sys.argv[sys.argv.index("--output-schema") + 1]
capture = {
    "argv": sys.argv[1:],
    "cwd": os.getcwd(),
    "prompt": prompt,
    "schema": json.loads(pathlib.Path(schema_arg).read_text()),
    "forbidden_present": sorted(k for k in (
        "OPENAI_API_KEY", "CODEX_API_KEY", "MIP_LLM_GATEWAY_API_KEY",
        "OPENROUTER_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"
    ) if k in os.environ),
}
pathlib.Path(CAPTURE).write_text(json.dumps(capture))
if MODE == "sleep":
    time.sleep(10)
if MODE == "malformed":
    print("not-json")
    raise SystemExit(0)
if MODE == "rate":
    print("subscription rate limit reached", file=sys.stderr)
    raise SystemExit(1)
reply = '{"ok":true,"note":null}' if MODE == "optional_null" else '{"ok":true}'
print(json.dumps({"type":"thread.started","thread_id":"thread-local-1"}))
print(json.dumps({"type":"item.completed","item":{"type":"web_search","query":"fixture"}}))
print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":reply}}))
print(json.dumps({"type":"turn.completed","usage":{"input_tokens":120,"cached_input_tokens":20,"output_tokens":9,"reasoning_output_tokens":3}}))
""",
        encoding="utf-8",
    )
    executable.chmod(0o700)
    return executable


def _request(**updates: object) -> ProviderRequest:
    values: dict[str, object] = {
        "model": "gpt-5.6-terra",
        "system": "system-fixture",
        "user": "user-fixture",
        "max_output_tokens": 1_000,
        "max_searches": 2,
        "reasoning_effort": "xhigh",
        "timeout_s": 2.0,
        "output_schema": {
            "type": "object",
            "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"],
            "additionalProperties": False,
        },
    }
    values.update(updates)
    return ProviderRequest(**values)  # type: ignore[arg-type]


def test_codex_cli_uses_stdin_private_schema_sanitized_env_and_jsonl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _fake_codex(tmp_path)
    capture_path = tmp_path / "capture.json"
    for key in (
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "MIP_LLM_GATEWAY_API_KEY",
        "OPENROUTER_API_KEY",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
    ):
        monkeypatch.setenv(key, "must-not-reach-child")

    response = CodexCliAdapter(executable=str(executable)).complete(_request())
    capture = json.loads(capture_path.read_text(encoding="utf-8"))

    assert capture["forbidden_present"] == []
    assert capture["schema"] == _request().output_schema
    assert "system-fixture" in capture["prompt"]
    assert "user-fixture" in capture["prompt"]
    assert "system-fixture" not in capture["argv"]
    assert "user-fixture" not in capture["argv"]
    assert not Path(capture["cwd"]).exists(), "the private call directory is removed"
    assert [
        capture["argv"][capture["argv"].index(flag) + 1] for flag in ("--sandbox", "--model")
    ] == [
        "read-only",
        "gpt-5.6-terra",
    ]
    assert "--ephemeral" in capture["argv"]
    assert "--ignore-user-config" in capture["argv"]
    assert "mcp_servers={}" in capture["argv"]
    assert 'web_search="live"' in capture["argv"]
    assert response.text == '{"ok":true}'
    assert (response.tokens_in, response.tokens_out) == (120, 9)
    assert response.searches_used == 1
    assert response.provider_generation_id == "thread-local-1"
    assert response.provider_reported_cost == 0
    assert response.cost_source == "subscription_included"
    assert response.reported_provider == "codex-cli 0.146.0-test"


@pytest.mark.parametrize("model", ["gpt-5.5", "claude-opus-5", "openai/gpt-5.6-sol"])
def test_codex_cli_refuses_every_model_outside_the_three_native_ids(
    tmp_path: Path, model: str
) -> None:
    adapter = CodexCliAdapter(executable=str(_fake_codex(tmp_path)))
    with pytest.raises(LLMPreDispatchFailure, match="unsupported local model"):
        adapter.complete(_request(model=model))


def test_codex_cli_requires_the_service_schema(tmp_path: Path) -> None:
    adapter = CodexCliAdapter(executable=str(_fake_codex(tmp_path)))
    with pytest.raises(LLMPreDispatchFailure, match="requires an output schema"):
        adapter.complete(_request(output_schema=None))


def test_codex_cli_adapts_optional_properties_to_strict_schema_and_prunes_nulls(
    tmp_path: Path,
) -> None:
    executable = _fake_codex(tmp_path, mode="optional_null")
    schema = {
        "type": "object",
        "properties": {
            "ok": {"type": "boolean"},
            "note": {"type": "string"},
            "rows": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "detail": {"type": "string"},
                    },
                    "required": ["name"],
                },
            },
        },
        "required": ["ok", "rows"],
        "additionalProperties": False,
    }

    response = CodexCliAdapter(executable=str(executable)).complete(_request(output_schema=schema))
    captured = json.loads((tmp_path / "capture.json").read_text(encoding="utf-8"))["schema"]

    assert captured["required"] == ["ok", "note", "rows"]
    assert captured["properties"]["note"] == {"anyOf": [{"type": "string"}, {"type": "null"}]}
    row = captured["properties"]["rows"]["items"]
    assert row["required"] == ["name", "detail"]
    assert row["additionalProperties"] is False
    assert schema["required"] == ["ok", "rows"], "the frozen service schema is not mutated"
    assert response.text == '{"ok":true}'


def test_codex_cli_refuses_api_key_auth_and_an_old_cli_before_dispatch(
    tmp_path: Path,
) -> None:
    executable = _fake_codex(tmp_path, auth="api")
    with pytest.raises(LLMPreDispatchFailure, match="logged in using ChatGPT"):
        CodexCliAdapter(executable=str(executable)).complete(_request())

    with pytest.raises(LLMPreDispatchFailure, match="0.147.0 or newer"):
        CodexCliAdapter(executable=str(_fake_codex(tmp_path)), minimum_version="0.147.0").complete(
            _request()
        )


def test_codex_cli_maps_malformed_jsonl_and_capacity_without_leaking_stderr(
    tmp_path: Path,
) -> None:
    adapter = CodexCliAdapter(executable=str(_fake_codex(tmp_path, mode="malformed")))
    with pytest.raises(LLMUnavailable, match="malformed JSONL"):
        adapter.complete(_request())

    adapter = CodexCliAdapter(executable=str(_fake_codex(tmp_path, mode="rate")))
    with pytest.raises(LLMUnavailable, match="subscription capacity exhausted") as caught:
        adapter.complete(_request())
    assert "rate limit reached" not in str(caught.value)


def test_codex_cli_timeout_and_cancellation_terminate_the_child_group(
    tmp_path: Path,
) -> None:
    adapter = CodexCliAdapter(executable=str(_fake_codex(tmp_path, mode="sleep")))

    started = time.monotonic()
    with pytest.raises(LLMTimeout, match="timed out"):
        adapter.complete(_request(timeout_s=0.2))
    assert time.monotonic() - started < 3

    polls = 0

    def cancel() -> None:
        nonlocal polls
        polls += 1
        if polls >= 2:
            raise EvaluationCancellationRequested("fixture cancellation")

    started = time.monotonic()
    with pytest.raises(EvaluationCancellationRequested):
        adapter.complete(_request(cancellation_check=cancel))
    assert time.monotonic() - started < 3


def test_codex_cli_timeout_uses_a_clock_that_advances_across_system_sleep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """macOS suspends ``monotonic`` during sleep, but a request TTL is wall time."""
    adapter = CodexCliAdapter(executable=str(_fake_codex(tmp_path, mode="sleep")))
    monkeypatch.setattr("mip_llm.providers.codex_cli.time.monotonic", lambda: 1.0)

    started = time.time()
    with pytest.raises(LLMTimeout, match="timed out"):
        adapter.complete(_request(timeout_s=0.2))
    assert time.time() - started < 3


def test_codex_cli_strips_unsupported_strict_schema_keywords_and_supports_serial_calls(
    tmp_path: Path,
) -> None:
    """Regression test for issue #399: uniqueItems/minItems/etc. in light_score schema."""
    from mip_contracts.schemas import light_score_output_schema

    schema = light_score_output_schema()
    assert (
        schema["properties"]["scores"]["items"]["properties"]["families_of_interest"]["uniqueItems"]
        is True
    )

    executable = _fake_codex(tmp_path)
    adapter = CodexCliAdapter(executable=str(executable))

    # Serial call 1
    req1 = _request(output_schema=schema)
    resp1 = adapter.complete(req1)
    captured1 = json.loads((tmp_path / "capture.json").read_text(encoding="utf-8"))["schema"]
    families_of_interest_schema = captured1["properties"]["scores"]["items"]["properties"][
        "families_of_interest"
    ]
    # Verify uniqueItems was stripped from the adapted schema sent to codex
    assert "uniqueItems" not in families_of_interest_schema
    # anyOf branch for the array should also not have uniqueItems
    assert all(
        "uniqueItems" not in branch for branch in families_of_interest_schema.get("anyOf", [])
    )
    assert resp1.text == '{"ok":true}'

    # Serial call 2 in same process
    req2 = _request(output_schema=schema)
    resp2 = adapter.complete(req2)
    assert resp2.text == '{"ok":true}'
