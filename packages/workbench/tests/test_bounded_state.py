from __future__ import annotations

import threading
import time
from types import SimpleNamespace

from mip_contracts.bounded import BoundedTTLCache
from mip_contracts.config import AppConfig
from mip_contracts.evaluation import EvaluationRequest, SeedIdentity, unknown_evaluation_assertions
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.evaluation import EvaluationApplicationService
from mip_workbench import WorkbenchSettings, create_app
from mip_workbench.commands import WorkbenchCommands


class _DurableTestStore:
    def __init__(self) -> None:
        self._inner = InMemoryStore()

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_sessions_expire_without_the_cookie_returning() -> None:
    now = [100.0]
    cache = BoundedTTLCache[str, tuple[float, str]](
        max_entries=2, ttl_seconds=10, clock=lambda: now[0]
    )
    cache.put("abandoned", (time.time() + 60, "csrf"))
    now[0] = 111.0
    assert len(cache) == 0
    assert cache.keys() == ()


def test_preflight_is_consumed_on_queue_and_replay_still_works() -> None:
    store = _DurableTestStore()
    commands = WorkbenchCommands(store=store)
    subject = commands.create_subject("queue replay")
    revision = commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Queue Replay", municipality="Alderbrook", age_band="adult"),
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
    )
    service = EvaluationApplicationService(store=store, config=AppConfig(), max_preflight_entries=2)
    request = EvaluationRequest(seed_revision_id=revision.revision_id, profile="low")

    preflight = service.preflight(request)
    run_id = service.queue(request, preflight.fingerprint)
    assert len(service._issued_preflights) == 0
    assert service.queue(request, preflight.fingerprint) == run_id
    assert len(service._issued_preflights) == 0


def test_caps_evict_oldest_not_newest() -> None:
    cache = BoundedTTLCache[str, str](max_entries=2, ttl_seconds=60)
    cache.put("oldest", "one")
    cache.put("middle", "two")
    assert cache.get("oldest") == "one"
    cache.put("newest", "three")
    assert cache.keys() == ("oldest", "newest")
    assert cache.get("middle") is None


def test_expired_session_under_concurrent_requests_is_safe() -> None:
    app = create_app(
        service=SimpleNamespace(store=object(), config=AppConfig()),
        reader=InMemoryStore(),
        settings=WorkbenchSettings(auth_token="test-token"),
    )
    app.sessions.put("expired", (time.time() - 1, "csrf"))
    results: list[object] = []
    lock = threading.Lock()

    def read_session() -> None:
        result = app._session("mip_session=expired")
        with lock:
            results.append(result)

    threads = [threading.Thread(target=read_session) for _ in range(32)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=3)

    assert results == [None] * 32
    assert len(app.sessions) == 0
