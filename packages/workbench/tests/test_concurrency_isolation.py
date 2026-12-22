from __future__ import annotations

import asyncio
import json
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Iterator

from mip_contracts.config import AppConfig
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.evaluation_runtime import InMemoryRequestStoreFactory
from mip_workbench import WorkbenchSettings, create_app


async def _request(app: Any, method: str, path: str, *, body: bytes = b"", headers=()):
    sent: list[dict[str, Any]] = []
    events = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive() -> dict[str, Any]:
        return events.pop(0)

    async def send(event: dict[str, Any]) -> None:
        sent.append(event)

    await app(
        {"type": "http", "method": method, "path": path, "headers": list(headers)},
        receive,
        send,
    )
    return sent


def _session_headers(app: Any) -> tuple[tuple[bytes, bytes], tuple[bytes, bytes]]:
    sid = "concurrency-session"
    csrf = "concurrency-csrf"
    app.sessions.put(sid, (time.time() + 60, csrf))
    return (b"cookie", f"mip_session={sid}".encode()), (b"x-csrf-token", csrf.encode())


class _RequestStore:
    def __init__(self, store_id: int, barrier: threading.Barrier) -> None:
        self.store_id = store_id
        self.barrier = barrier
        self.operations: list[str] = []

    def history(self, **_kwargs: Any) -> list[Any]:
        self.operations.append("history")
        self.barrier.wait(timeout=3)
        return []

    def append_feedback(self, **_kwargs: Any) -> None:
        self.operations.append("feedback")
        self.barrier.wait(timeout=3)


class _RequestStoreFactory:
    def __init__(self) -> None:
        self.barrier = threading.Barrier(2)
        self.stores: list[_RequestStore] = []
        self._lock = threading.Lock()

    @contextmanager
    def store_for_request(self, *, actor: str) -> Iterator[_RequestStore]:
        del actor
        with self._lock:
            store = _RequestStore(len(self.stores), self.barrier)
            self.stores.append(store)
        yield store


class _Service:
    def __init__(self, store: Any) -> None:
        self.store = store
        self.config = AppConfig()

    def for_store(self, store: Any) -> _Service:
        return _Service(store)


class _Learning:
    def __init__(self, store: Any) -> None:
        self.store = store

    def for_store(self, store: Any) -> _Learning:
        return _Learning(store)

    def append_feedback(self, **kwargs: Any) -> SimpleNamespace:
        self.store.append_feedback(**kwargs)
        return SimpleNamespace(model_dump=lambda **_options: {"feedback_id": "feedback"})


def test_simultaneous_history_refresh_and_feedback_do_not_share_a_transaction() -> None:
    factory = _RequestStoreFactory()
    base_store = object()
    app = create_app(
        service=_Service(base_store),
        reader=base_store,
        learning=_Learning(base_store),
        settings=WorkbenchSettings(auth_token="test-token"),
        store_for_request=factory.store_for_request,
    )
    cookie, csrf = _session_headers(app)
    common = (cookie, csrf)
    results: list[list[dict[str, Any]] | BaseException] = []

    def run(method: str, path: str, body: bytes = b"") -> None:
        try:
            headers = common + ((b"content-type", b"application/json"),) if body else common
            results.append(asyncio.run(_request(app, method, path, body=body, headers=headers)))
        except BaseException as exc:  # pragma: no cover - assertion below reports it
            results.append(exc)

    feedback = json.dumps({"scope": "run", "label": "preferred"}).encode()
    threads = [
        threading.Thread(target=run, args=("GET", "/history")),
        threading.Thread(target=run, args=("POST", "/feedback", feedback)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert all(not isinstance(result, BaseException) for result in results)
    assert len(factory.stores) == 2
    assert {operation for store in factory.stores for operation in store.operations} == {
        "history",
        "feedback",
    }
    assert {result[0]["status"] for result in results if not isinstance(result, BaseException)} == {
        200,
        201,
    }


def test_audit_actor_is_isolated_per_request() -> None:
    store = InMemoryStore()
    factory = InMemoryRequestStoreFactory(store)
    barrier = threading.Barrier(2)
    actors = ("workbench:actor-a", "workbench:actor-b")

    def write(actor: str) -> None:
        with factory.store_for_request(actor=actor) as request_store:
            barrier.wait(timeout=3)
            request_store.record_health_event(
                component="test",
                event_type="request",
                source=actor,
                error_type="SyntheticError",
                at=None,
            )

    threads = [threading.Thread(target=write, args=(actor,)) for actor in actors]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    rows = store.audit
    assert {row.actor for row in rows} == set(actors)
    assert {row.object_id for row in rows} == set(actors)


class _TransactionalStore:
    def __init__(self, pending: list[str], barrier: threading.Barrier) -> None:
        self.pending = pending
        self.barrier = barrier

    def write(self, value: str) -> None:
        self.pending.append(value)
        self.barrier.wait(timeout=3)
        if value == "fail":
            raise RuntimeError("request failure")


class _TransactionalFactory:
    def __init__(self) -> None:
        self.committed: list[str] = []
        self.barrier = threading.Barrier(2)

    @contextmanager
    def store_for_request(self, *, actor: str) -> Iterator[_TransactionalStore]:
        del actor
        pending: list[str] = []
        store = _TransactionalStore(pending, self.barrier)
        try:
            yield store
        except BaseException:
            raise
        else:
            self.committed.extend(pending)


class _Commands:
    def __init__(self, store: Any) -> None:
        self.store = store

    def for_store(self, store: Any) -> _Commands:
        return _Commands(store)

    def create_subject(self, display_name: str) -> SimpleNamespace:
        self.store.write(display_name)
        return SimpleNamespace(
            subject_id="subject",
            model_dump=lambda **_options: {"subject_id": "subject"},
        )


def test_request_failure_rolls_back_only_its_own_writes() -> None:
    factory = _TransactionalFactory()
    base_store = object()
    app = create_app(
        service=SimpleNamespace(store=base_store, config=AppConfig()),
        reader=base_store,
        commands=_Commands(base_store),
        settings=WorkbenchSettings(auth_token="test-token"),
        store_for_request=factory.store_for_request,
    )
    cookie, csrf = _session_headers(app)
    headers = (cookie, csrf, (b"content-type", b"application/json"))
    results: list[BaseException | list[dict[str, Any]]] = []

    def run(value: str) -> None:
        try:
            results.append(
                asyncio.run(
                    _request(
                        app,
                        "POST",
                        "/subjects",
                        body=json.dumps({"display_name": value}).encode(),
                        headers=headers,
                    )
                )
            )
        except BaseException as exc:
            results.append(exc)

    threads = [threading.Thread(target=run, args=(value,)) for value in ("keep", "fail")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert factory.committed == ["keep"]
    assert any(isinstance(result, RuntimeError) for result in results)
    successful = [result for result in results if isinstance(result, list)]
    assert successful and successful[0][0]["status"] == 201


def test_pool_exhaustion_yields_a_clean_503_not_a_hang() -> None:
    @contextmanager
    def exhausted_store_for_request(*, actor: str) -> Iterator[Any]:
        del actor
        raise TimeoutError("pool exhausted")
        yield  # pragma: no cover

    app = create_app(
        service=SimpleNamespace(store=object(), config=AppConfig()),
        reader=object(),
        settings=WorkbenchSettings(auth_token="test-token"),
        store_for_request=exhausted_store_for_request,
    )
    sent = asyncio.run(_request(app, "GET", "/"))
    assert sent[0]["status"] == 503
    assert json.loads(sent[1]["body"]) == {"error": "temporarily_unavailable"}
