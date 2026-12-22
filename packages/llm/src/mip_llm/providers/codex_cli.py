"""Local ChatGPT-subscription execution through ``codex exec``.

This adapter is intentionally a narrow, single-machine transport. It sends the complete
prompt over stdin, asks Codex for the service's frozen JSON Schema, runs in a private empty
working directory, strips API-key variables, and consumes JSONL events without ever
including raw prompt/output streams in an error message.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from copy import deepcopy
from pathlib import Path
from typing import Any

from mip_contracts.errors import LLMPreDispatchFailure, LLMRefused, LLMTimeout, LLMUnavailable
from mip_contracts.ids import Money

from ..settings import CODEX_GPT_MODELS
from .base import ProviderRequest, ProviderResponse

_POLL_SECONDS = 0.1
_TERMINATE_GRACE_SECONDS = 2.0
_VERSION = re.compile(r"(?P<version>\d+\.\d+\.\d+)")


class CodexCliAdapter:
    """Run GPT-5.6 Luna, Terra, or Sol through the installed subscription CLI."""

    name = "codex-cli"

    def __init__(
        self,
        *,
        executable: str = "codex",
        minimum_version: str = "0.146.0",
        search_mode: str = "live",
    ) -> None:
        self.executable = executable
        self.minimum_version = minimum_version
        self.search_mode = search_mode
        self._version: str | None = None
        self._subscription_auth_verified = False

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        if request.model not in CODEX_GPT_MODELS:
            raise LLMPreDispatchFailure(
                self.name,
                f"unsupported local model {request.model!r}; allowed: {sorted(CODEX_GPT_MODELS)}",
            )
        if request.output_schema is None:
            raise LLMPreDispatchFailure(self.name, "local execution requires an output schema")
        executable = shutil.which(self.executable)
        if executable is None:
            raise LLMPreDispatchFailure(
                self.name, f"executable {self.executable!r} was not found on PATH"
            )
        self._verify_subscription_cli(executable)

        with tempfile.TemporaryDirectory(prefix="mip-codex-") as private:
            private_dir = Path(private)
            private_dir.chmod(0o700)
            schema_path = private_dir / "output.schema.json"
            schema_path.write_text(
                json.dumps(
                    _strict_output_schema(request.output_schema),
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                encoding="utf-8",
            )
            schema_path.chmod(0o600)

            argv = self._argv(
                executable,
                request,
                cwd=private_dir,
                schema_path=schema_path,
            )
            prompt = self._prompt(request)
            env = _minimal_environment(executable)
            try:
                process = subprocess.Popen(  # noqa: S603 - argv and executable are explicit.
                    argv,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    cwd=private_dir,
                    env=env,
                    start_new_session=True,
                )
            except OSError as exc:
                raise LLMPreDispatchFailure(self.name, "could not start the local CLI") from exc

            try:
                stdout, stderr = _communicate(
                    process,
                    prompt,
                    timeout_s=request.timeout_s,
                    cancellation_check=request.cancellation_check,
                )
            except subprocess.TimeoutExpired as exc:
                _terminate_process_group(process)
                raise LLMTimeout(self.name, "local CLI request timed out") from exc
            except BaseException:
                _terminate_process_group(process)
                raise

        if process.returncode != 0:
            events = _events(stdout, allow_empty=True)
            _raise_terminal_failure(process.returncode, events=events, stderr=stderr)
        events = _events(stdout)
        return self._response(request, events)

    def _argv(
        self,
        executable: str,
        request: ProviderRequest,
        *,
        cwd: Path,
        schema_path: Path,
    ) -> list[str]:
        search = self.search_mode if request.max_searches > 0 else "disabled"
        argv = [
            executable,
            "exec",
            "--json",
            "--ephemeral",
            "--ignore-user-config",
            "--ignore-rules",
            "--strict-config",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--model",
            request.model,
            "--output-schema",
            str(schema_path),
            "--color",
            "never",
            "-C",
            str(cwd),
            "-c",
            'approval_policy="never"',
            "-c",
            "mcp_servers={}",
            "-c",
            "features.plugins=false",
            "-c",
            f'web_search="{search}"',
        ]
        if request.reasoning_effort is not None:
            argv.extend(("-c", f'model_reasoning_effort="{request.reasoning_effort}"'))
        argv.append("-")
        return argv

    @staticmethod
    def _prompt(request: ProviderRequest) -> str:
        boundary = (
            "Execution boundary: return only the requested structured result. Do not run "
            "shell commands, inspect files, edit files, use MCP servers, or use plugins. "
            "Web search is the only permitted tool when the task requests research."
        )
        parts = [boundary]
        if request.system.strip():
            parts.extend(("\nApplication instructions:\n", request.system.strip()))
        parts.extend(("\nTask:\n", request.user.strip()))
        return "".join(parts)

    def _response(
        self, request: ProviderRequest, events: tuple[dict[str, Any], ...]
    ) -> ProviderResponse:
        final = ""
        thread_id: str | None = None
        tokens_in = 0
        tokens_out = 0
        searches = 0
        for event in events:
            event_type = event.get("type")
            if event_type == "thread.started" and event.get("thread_id"):
                thread_id = str(event["thread_id"])
            if event_type == "item.completed":
                item = event.get("item") or {}
                if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                    final = item["text"]
                elif item.get("type") == "web_search":
                    searches += 1
            if event_type == "turn.completed":
                usage = event.get("usage") or {}
                tokens_in = int(usage.get("input_tokens") or 0)
                tokens_out = int(usage.get("output_tokens") or 0)
            if event_type in {"turn.failed", "error"}:
                _raise_event_failure(event)
        if not final.strip():
            raise LLMRefused(self.name, "local CLI returned no final agent message")
        assert request.output_schema is not None  # checked before the subprocess is started
        return ProviderResponse(
            text=_prune_optional_nulls(final, request.output_schema),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            searches_used=searches,
            search_telemetry_source=(
                "codex_jsonl.item.completed.web_search" if request.max_searches > 0 else None
            ),
            reported_model=request.model,
            gateway=self.name,
            search_engine=(f"codex_web_search_{self.search_mode}" if searches else None),
            reported_provider=self._cli_version(),
            provider_generation_id=thread_id,
            provider_reported_cost=Money(0),
            cost_source="subscription_included",
        )

    def _cli_version(self) -> str:
        if self._version is not None:
            return self._version
        executable = shutil.which(self.executable)
        if executable is None:
            self._version = self.name
            return self._version
        try:
            result = subprocess.run(  # noqa: S603 - fixed version probe, no shell.
                [executable, "--version"],
                capture_output=True,
                text=True,
                env=_minimal_environment(executable),
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            self._version = self.name
        else:
            version = result.stdout.strip().splitlines()
            self._version = version[0][:100] if result.returncode == 0 and version else self.name
        return self._version

    def _verify_subscription_cli(self, executable: str) -> None:
        if self._subscription_auth_verified:
            return
        version_label = self._cli_version()
        found = _VERSION.search(version_label)
        if found is None or _version_tuple(found.group("version")) < _version_tuple(
            self.minimum_version
        ):
            raise LLMPreDispatchFailure(
                self.name,
                f"Codex CLI {self.minimum_version} or newer is required",
            )
        try:
            status = subprocess.run(  # noqa: S603 - fixed auth-status probe, no shell.
                [executable, "login", "status"],
                capture_output=True,
                text=True,
                env=_minimal_environment(executable),
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise LLMPreDispatchFailure(
                self.name, "could not verify local subscription authentication"
            ) from exc
        output = f"{status.stdout}\n{status.stderr}"
        if status.returncode != 0 or "logged in using chatgpt" not in output.casefold():
            raise LLMPreDispatchFailure(
                self.name,
                "Codex CLI must be logged in using ChatGPT subscription authentication",
            )
        self._subscription_auth_verified = True


def _minimal_environment(executable: str) -> dict[str, str]:
    """Provide only what the CLI needs, never inherited application credentials."""
    path_entries = dict.fromkeys(
        (
            str(Path(executable).resolve().parent),
            str(Path(sys.executable).resolve().parent),
            *os.defpath.split(os.pathsep),
        )
    )
    return {
        "HOME": str(Path.home()),
        "LANG": "en_US.UTF-8",
        "PATH": os.pathsep.join(path_entries),
    }


_UNSUPPORTED_STRICT_SCHEMA_KEYWORDS = frozenset(
    {
        "uniqueItems",
        "minItems",
        "maxItems",
        "minProperties",
        "maxProperties",
        "allOf",
        "if",
        "then",
        "else",
    }
)


def _strict_output_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Adapt the service schema to Codex's strict structured-output dialect.

    The service's frozen schemas intentionally use ordinary JSON Schema optional
    properties for backward compatibility. Codex requires every object property in
    ``required``. Preserve the service contract by making previously optional fields
    nullable for the provider; :func:`_prune_optional_nulls` removes those transport-only
    nulls before the canonical validator sees the response. Also strips validation
    keywords not permitted in OpenAI/Codex strict schema mode (e.g. ``uniqueItems``).
    """
    strict = deepcopy(schema)

    def visit(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                visit(item)
            return
        if not isinstance(node, dict):
            return

        for keyword in _UNSUPPORTED_STRICT_SCHEMA_KEYWORDS:
            node.pop(keyword, None)

        properties = node.get("properties")
        if isinstance(properties, dict):
            originally_required = set(node.get("required", ()))
            for name, child in tuple(properties.items()):
                visit(child)
                if name not in originally_required:
                    properties[name] = {"anyOf": [child, {"type": "null"}]}
            node["required"] = list(properties)
            node["additionalProperties"] = False

        for key, child in node.items():
            if key != "properties":
                visit(child)

    visit(strict)
    return strict


def _prune_optional_nulls(text: str, schema: dict[str, Any]) -> str:
    """Remove provider-only null placeholders for canonically optional properties."""
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return text

    def prune(item: Any, node: Any) -> Any:
        if isinstance(item, list):
            item_schema = node.get("items", {}) if isinstance(node, dict) else {}
            return [prune(value, item_schema) for value in item]
        if not isinstance(item, dict):
            return item

        properties = node.get("properties", {}) if isinstance(node, dict) else {}
        required = set(node.get("required", ())) if isinstance(node, dict) else set()
        cleaned: dict[str, Any] = {}
        for key, value in item.items():
            property_schema = properties.get(key, {})
            if value is None and key in properties and key not in required:
                continue
            cleaned[key] = prune(value, property_schema)
        return cleaned

    return json.dumps(prune(value, schema), separators=(",", ":"))


def _version_tuple(value: str) -> tuple[int, int, int]:
    major, minor, patch = value.split(".")
    return int(major), int(minor), int(patch)


def _communicate(
    process: subprocess.Popen[str],
    prompt: str,
    *,
    timeout_s: float,
    cancellation_check: Any,
) -> tuple[str, str]:
    # ``time.monotonic`` pauses while macOS is asleep. A laptop sleep therefore extended
    # a nominal 900-second live research bound past 50 minutes (Issue #235 U7). Provider
    # timeouts are elapsed wall-clock safety bounds, including sleep, so use the system
    # wall clock here; a backward clock correction can delay by one poll, while sleep may
    # never grant the provider an unbounded extension.
    deadline = time.time() + timeout_s
    if process.stdin is not None:
        process.stdin.write(prompt)
        process.stdin.close()
        process.stdin = None
    while True:
        if cancellation_check is not None:
            cancellation_check()
        remaining = deadline - time.time()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(process.args, timeout_s)
        try:
            return process.communicate(timeout=min(_POLL_SECONDS, remaining))
        except subprocess.TimeoutExpired:
            pass


def _terminate_process_group(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=_TERMINATE_GRACE_SECONDS)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        if process.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def _events(stdout: str, *, allow_empty: bool = False) -> tuple[dict[str, Any], ...]:
    parsed: list[dict[str, Any]] = []
    # JSONL separates records with LF. Unicode line separators are legal inside JSON
    # strings, and str.splitlines() would break those events apart.
    for line in stdout.split("\n"):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            raise LLMUnavailable(self_name(), "local CLI emitted malformed JSONL") from exc
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            raise LLMUnavailable(self_name(), "local CLI emitted an invalid event")
        parsed.append(event)
    if not parsed and not allow_empty:
        raise LLMUnavailable(self_name(), "local CLI emitted no JSONL events")
    return tuple(parsed)


def self_name() -> str:
    return CodexCliAdapter.name


def _failure_text(events: tuple[dict[str, Any], ...], stderr: str) -> str:
    fragments = [stderr]
    for event in events:
        if event.get("type") not in {"turn.failed", "error"}:
            continue
        error = event.get("error")
        if isinstance(error, dict):
            fragments.extend(str(value) for value in error.values())
        elif error is not None:
            fragments.append(str(error))
        if event.get("message") is not None:
            fragments.append(str(event["message"]))
    return " ".join(fragments).casefold()


def _raise_terminal_failure(
    returncode: int, *, events: tuple[dict[str, Any], ...], stderr: str
) -> None:
    detail = _failure_text(events, stderr)
    if any(term in detail for term in ("rate limit", "usage limit", "capacity")):
        raise LLMUnavailable(self_name(), "subscription capacity exhausted")
    if any(term in detail for term in ("not logged in", "authentication", "unauthorized")):
        raise LLMUnavailable(self_name(), "subscription authentication failed")
    if any(term in detail for term in ("refusal", "content filter", "safety")):
        raise LLMRefused(self_name(), "local model refused the request")
    raise LLMUnavailable(self_name(), f"local CLI exited with status {returncode}")


def _raise_event_failure(event: dict[str, Any]) -> None:
    text = _failure_text((event,), "")
    if any(term in text for term in ("refusal", "content filter", "safety")):
        raise LLMRefused(self_name(), "local model refused the request")
    if any(term in text for term in ("rate limit", "usage limit", "capacity")):
        raise LLMUnavailable(self_name(), "subscription capacity exhausted")
    if any(term in text for term in ("not logged in", "authentication", "unauthorized")):
        raise LLMUnavailable(self_name(), "subscription authentication failed")
    raise LLMUnavailable(self_name(), "local CLI turn failed")


__all__ = ["CodexCliAdapter"]
