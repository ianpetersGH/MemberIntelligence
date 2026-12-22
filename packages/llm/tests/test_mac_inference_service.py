"""Static and offline checks for the native macOS inference service (#574)."""

from __future__ import annotations

import importlib.util
import json
import plistlib
import stat
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).parents[3]
ASSET_ROOT = ROOT / "ops/inference/macos"
PLIST = ASSET_ROOT / "org.memberintelligence.llama-server.plist"


def _load_script(name: str) -> ModuleType:
    path = ASSET_ROOT / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"mac_inference_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


VALIDATOR = _load_script("validate_service")
SMOKE = _load_script("smoke")


def _rendered_document(*, host: str = "10.23.4.5") -> dict[str, Any]:
    document = plistlib.loads(PLIST.read_bytes())
    replacements = {
        "@LLAMA_SERVER_PATH@": "/usr/local/libexec/mip-inference/llama-server",
        "@MODEL_FILE_PATH@": "/usr/local/var/mip-inference/models/selected.gguf",
        "@PRIVATE_BIND_ADDRESS@": host,
        "@PORT@": "8443",
        "@TLS_CERTIFICATE_PATH@": "/usr/local/etc/mip-inference/tls.crt",
        "@TLS_PRIVATE_KEY_PATH@": "/usr/local/etc/mip-inference/tls.key",
        "@API_TOKEN_FILE_PATH@": "/usr/local/etc/mip-inference/api-token",
    }
    document["ProgramArguments"] = [
        replacements.get(argument, argument) for argument in document["ProgramArguments"]
    ]
    return document


def _write_plist(tmp_path: Path, document: dict[str, Any]) -> Path:
    path = tmp_path / "service.plist"
    path.write_bytes(plistlib.dumps(document))
    return path


def test_checked_launchd_template_is_valid_and_inert() -> None:
    assert VALIDATOR.validate(PLIST, rendered=False) == []
    parsed = plistlib.loads(PLIST.read_bytes())
    arguments = parsed["ProgramArguments"]
    assert parsed["UserName"] == "_mipinference"
    assert "--api-key-file" in arguments
    assert "--api-key" not in arguments
    assert arguments.count("--model") == 1
    assert "--models-dir" not in arguments
    assert not any("alias" in argument for argument in arguments)
    assert "--log-disable" in arguments
    assert parsed["StandardOutPath"] == parsed["StandardErrorPath"] == "/dev/null"
    assert "EnvironmentVariables" not in parsed


