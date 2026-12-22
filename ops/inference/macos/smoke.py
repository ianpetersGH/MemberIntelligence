#!/usr/bin/env python3
"""Run a body-silent authenticated TLS smoke against one llama-server."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import ssl
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit


class Response(Protocol):
    status: int

    def read(self) -> bytes: ...


class Connection(Protocol):
    def request(
        self,
        method: str,
        url: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> None: ...

    def getresponse(self) -> Response: ...

    def close(self) -> None: ...


ConnectionFactory = Callable[[str, int, ssl.SSLContext, float], Connection]


class _HTTPSConnection:
    """Expose only the HTTPS connection surface used by the smoke."""

    def __init__(self, host: str, port: int, context: ssl.SSLContext, timeout: float) -> None:
        self._connection = http.client.HTTPSConnection(host, port, context=context, timeout=timeout)

    def request(
        self,
        method: str,
        url: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._connection.request(method, url, body=body, headers=headers or {})

    def getresponse(self) -> Response:
        return self._connection.getresponse()

    def close(self) -> None:
        self._connection.close()


def _connection(host: str, port: int, context: ssl.SSLContext, timeout: float) -> Connection:
    return _HTTPSConnection(host, port, context, timeout)


def _read_token(path: Path) -> str:
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o007:
        raise ValueError("token file must not be accessible by other users")
    tokens = [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if len(tokens) != 1:
        raise ValueError("token file must contain exactly one non-comment token")
    return tokens[0]


def _json_request(
    connection: Connection,
    method: str,
    path: str,
    *,
    token: str | None,
    body: dict[str, Any] | None = None,
) -> tuple[int, bytes]:
    headers = {"Accept": "application/json"}
    encoded = None
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        headers["Content-Type"] = "application/json"
        encoded = json.dumps(body, separators=(",", ":")).encode("utf-8")
    connection.request(method, path, body=encoded, headers=headers)
    response = connection.getresponse()
    return response.status, response.read()


def smoke(
    *,
    base_url: str,
    ca_certificate: Path,
    token_file: Path,
    timeout: float = 30.0,
    connection_factory: ConnectionFactory = _connection,
) -> str:
    parsed = urlsplit(base_url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path.rstrip("/")
    ):
        raise ValueError("base URL must be an HTTPS origin without credentials, query, or path")
    token = _read_token(token_file)
    context = ssl.create_default_context(cafile=os.fspath(ca_certificate))
    connection = connection_factory(parsed.hostname, parsed.port or 443, context, timeout)
    try:
        status, _body = _json_request(connection, "GET", "/health", token=token)
        if status != 200:
            raise RuntimeError(f"authenticated health request returned HTTP {status}")

        status, _body = _json_request(
            connection,
            "POST",
            "/v1/chat/completions",
            token=None,
            body={
                "model": "unauthenticated-request-must-not-dispatch",
                "messages": [{"role": "user", "content": "Synthetic access-control check."}],
                "max_tokens": 1,
            },
        )
        if status not in {401, 403}:
            raise RuntimeError(f"unauthenticated completion was not rejected (HTTP {status})")

        status, models_body = _json_request(connection, "GET", "/v1/models", token=token)
        if status != 200:
            raise RuntimeError(f"authenticated model discovery returned HTTP {status}")
        try:
            models = json.loads(models_body)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise RuntimeError("model discovery returned invalid JSON") from error
        data = models.get("data") if isinstance(models, dict) else None
        model_ids = [row.get("id") for row in data] if isinstance(data, list) else []
        if len(model_ids) != 1 or not isinstance(model_ids[0], str) or not model_ids[0]:
            raise RuntimeError("model discovery must report exactly one non-empty model ID")
        model_id = model_ids[0]

        status, completion_body = _json_request(
            connection,
            "POST",
            "/v1/chat/completions",
            token=token,
            body={
                "model": model_id,
                "messages": [{"role": "user", "content": "Reply with the single word READY."}],
                "max_tokens": 8,
                "temperature": 0,
                "stream": False,
            },
        )
        if status != 200:
            raise RuntimeError(f"authenticated completion returned HTTP {status}")
        try:
            completion = json.loads(completion_body)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise RuntimeError("completion returned invalid JSON") from error
        choices = completion.get("choices") if isinstance(completion, dict) else None
        first = choices[0] if isinstance(choices, list) and choices else None
        message = first.get("message") if isinstance(first, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("completion response contained no assistant text")
        return model_id
    finally:
        connection.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--ca-certificate", type=Path, required=True)
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args(argv)
    try:
        model_id = smoke(
            base_url=args.base_url,
            ca_certificate=args.ca_certificate,
            token_file=args.token_file,
            timeout=args.timeout,
        )
    except (http.client.HTTPException, OSError, ValueError, RuntimeError, ssl.SSLError) as error:
        print(f"inference smoke failed: {error}", file=sys.stderr)
        return 1
    print(
        "PASS: authenticated TLS health and completion succeeded; "
        f"unauthenticated completion was rejected; server_model_id={model_id}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
