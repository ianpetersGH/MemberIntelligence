"""Local-only stdlib HTTP host for a composed ASGI workbench application.

The workbench package intentionally knows no store, worker, or LLM implementation.  A
deployment supplies a zero-argument composition factory; this module only enforces the
loopback transport boundary and invokes its ASGI result without a framework dependency.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import logging
import re
import secrets
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import urlsplit

from .app import normalize_route


def _factory(reference: str) -> Callable[[], Any]:
    module_name, separator, attribute = reference.partition(":")
    if not module_name or not separator or not attribute:
        raise ValueError("factory must use module:callable syntax")
    candidate = getattr(importlib.import_module(module_name), attribute, None)
    if not callable(candidate):
        raise ValueError("workbench factory must be a callable")
    return candidate


_safe_route = normalize_route


_CONTENT_LENGTH = re.compile(r"^[0-9]+$")


def _adapter_error(handler: BaseHTTPRequestHandler, status: HTTPStatus, error: str) -> None:
    body = json.dumps({"error": error}, separators=(",", ":")).encode()
    handler.send_response(status)
    handler.send_header("content-type", "application/json; charset=utf-8")
    handler.send_header("content-length", str(len(body)))
    handler.send_header("connection", "close")
    handler.end_headers()
    try:
        handler.wfile.write(body)
    except OSError:
        return


def serve(
    *,
    application: Any,
    host: str = "127.0.0.1",
    port: int = 8765,
    access_logger: Callable[[dict[str, Any]], None] | None = None,
) -> None:
    """Serve one ASGI callable on an explicit loopback interface only."""
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("workbench may bind only to localhost")
    logger = logging.getLogger("mip.workbench.server")
    logger.setLevel(logging.INFO)
    if access_logger is None:
        if not logger.handlers:
            logger.addHandler(logging.StreamHandler())
        logger.propagate = False

        def log_access(event: dict[str, Any]) -> None:
            logger.info("workbench_access %s", event)

        access_logger = log_access
    assert access_logger is not None
    emit_access = access_logger

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *_args: object) -> None:
            # Default access logs include paths and can accidentally become a privacy sink.
            return

        def do_GET(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
            self._handle()

        def do_POST(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
            self._handle()

        def _handle(self) -> None:
            limit = int(
                getattr(getattr(application, "settings", None), "max_request_bytes", 1_048_576)
            )
            transfer_encoding = self.headers.get("transfer-encoding", "").lower()
            if "chunked" in transfer_encoding:
                _adapter_error(self, HTTPStatus.LENGTH_REQUIRED, "length_required")
                emit_access(
                    {
                        "method": self.command,
                        "route": _safe_route(urlsplit(self.path).path),
                        "status": 411,
                    }
                )
                return
            raw_length = self.headers.get("content-length")
            if raw_length is None:
                if self.command in {"POST", "PUT", "PATCH"}:
                    _adapter_error(self, HTTPStatus.BAD_REQUEST, "invalid_content_length")
                    emit_access(
                        {
                            "method": self.command,
                            "route": _safe_route(urlsplit(self.path).path),
                            "status": 400,
                        }
                    )
                    return
                length = 0
            elif not _CONTENT_LENGTH.fullmatch(raw_length.strip()):
                _adapter_error(self, HTTPStatus.BAD_REQUEST, "invalid_content_length")
                emit_access(
                    {
                        "method": self.command,
                        "route": _safe_route(urlsplit(self.path).path),
                        "status": 400,
                    }
                )
                return
            else:
                try:
                    length = int(raw_length)
                except ValueError:
                    _adapter_error(self, HTTPStatus.BAD_REQUEST, "invalid_content_length")
                    emit_access(
                        {
                            "method": self.command,
                            "route": _safe_route(urlsplit(self.path).path),
                            "status": 400,
                        }
                    )
                    return
            if length > limit:
                _adapter_error(self, HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "request_too_large")
                emit_access(
                    {
                        "method": self.command,
                        "route": _safe_route(urlsplit(self.path).path),
                        "status": 413,
                    }
                )
                return
            try:
                body = self.rfile.read(length)
            except OSError:
                # A disconnected client is isolated to this handler thread.
                return
            if len(body) != length:
                _adapter_error(self, HTTPStatus.BAD_REQUEST, "incomplete_body")
                emit_access(
                    {
                        "method": self.command,
                        "route": _safe_route(urlsplit(self.path).path),
                        "status": 400,
                    }
                )
                return
            parts = urlsplit(self.path)
            scope = {
                "type": "http",
                "method": self.command,
                "path": parts.path,
                "query_string": parts.query.encode(),
                "headers": [
                    (key.lower().encode(), value.encode()) for key, value in self.headers.items()
                ],
            }
            sent: list[dict[str, Any]] = []
            received = False

            async def receive() -> dict[str, Any]:
                nonlocal received
                if received:
                    return {"type": "http.disconnect"}
                received = True
                return {"type": "http.request", "body": body, "more_body": False}

            async def send(message: dict[str, Any]) -> None:
                sent.append(message)

            try:
                asyncio.run(application(scope, receive, send))
            except Exception:
                reference = secrets.token_urlsafe(16)
                logger.exception("workbench_internal_error ref=%s", reference)
                _adapter_error(self, HTTPStatus.INTERNAL_SERVER_ERROR, "internal")
                emit_access(
                    {
                        "method": self.command,
                        "route": _safe_route(parts.path),
                        "status": 500,
                        "ref": reference,
                    }
                )
                return
            start = next((item for item in sent if item["type"] == "http.response.start"), None)
            if start is None:
                reference = secrets.token_urlsafe(16)
                logger.error("workbench_missing_response ref=%s", reference)
                _adapter_error(self, HTTPStatus.INTERNAL_SERVER_ERROR, "internal")
                return
            try:
                self.send_response(start["status"])
                for key, value in start.get("headers", []):
                    self.send_header(key.decode(), value.decode())
                self.end_headers()
                for message in sent:
                    if message["type"] == "http.response.body":
                        self.wfile.write(message.get("body", b""))
            except OSError:
                return
            emit_access(
                {
                    "method": self.command,
                    "route": _safe_route(parts.path),
                    "status": start["status"],
                }
            )

    ThreadingHTTPServer((host, port), Handler).serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the local Evaluation Workbench")
    parser.add_argument(
        "--factory", required=True, help="zero-argument module:callable composition factory"
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8765, type=int)
    args = parser.parse_args()
    serve(application=_factory(args.factory)(), host=args.host, port=args.port)


__all__ = ["main", "serve"]