def test_checked_template_passes_macos_plutil_when_available() -> None:
    command = ["plutil", "-lint", str(PLIST)]
    if Path("/usr/bin/plutil").is_file():
        command[0] = "/usr/bin/plutil"
        result = subprocess.run(command, check=False, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
    else:
        assert plistlib.loads(PLIST.read_bytes())["Label"] == VALIDATOR.LABEL


def test_runbook_uses_a_macos_safe_mktemp_suffix() -> None:
    runbook = (ASSET_ROOT / "README.md").read_text(encoding="utf-8")
    assert "org.memberintelligence.llama-server.plist.XXXXXX" in runbook
    assert "org.memberintelligence.llama-server.XXXXXX.plist" not in runbook


def test_rendered_service_requires_a_literal_private_interface(tmp_path: Path) -> None:
    private = _write_plist(tmp_path, _rendered_document())
    assert VALIDATOR.validate(private, rendered=True) == []

    public = _write_plist(tmp_path, _rendered_document(host="203.0.113.7"))
    assert VALIDATOR.validate(public, rendered=True) == [
        "--host must be an RFC1918 or unique-local private address"
    ]


@pytest.mark.parametrize(
    "mutation",
    [
        lambda document: document["ProgramArguments"].extend(["--api-key", "embedded-token"]),
        lambda document: document["ProgramArguments"].remove("--log-disable"),
        lambda document: document.update({"EnvironmentVariables": {"LLAMA_API_KEY": "token"}}),
    ],
)
def test_validator_rejects_secret_or_logging_regressions(tmp_path: Path, mutation: Any) -> None:
    document = _rendered_document()
    mutation(document)
    errors = VALIDATOR.validate(_write_plist(tmp_path, document), rendered=True)
    assert errors


class _FakeConnection:
    def __init__(self, responses: Iterator[SimpleNamespace]) -> None:
        self.responses = responses
        self.requests: list[tuple[str, str, bytes | None, dict[str, str]]] = []
        self.closed = False

    def request(
        self,
        method: str,
        url: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.requests.append((method, url, body, headers or {}))

    def getresponse(self) -> SimpleNamespace:
        return next(self.responses)

    def close(self) -> None:
        self.closed = True


def _response(status: int, body: dict[str, Any] | str) -> SimpleNamespace:
    encoded = json.dumps(body).encode() if isinstance(body, dict) else body.encode()
    return SimpleNamespace(status=status, read=lambda: encoded)


def _token_file(tmp_path: Path, mode: int = 0o600) -> Path:
    path = tmp_path / "token"
    path.write_text("fixture-token\n", encoding="utf-8")
    path.chmod(mode)
    return path


def test_smoke_proves_tls_auth_and_uses_the_server_reported_model_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model_id = "actual-server-reported-id"
    connection = _FakeConnection(
        iter(
            [
                _response(200, {"status": "ok"}),
                _response(401, {"error": "unauthorized"}),
                _response(200, {"data": [{"id": model_id}]}),
                _response(
                    200,
                    {"choices": [{"message": {"role": "assistant", "content": "READY"}}]},
                ),
            ]
        )
    )
    seen_factory: list[tuple[str, int, float]] = []

    def factory(host: str, port: int, _context: object, timeout: float) -> _FakeConnection:
        seen_factory.append((host, port, timeout))
        return connection

    monkeypatch.setattr(SMOKE.ssl, "create_default_context", lambda **_kwargs: object())
    returned = SMOKE.smoke(
        base_url="https://127.0.0.1:18443",
        ca_certificate=tmp_path / "ca.pem",
        token_file=_token_file(tmp_path),
        timeout=12.5,
        connection_factory=factory,
    )

    assert returned == model_id
    assert seen_factory == [("127.0.0.1", 18443, 12.5)]
    assert connection.closed is True
    assert connection.requests[0][1] == "/health"
    assert connection.requests[0][3]["Authorization"] == "Bearer fixture-token"
    assert "Authorization" not in connection.requests[1][3]
    completion = json.loads(connection.requests[3][2])
    assert completion["model"] == model_id


def test_smoke_fails_closed_without_echoing_a_response_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = _FakeConnection(iter([_response(503, "private server response")]))
    monkeypatch.setattr(SMOKE.ssl, "create_default_context", lambda **_kwargs: object())

    with pytest.raises(
        RuntimeError, match="authenticated health request returned HTTP 503"
    ) as error:
        SMOKE.smoke(
            base_url="https://127.0.0.1:18443",
            ca_certificate=tmp_path / "ca.pem",
            token_file=_token_file(tmp_path),
            connection_factory=lambda *_args: connection,
        )
    assert "private server response" not in str(error.value)
    assert connection.closed is True


def test_smoke_refuses_a_successful_unauthenticated_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = _FakeConnection(
        iter([_response(200, {"status": "ok"}), _response(200, {"choices": []})])
    )
    monkeypatch.setattr(SMOKE.ssl, "create_default_context", lambda **_kwargs: object())

    with pytest.raises(RuntimeError, match="unauthenticated completion was not rejected"):
        SMOKE.smoke(
            base_url="https://127.0.0.1:18443",
            ca_certificate=tmp_path / "ca.pem",
            token_file=_token_file(tmp_path),
            connection_factory=lambda *_args: connection,
        )


def test_smoke_refuses_more_than_one_server_reported_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = _FakeConnection(
        iter(
            [
                _response(200, {"status": "ok"}),
                _response(401, {"error": "unauthorized"}),
                _response(200, {"data": [{"id": "model-a"}, {"id": "model-b"}]}),
            ]
        )
    )
    monkeypatch.setattr(SMOKE.ssl, "create_default_context", lambda **_kwargs: object())

    with pytest.raises(RuntimeError, match="exactly one non-empty model ID"):
        SMOKE.smoke(
            base_url="https://127.0.0.1:18443",
            ca_certificate=tmp_path / "ca.pem",
            token_file=_token_file(tmp_path),
            connection_factory=lambda *_args: connection,
        )


@pytest.mark.parametrize(
    "base_url",
    [
        "http://127.0.0.1:18443",
        "https://credential@127.0.0.1:18443",
        "https://127.0.0.1:18443/v1",
    ],
)
def test_smoke_rejects_non_tls_credentialed_or_pathful_origins(
    tmp_path: Path, base_url: str
) -> None:
    with pytest.raises(ValueError, match="base URL must be an HTTPS origin"):
        SMOKE.smoke(
            base_url=base_url,
            ca_certificate=tmp_path / "ca.pem",
            token_file=_token_file(tmp_path),
        )


def test_smoke_rejects_a_world_readable_token_file(tmp_path: Path) -> None:
    token_file = _token_file(tmp_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IROTH)
    with pytest.raises(ValueError, match="must not be accessible by other users"):
        SMOKE.smoke(
            base_url="https://127.0.0.1:18443",
            ca_certificate=tmp_path / "ca.pem",
            token_file=token_file,
        )
