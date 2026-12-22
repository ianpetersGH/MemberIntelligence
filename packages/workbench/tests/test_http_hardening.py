from __future__ import annotations

import json
import socket
import threading
import time
from http import HTTPStatus
from types import SimpleNamespace
from typing import Any

import pytest

import mip_workbench.server as server_module
from mip_workbench.server import serve


class _CapturingServer(server_module.ThreadingHTTPServer):
    instances: list[_CapturingServer] = []
    daemon_threads = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.instances.append(self)


class _Application:
    settings = SimpleNamespace(max_request_bytes=1_024)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["path"] == "/boom":
            raise RuntimeError("database password and member-tail must not escape")
        await receive()
        body = json.dumps({"ok": True}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": body})


@pytest.fixture()
def running_server(monkeypatch: pytest.MonkeyPatch):
    _CapturingServer.instances.clear()
    monkeypatch.setattr(server_module, "ThreadingHTTPServer", _CapturingServer)
    events: list[dict[str, Any]] = []
    thread = threading.Thread(
        target=serve,
        kwargs={
            "application": _Application(),
            "host": "127.0.0.1",
            "port": 0,
            "access_logger": events.append,
        },
        daemon=True,
    )
    thread.start()
    deadline = time.monotonic() + 3
    while not _CapturingServer.instances and time.monotonic() < deadline:
        time.sleep(0.01)
    assert _CapturingServer.instances
    httpd = _CapturingServer.instances[0]
    try:
        yield httpd.server_address[1], events
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)


def _raw(port: int, request: bytes, *, wait_for_close: bool = True) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=3) as connection:
        connection.sendall(request)
        if wait_for_close:
            connection.shutdown(socket.SHUT_WR)
        chunks: list[bytes] = []
        while True:
            try:
                chunk = connection.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            chunks.append(chunk)
    return b"".join(chunks)


def _status(response: bytes) -> int:
    return int(response.split(b" ", 2)[1])


def test_malformed_content_length_is_a_400_not_a_crash(running_server) -> None:
    port, _events = running_server
    cases = (
        b"Content-Length: nope\r\n",
        b"Content-Length: -1\r\n",
        b"Content-Length: " + b"9" * 5000 + b"\r\n",
        b"",
    )
    for content_length in cases:
        response = _raw(
            port,
            b"POST /ok HTTP/1.0\r\n" + content_length + b"Content-Type: application/json\r\n\r\n{}",
        )
        assert _status(response) == HTTPStatus.BAD_REQUEST
        assert b'"error":"invalid_content_length"' in response
    oversized = _raw(
        port,
        b"POST /ok HTTP/1.0\r\nContent-Length: 1025\r\n\r\n",
    )
    assert _status(oversized) == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert b'"error":"request_too_large"' in oversized
    chunked = _raw(
        port,
        b"POST /ok HTTP/1.0\r\nTransfer-Encoding: chunked\r\n\r\n1\r\nx\r\n0\r\n\r\n",
    )
    assert _status(chunked) == HTTPStatus.LENGTH_REQUIRED


def test_database_error_returns_structured_500_and_connection_survives(running_server) -> None:
    port, events = running_server
    response = _raw(port, b"GET /boom HTTP/1.0\r\n\r\n")
    assert _status(response) == HTTPStatus.INTERNAL_SERVER_ERROR
    assert b'"error":"internal"' in response
    assert b"database password" not in response
    assert any(event.get("status") == 500 and event.get("ref") for event in events)

    healthy = _raw(port, b"GET /ok HTTP/1.0\r\n\r\n")
    assert _status(healthy) == HTTPStatus.OK


def test_unknown_path_is_logged_redacted(running_server) -> None:
    port, events = running_server
    tail = b"member-value-should-not-be-logged"
    response = _raw(port, b"GET /unknown/" + tail + b"?secret=query HTTP/1.0\r\n\r\n")
    assert _status(response) == HTTPStatus.OK
    event = events[-1]
    assert event["method"] == "GET"
    assert event["route"] == "/unknown/…"
    assert tail.decode() not in json.dumps(events)


def test_client_disconnect_mid_body_does_not_kill_the_server(running_server) -> None:
    port, _events = running_server
    connection = socket.create_connection(("127.0.0.1", port), timeout=3)
    connection.sendall(b"POST /ok HTTP/1.0\r\nContent-Length: 100\r\n\r\npartial")
    connection.close()
    time.sleep(0.1)
    healthy = _raw(port, b"GET /ok HTTP/1.0\r\n\r\n")
    assert _status(healthy) == HTTPStatus.OK
