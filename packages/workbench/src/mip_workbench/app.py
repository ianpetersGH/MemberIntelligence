"""Small server-rendered ASGI workbench with local session and CSRF enforcement."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator
from urllib.parse import parse_qs

from mip_contracts.bounded import BoundedTTLCache
from mip_contracts.enums import FeedbackLabel, FeedbackScope
from mip_contracts.evaluation import (
    EvaluationAssertion,
    EvaluationCorrectionLink,
    EvaluationRequest,
    SeedIdentity,
)
from mip_contracts.ids import EvaluationRunId, GoldenCaseId, SeedRevisionId
from mip_contracts.outcomes import Correction
from mip_contracts.timeutil import parse_client_datetime

from . import views
from .assets import WORKBENCH_CSS, WORKBENCH_JS


@dataclass(frozen=True)
class WorkbenchSettings:
    auth_token: str
    session_ttl_seconds: int = 28_800
    bind_host: str = "127.0.0.1"
    artifact_root: str = ".mip/evaluations"
    history_page_size: int = 50
    max_request_bytes: int = 1_048_576
    max_session_entries: int = 1_000
    max_preflight_entries: int = 1_000
    preflight_ttl_seconds: float = 900.0

    def __post_init__(self) -> None:
        if not self.auth_token:
            raise ValueError("workbench requires a non-empty local authentication token")
        if self.bind_host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("workbench must bind to localhost")
        if not (1 <= self.history_page_size <= 200):
            raise ValueError("history page size must be between 1 and 200")
        if self.max_request_bytes < 1024:
            raise ValueError("request body limit is too small")
        if self.session_ttl_seconds <= 0:
            raise ValueError("session TTL must be positive")
        if self.max_session_entries < 1 or self.max_preflight_entries < 1:
            raise ValueError("session and preflight caps must be positive")
        if self.preflight_ttl_seconds <= 0:
            raise ValueError("preflight TTL must be positive")


@dataclass(frozen=True)
class Route:
    """One declarative workbench route.

    Authentication is deliberately true by default. A public route therefore has to be
    an explicit, reviewable exception in ``ROUTES`` rather than an omitted property.
    """

    method: str
    path_pattern: str
    handler: str
    parser: str = "none"
    auth: bool = True


ROUTES: tuple[Route, ...] = (
    Route("GET", "/login", "handle_login_form", auth=False),
    Route("POST", "/login", "handle_login_submit", parser="form", auth=False),
    Route("GET", "/static/workbench.js", "handle_static_js", auth=False),
    Route("GET", "/static/workbench.css", "handle_static_css", auth=False),
    Route("GET", "/", "handle_home", parser="query"),
    Route("GET", "/rail", "handle_rail", parser="query"),
    Route("GET", "/history", "handle_history", parser="query"),
    Route("GET", "/compare/:comparison_id", "handle_compare"),
    Route("GET", "/review", "handle_review"),
    Route("GET", "/quality", "handle_quality", parser="query"),
    Route("GET", "/system", "handle_system"),
    Route("GET", "/configuration", "handle_configuration"),
    Route("GET", "/runs/:run_id/status", "handle_run_status"),
    Route(
        "GET",
        "/runs/:run_id/artifacts/:artifact_id/download",
        "handle_run_artifact_download",
    ),
    Route("GET", "/runs/:run_id", "handle_run_detail"),
    Route("POST", "/preflight", "handle_preflight", parser="json"),
    Route("POST", "/queue", "handle_queue", parser="json"),
    Route("POST", "/queue/candidate", "handle_candidate_queue", parser="json"),
    Route("POST", "/subjects", "handle_subject_create", parser="json"),
    Route(
        "POST",
        "/subjects/:subject_id/revisions",
        "handle_subject_revision_create",
        parser="json",
    ),
    Route("POST", "/experiments", "handle_experiment_create", parser="json"),
    Route("POST", "/comparisons", "handle_comparison_create", parser="json"),
    Route("POST", "/feedback", "handle_feedback_create", parser="json"),
    Route("POST", "/quality/metrics", "handle_quality_metric_create", parser="json"),
    Route("POST", "/quality/cohorts", "handle_quality_cohort_create", parser="json"),
    Route("POST", "/golden-cases", "handle_golden_case_create", parser="json"),
    Route(
        "POST",
        "/golden-cases/:case_id/execute",
        "handle_golden_case_execute",
        parser="json",
    ),
    Route("POST", "/corrections", "handle_correction_create", parser="json"),
    Route("POST", "/runs/:run_id/archive", "handle_run_archive", parser="json"),
    Route("POST", "/runs/:run_id/cancel", "handle_run_cancel", parser="json"),
)

# Explicit public allowlist. Keep this small and testable; every other route is protected.
PUBLIC_ROUTE_ALLOWLIST = frozenset(
    {
        ("GET", "/login"),
        ("POST", "/login"),
        ("GET", "/static/workbench.js"),
        ("GET", "/static/workbench.css"),
    }
)
assert frozenset((route.method, route.path_pattern) for route in ROUTES if not route.auth) == (
    PUBLIC_ROUTE_ALLOWLIST
)


def normalize_route(path: str) -> str:
    """Return a privacy-safe route label without exposing identifiers or unknown paths."""
    parts = path.strip("/").split("/") if path.strip("/") else []
    if not parts:
        return "/"
    known_roots = {
        "login",
        "static",
        "rail",
        "history",
        "compare",
        "review",
        "quality",
        "system",
        "configuration",
        "preflight",
        "queue",
        "subjects",
        "experiments",
        "comparisons",
        "feedback",
        "golden-cases",
        "corrections",
        "runs",
    }
    if parts[0] not in known_roots:
        return f"/{parts[0]}/…"
    if parts[0] == "runs" and len(parts) >= 2:
        parts[1] = ":run_id"
    if parts[0] == "subjects" and len(parts) >= 2:
        parts[1] = ":subject_id"
    if parts[0] == "compare" and len(parts) >= 2:
        parts[1] = ":comparison_id"
    if "artifacts" in parts:
        index = parts.index("artifacts")
        if len(parts) > index + 1:
            parts[index + 1] = ":artifact_id"
    return "/" + "/".join(parts)


@dataclass(frozen=True)
class _Request:
    method: str
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    body: bytes
    params: dict[str, str]
    session: tuple[str, str] | None
    payload: Any = None


def _match_route(method: str, path: str) -> tuple[Route, dict[str, str]] | None:
    actual = path.strip("/").split("/") if path.strip("/") else []
    for route in ROUTES:
        if route.method != method:
            continue
        expected = route.path_pattern.strip("/").split("/") if route.path_pattern.strip("/") else []
        if len(actual) != len(expected):
            continue
        params: dict[str, str] = {}
        for actual_part, expected_part in zip(actual, expected):
            if expected_part.startswith(":"):
                params[expected_part[1:]] = actual_part
            elif actual_part != expected_part:
                break
        else:
            return route, params
    return None


@contextmanager
def _shared_store_for_request(store: Any, *, actor: str) -> Iterator[Any]:
    """Use the fake's context-local actor while retaining its shared instance."""
    request_context = getattr(store, "request_context", None)
    if callable(request_context):
        with request_context(actor):
            yield store
        return
    yield store


class _App:
    def __init__(
        self,
        *,
        service: Any,
        reader: Any,
        settings: WorkbenchSettings,
        commands: Any | None = None,
        learning: Any | None = None,
        correction_handler: Any | None = None,
        event_logger: Any | None = None,
        store_for_request: Any | None = None,
    ) -> None:
        if type(getattr(service, "store", None)).__name__ == "InMemoryStore":
            raise RuntimeError("workbench startup refuses InMemoryStore")
        self.service = service
        self.reader = reader
        self.settings = settings
        self.commands = commands
        self.learning = learning
        self.correction_handler = correction_handler
        self.event_logger = event_logger or (lambda _event: None)
        self._base_store = reader
        self.store_for_request = store_for_request or (
            lambda *, actor: _shared_store_for_request(self._base_store, actor=actor)
        )
        self.sessions: BoundedTTLCache[str, tuple[float, str]] = BoundedTTLCache(
            max_entries=settings.max_session_entries,
            ttl_seconds=settings.session_ttl_seconds,
        )

    def _bound_component(self, component: Any, store: Any) -> Any:
        if component is self._base_store or component is getattr(self.service, "store", None):
            return store
        binder = getattr(type(component), "for_store", None)
        return component.for_store(store) if callable(binder) else component

    def _for_request(self, store: Any) -> _App:
        request = copy(self)
        request.service = request._bound_component(self.service, store)
        request.reader = request._bound_component(self.reader, store)
        request.commands = (
            request._bound_component(self.commands, store) if self.commands is not None else None
        )
        request.learning = (
            request._bound_component(self.learning, store) if self.learning is not None else None
        )
        return request

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        actor = f"workbench:{secrets.token_urlsafe(16)}"
        try:
            with self.store_for_request(actor=actor) as store:
                await self._for_request(store)._handle(scope, receive, send)
        except TimeoutError:
            await self._json(
                send,
                {"error": "temporarily_unavailable"},
                status=HTTPStatus.SERVICE_UNAVAILABLE,
            )

    async def _handle(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        body = b""
        while True:
            event = await receive()
            body += event.get("body", b"")
            if len(body) > self.settings.max_request_bytes:
                await self._html(
                    send,
                    views.page(
                        "Request too large",
                        "<main id='main-content'><h1>Request too large</h1></main>",
                    ),
                    status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                )
                return
            if not event.get("more_body", False):
                break
        method = scope["method"].upper()
        path = scope["path"]
        query = parse_qs(scope.get("query_string", b"").decode())
        headers = {key.decode().lower(): value.decode() for key, value in scope.get("headers", [])}
        session = self._session(headers.get("cookie", ""))
        matched = _match_route(method, path)
        try:
            if matched is None:
                await self._not_found(send, session)
                return
            route, params = matched
            if route.auth:
                if session is None:
                    await self._redirect(send, "/login")
                    return
                # CSRF remains ahead of content parsing for every authenticated state
                # change; this preserves the old 403 rail even when a request body is
                # malformed.
                if method == "POST":
                    self._require_csrf(headers, session)
            payload = self._parse_payload(route, body, headers)
            request = _Request(
                method=method,
                path=path,
                query=query,
                headers=headers,
                body=body,
                params=params,
                session=session,
                payload=payload,
            )
            handler = getattr(self, route.handler)
            await handler(request, send)
        except PermissionError:
            await self._html(
                send,
                views.page(
                    "CSRF failed", "<main id='main-content'><h1>CSRF validation failed</h1></main>"
                ),
                status=HTTPStatus.FORBIDDEN,
            )
        except (ValueError, KeyError, json.JSONDecodeError) as exc:
            # Inputs are not logged or reflected into an error response.
            self.event_logger(
                {
                    "kind": "validation_error",
                    "route": normalize_route(path),
                    "error_type": type(exc).__name__,
                }
            )
            await self._html(send, views.validation_error(), status=HTTPStatus.BAD_REQUEST)

    def _parse_payload(self, route: Route, body: bytes, headers: dict[str, str]) -> Any:
        if route.parser == "form":
            return parse_qs(body.decode())
        if route.parser == "json":
            self._require_json(headers)
            return json.loads(body)
        return None

    async def _not_found(self, send: Any, session: tuple[str, str] | None) -> None:
        await self._html(
            send,
            views.page(
                "Not found",
                "<main id='main-content'><h1>Not found</h1></main>",
                csrf=session[1] if session is not None else None,
            ),
            status=HTTPStatus.NOT_FOUND,
        )

    @staticmethod
    def _csrf(request: _Request) -> tuple[str, str]:
        if request.session is None:
            raise PermissionError("authentication")
        return request.session

    async def handle_login_form(self, request: _Request, send: Any) -> None:
        await self._html(send, self._login_form())

    async def handle_login_submit(self, request: _Request, send: Any) -> None:
        values = request.payload
        token = values.get("token", [""])[0]
        if not hmac.compare_digest(token, self.settings.auth_token):
            await self._html(
                send, self._login_form("Invalid local token."), status=HTTPStatus.UNAUTHORIZED
            )
            return
        sid, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self.sessions.put(sid, (time.time() + self.settings.session_ttl_seconds, csrf))
        await self._html(
            send,
            self._shell(csrf),
            headers=[
                (
                    b"set-cookie",
                    f"mip_session={sid}; HttpOnly; SameSite=Strict; Path=/".encode(),
                )
            ],
        )

    async def handle_static_js(self, request: _Request, send: Any) -> None:
        await self._javascript(send, WORKBENCH_JS)

    async def handle_static_css(self, request: _Request, send: Any) -> None:
        await self._css(send, WORKBENCH_CSS)

    async def handle_home(self, request: _Request, send: Any) -> None:
        await self._html(send, self._shell(self._csrf(request)[1], request.query))

    async def handle_rail(self, request: _Request, send: Any) -> None:
        rows, rail_values, next_cursor = self._history_data(request.query)
        fragments = views.rail_fragments(
            status=self.reader.workbench_system_status(),
            rows=rows,
            query=rail_values,
            next_cursor=next_cursor,
            artifact_root=str(Path(self.settings.artifact_root).resolve()),
        )
        await self._json(send, {**fragments, "refreshed_at": time.time()})

    async def handle_history(self, request: _Request, send: Any) -> None:
        await self._html(send, self._history(request.query, self._csrf(request)[1]))

    async def handle_compare(self, request: _Request, send: Any) -> None:
        await self._html(
            send, self._comparison(request.params["comparison_id"], self._csrf(request)[1])
        )

    async def handle_review(self, request: _Request, send: Any) -> None:
        await self._html(send, self._review(self._csrf(request)[1]))

    async def handle_quality(self, request: _Request, send: Any) -> None:
        await self._html(
            send,
            self._quality(self._csrf(request)[1], request.query.get("cohort_id", [None])[0]),
        )

    async def handle_system(self, request: _Request, send: Any) -> None:
        await self._html(send, self._system(self._csrf(request)[1]))

    async def handle_configuration(self, request: _Request, send: Any) -> None:
        await self._html(send, self._configuration(self._csrf(request)[1]))

    async def handle_run_status(self, request: _Request, send: Any) -> None:
        run_id = EvaluationRunId(request.params["run_id"])
        detail = self.reader.run_detail(run_id)
        if detail is None:
            await self._json(send, {"error": "not_found"}, status=HTTPStatus.NOT_FOUND)
            return
        await self._json(
            send,
            {
                "run_id": str(run_id),
                "state": detail.run.state.value,
                "job": detail.job.model_dump(mode="json") if detail.job else None,
                "stages": [row.model_dump(mode="json") for row in detail.stages],
            },
        )

    async def handle_run_artifact_download(self, request: _Request, send: Any) -> None:
        await self._download(send, request.params["run_id"], request.params["artifact_id"])

    async def handle_run_detail(self, request: _Request, send: Any) -> None:
        detail = self.reader.run_detail(EvaluationRunId(request.params["run_id"]))
        csrf = self._csrf(request)[1]
        if detail is None:
            await self._html(
                send,
                views.page(
                    "Run not found",
                    "<main id='main-content'><h1>Run not found</h1></main>",
                    csrf=csrf,
                ),
                status=HTTPStatus.NOT_FOUND,
            )
            return
        await self._html(send, self._result(detail, csrf))

    async def handle_preflight(self, request: _Request, send: Any) -> None:
        self._require_csrf(request.headers, self._csrf(request))
        preflight = self.service.preflight(EvaluationRequest.model_validate(request.payload))
        await self._json(send, preflight.model_dump(mode="json"))

    async def handle_queue(self, request: _Request, send: Any) -> None:
        self._require_csrf(request.headers, self._csrf(request))
        payload = request.payload
        evaluation_request = EvaluationRequest.model_validate(payload["request"])
        run = self.service.queue(evaluation_request, str(payload["preflight_fingerprint"]))
        await self._json(send, {"run_id": str(run)}, status=HTTPStatus.ACCEPTED)

    async def handle_candidate_queue(self, request: _Request, send: Any) -> None:
        """Queue only an evaluation seed durably bound to one canonical effect."""
        self._require_csrf(request.headers, self._csrf(request))
        payload = request.payload
        effect_id = str(payload.get("candidate_effect_id", ""))
        if not effect_id.strip():
            raise ValueError("canonical candidate queue requires candidate_effect_id")
        evaluation_request = EvaluationRequest.model_validate(payload["request"])
        seed = self.reader.seed_revision(evaluation_request.seed_revision_id)
        if seed is None or seed.candidate_effect_id != effect_id:
            raise ValueError(
                "canonical candidate effect must match the immutable evaluation seed binding"
            )
        run = self.service.queue_candidate(
            evaluation_request,
            str(payload["preflight_fingerprint"]),
            effect_id,
        )
        await self._json(send, {"run_id": str(run)}, status=HTTPStatus.ACCEPTED)

    async def handle_subject_create(self, request: _Request, send: Any) -> None:
        self._require_csrf(request.headers, self._csrf(request))
        if self.commands is None:
            raise ValueError("seed editing is not configured")
        subject = self.commands.create_subject(str(request.payload["display_name"]))
        await self._json(send, subject.model_dump(mode="json"), status=HTTPStatus.CREATED)

    async def handle_subject_revision_create(self, request: _Request, send: Any) -> None:
        self._require_csrf(request.headers, self._csrf(request))
        if self.commands is None:
            raise ValueError("seed editing is not configured")
        payload = request.payload
        revision = self.commands.save_revision(
            subject_id=request.params["subject_id"],
            identity=SeedIdentity.model_validate(payload["identity"]),
            assertions=tuple(
                EvaluationAssertion.model_validate(item) for item in payload.get("assertions", [])
            ),
            candidate_effect_id=payload.get("candidate_effect_id"),
        )
        await self._json(send, revision.model_dump(mode="json"), status=HTTPStatus.CREATED)

    async def handle_experiment_create(self, request: _Request, send: Any) -> None:
        self._require_csrf(request.headers, self._csrf(request))
        if self.commands is None:
            raise ValueError("experiment editing is not configured")
        payload = request.payload
        experiment = self.commands.create_experiment(
            subject_id=payload["subject_id"],
            title=str(payload["title"]),
            hypothesis=str(payload.get("hypothesis", "")),
            notes=str(payload.get("notes", "")),
            comparison_controls=tuple(payload.get("comparison_controls", ())),
        )
        await self._json(send, experiment.model_dump(mode="json"), status=HTTPStatus.CREATED)

    async def handle_comparison_create(self, request: _Request, send: Any) -> None:
        self._require_csrf(request.headers, self._csrf(request))
        if self.learning is None:
            raise ValueError("comparison service is not configured")
        payload = request.payload
        comparison = self.learning.compare(
            tuple(EvaluationRunId(item) for item in payload["run_ids"]),
            varied_dimension=str(payload.get("varied_dimension", "profile")),
        )
        await self._json(send, comparison.model_dump(mode="json"), status=HTTPStatus.CREATED)

    async def handle_feedback_create(self, request: _Request, send: Any) -> None:
        self._require_csrf(request.headers, self._csrf(request))
        if self.learning is None:
            raise ValueError("feedback service is not configured")
        payload = request.payload
        feedback = self.learning.append_feedback(
            scope=FeedbackScope(payload["scope"]),
            label=FeedbackLabel(payload["label"]),
            rubric_version=str(payload.get("rubric_version", "phase6-v1")),
            run_id=EvaluationRunId(payload["run_id"]) if payload.get("run_id") else None,
            comparison_id=payload.get("comparison_id"),
            claim_id=payload.get("claim_id"),
            stage=payload.get("stage"),
            response=payload.get("response", {}),
            supersedes=payload.get("supersedes"),
        )
        await self._json(send, feedback.model_dump(mode="json"), status=HTTPStatus.CREATED)

    async def handle_quality_metric_create(self, request: _Request, send: Any) -> None:
        self._require_csrf(request.headers, self._csrf(request))
        if self.learning is None:
            raise ValueError("quality service is not configured")
        metric = self.learning.persist_quality_metric(request.payload["cohort_id"])
        await self._json(send, metric.model_dump(mode="json"), status=HTTPStatus.CREATED)

    async def handle_quality_cohort_create(self, request: _Request, send: Any) -> None:
        self._require_csrf(request.headers, self._csrf(request))
        if self.learning is None:
            raise ValueError("quality service is not configured")
        payload = request.payload
        cohort = self.learning.create_quality_cohort(
            name=str(payload["name"]),
            run_ids=tuple(EvaluationRunId(item) for item in payload["run_ids"]),
            metric_version=str(payload.get("metric_version", "phase6-v1")),
        )
        await self._json(send, cohort.model_dump(mode="json"), status=HTTPStatus.CREATED)

    async def handle_golden_case_create(self, request: _Request, send: Any) -> None:
        self._require_csrf(request.headers, self._csrf(request))
        if self.learning is None:
            raise ValueError("golden case service is not configured")
        payload = request.payload
        expected = payload.get("expected", {})
        if isinstance(expected, str):
            expected = json.loads(expected)
        link = self.learning.link_golden_case(
            seed_revision_id=SeedRevisionId(payload["seed_revision_id"]),
            source_run_id=EvaluationRunId(payload["source_run_id"]),
            expected=expected,
        )
        await self._json(send, link.model_dump(mode="json"), status=HTTPStatus.CREATED)

    async def handle_golden_case_execute(self, request: _Request, send: Any) -> None:
        self._require_csrf(request.headers, self._csrf(request))
        if self.learning is None:
            raise ValueError("golden case service is not configured")
        result = self.learning.execute_golden_case(GoldenCaseId(request.params["case_id"]))
        await self._json(send, {"executed": True, "result": str(result)})

    async def handle_correction_create(self, request: _Request, send: Any) -> None:
        self._require_csrf(request.headers, self._csrf(request))
        if self.learning is None and self.correction_handler is None:
            raise ValueError("correction service is not configured")
        payload = request.payload
        correction = Correction.model_validate(payload["correction"])
        if self.learning is not None:
            link = self.learning.correct_claim(
                source_run_id=EvaluationRunId(payload["run_id"]),
                claim_id=str(payload["claim_id"]),
                correction=correction,
            )
        else:
            assert self.correction_handler is not None
            correction_ref = str(self.correction_handler(correction))
            link = EvaluationCorrectionLink(
                run_id=EvaluationRunId(payload["run_id"]),
                claim_id=str(payload["claim_id"]),
                correction_ref=correction_ref,
            )
            self.reader.link_evaluation_correction(link)
        await self._json(send, link.model_dump(mode="json"), status=HTTPStatus.CREATED)

    async def handle_run_archive(self, request: _Request, send: Any) -> None:
        self._require_csrf(request.headers, self._csrf(request))
        run = EvaluationRunId(request.params["run_id"])
        if self.learning is None:
            raise ValueError("evaluation archive owner is not configured")
        self.learning.archive(run)
        await self._json(send, {"run_id": str(run), "archived": True})

    async def handle_run_cancel(self, request: _Request, send: Any) -> None:
        self._require_csrf(request.headers, self._csrf(request))
        run = EvaluationRunId(request.params["run_id"])
        self.service.cancel(run)
        await self._json(send, {"run_id": str(run), "cancel_requested": True})

    def _session(self, cookie: str) -> tuple[str, str] | None:
        pairs = dict(item.strip().split("=", 1) for item in cookie.split(";") if "=" in item)
        sid = pairs.get("mip_session")
        if not sid:
            return None
        session = self.sessions.get(sid)
        if session is None:
            return None
        expires, csrf = session
        if expires <= time.time():
            self.sessions.pop(sid, None)
            return None
        return sid, csrf

    @staticmethod
    def _require_csrf(headers: dict[str, str], session: tuple[str, str]) -> None:
        supplied = headers.get("x-csrf-token", "")
        if not hmac.compare_digest(supplied, session[1]):
            raise PermissionError("csrf")

    @staticmethod
    def _require_json(headers: dict[str, str]) -> None:
        if headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise ValueError("state-changing JSON routes require application/json")

    _route_template = staticmethod(normalize_route)

    async def _download(self, send: Any, run_id_value: str, artifact_id: str) -> None:
        run_id = EvaluationRunId(run_id_value)
        detail = self.reader.run_detail(run_id)
        artifact = (
            next(
                (row for row in detail.artifacts if row.artifact_id == artifact_id),
                None,
            )
            if detail
            else None
        )
        if artifact is None or not artifact.location:
            await self._html(
                send,
                views.page(
                    "Artifact not found",
                    "<main id='main-content'><h1>Artifact not found</h1></main>",
                ),
                status=HTTPStatus.NOT_FOUND,
            )
            return
        root = Path(self.settings.artifact_root).expanduser().resolve()
        candidate = Path(artifact.location).expanduser().resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file():
            raise ValueError("artifact path is outside the configured local root")
        payload = candidate.read_bytes()
        checksum = hashlib.sha256(payload).hexdigest()
        if artifact.checksum is None or not hmac.compare_digest(checksum, artifact.checksum):
            raise ValueError("artifact checksum does not match immutable lineage")
        auditor = getattr(self.reader, "audit_local_download", None)
        if not callable(auditor):
            raise ValueError("download audit is not configured")
        auditor(run_id, artifact_id)
        await self._respond(
            send,
            status=HTTPStatus.OK,
            body=payload,
            content_type=b"application/octet-stream",
            headers=[
                (b"content-disposition", f'attachment; filename="{Path(candidate).name}"'.encode()),
                (b"x-content-sha256", checksum.encode()),
            ],
        )

    @staticmethod
    async def _respond(
        send: Any,
        *,
        status: HTTPStatus,
        body: bytes,
        content_type: bytes,
        headers: list[tuple[bytes, bytes]] | None = None,
    ) -> None:
        safe_headers = [
            (b"content-type", content_type),
            (b"content-length", str(len(body)).encode()),
            (b"x-content-type-options", b"nosniff"),
            (b"referrer-policy", b"no-referrer"),
            (
                b"content-security-policy",
                b"default-src 'self'; frame-ancestors 'none'; base-uri 'none'",
            ),
            (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
            (b"cache-control", b"no-store"),
            *(headers or []),
        ]
        await send({"type": "http.response.start", "status": int(status), "headers": safe_headers})
        await send({"type": "http.response.body", "body": body})

    async def _html(
        self,
        send: Any,
        body: str,
        *,
        status: HTTPStatus = HTTPStatus.OK,
        headers: list[tuple[bytes, bytes]] | None = None,
    ) -> None:
        await self._respond(
            send,
            status=status,
            body=body.encode(),
            content_type=b"text/html; charset=utf-8",
            headers=headers,
        )

    async def _json(self, send: Any, payload: Any, *, status: HTTPStatus = HTTPStatus.OK) -> None:
        await self._respond(
            send,
            status=status,
            body=json.dumps(payload, default=str).encode(),
            content_type=b"application/json; charset=utf-8",
        )

    async def _javascript(self, send: Any, body: str) -> None:
        await self._respond(
            send,
            status=HTTPStatus.OK,
            body=body.encode(),
            content_type=b"text/javascript; charset=utf-8",
        )

    async def _css(self, send: Any, body: str) -> None:
        await self._respond(
            send, status=HTTPStatus.OK, body=body.encode(), content_type=b"text/css; charset=utf-8"
        )

    async def _redirect(self, send: Any, location: str) -> None:
        await self._respond(
            send,
            status=HTTPStatus.SEE_OTHER,
            body=b"",
            content_type=b"text/plain",
            headers=[(b"location", location.encode())],
        )

    @staticmethod
    def _login_form(error: str = "") -> str:
        return views.login(error)

    def _shell(self, csrf: str, query: dict[str, list[str]] | None = None) -> str:
        inventory = getattr(getattr(self.service, "config", None), "slot_inventory", ())
        rows, values, next_cursor = self._history_data(query or {})
        return views.run_lab(
            inventory=inventory,
            csrf=csrf,
            status=self.reader.workbench_system_status(),
            history_rows=rows,
            history_query=values,
            history_next_cursor=next_cursor,
            artifact_root=str(Path(self.settings.artifact_root).resolve()),
        )

    @staticmethod
    def _result(detail: Any, csrf: str) -> str:
        defaults = {
            "inherited_cost": 0,
            "scores": (),
            "research_claims": (),
            "evidence_records": (),
            "slot_values": (),
            "gate_proofs": (),
            "dossiers": (),
            "feedback": (),
            "corrections": (),
            "render_ids": (),
        }
        if any(not hasattr(detail, name) for name in defaults):
            values = {name: getattr(detail, name, default) for name, default in defaults.items()}
            values.update(
                run=detail.run,
                actual_cost=detail.actual_cost,
                possible_cost=detail.possible_cost,
                stages=detail.stages,
                calls=detail.calls,
                artifacts=detail.artifacts,
            )
            detail = SimpleNamespace(**values)
        if not hasattr(detail.run, "snapshot"):
            detail.run = SimpleNamespace(
                **vars(detail.run),
                snapshot=SimpleNamespace(
                    profile="unavailable",
                    cache_generation="unavailable",
                    config_hash="unavailable",
                    prompt_versions={},
                    score_version="unavailable",
                    code_version="unavailable",
                    schema_version="unavailable",
                ),
            )
        return views.result(detail, csrf=csrf)

    def _history_data(
        self, query: dict[str, list[str]]
    ) -> tuple[list[Any], dict[str, str], str | None]:
        from mip_contracts.enums import EvaluationRunMode, EvaluationRunState, TaskKind
        from mip_contracts.evaluation import EvaluationHistoryFilter
        from mip_contracts.ids import EvaluationRunId, ModelRef, Money

        values = {key: items[0] for key, items in query.items() if items}
        kwargs: dict[str, Any] = {"include_archived": values.get("include_archived") == "true"}
        converters = {
            "run_id": EvaluationRunId,
            "profile": str,
            "actual_model": ModelRef,
            "actual_task": TaskKind,
            "state": EvaluationRunState,
            "mode": EvaluationRunMode,
            "minimum_known_cost": Money,
        }
        aliases = {"model": "actual_model", "task": "actual_task"}
        for source, raw in values.items():
            target = aliases.get(source, source)
            if target in converters and raw:
                kwargs[target] = converters[target](raw)
        filters = EvaluationHistoryFilter(**kwargs)
        cursor = None
        if values.get("cursor"):
            at, run_id = values["cursor"].split("|", 1)
            cursor = (parse_client_datetime(at), EvaluationRunId(run_id))
        rows = self.reader.history(
            limit=self.settings.history_page_size, cursor=cursor, filters=filters
        )
        next_cursor = None
        if len(rows) == self.settings.history_page_size:
            last = rows[-1].run
            next_cursor = f"{last.created_at.isoformat()}|{last.run_id}"
        return rows, values, next_cursor

    def _history(self, query: dict[str, list[str]], csrf: str) -> str:
        rows, values, next_cursor = self._history_data(query)
        return views.history(rows=rows, query=values, csrf=csrf, next_cursor=next_cursor)

    def _comparison(self, comparison_id: str, csrf: str) -> str:
        return views.comparison(self.reader.comparison_detail(comparison_id), csrf=csrf)

    def _review(self, csrf: str) -> str:
        summaries = self.reader.history(limit=50)
        details = tuple(
            detail
            for row in summaries
            if (detail := self.reader.run_detail(row.run.run_id)) is not None
        )
        return views.review(details=details, csrf=csrf)

    def _quality(self, csrf: str, cohort_id: str | None = None) -> str:
        cohorts = self.reader.quality_cohorts()
        selected = self.reader.quality_cohort(cohort_id) if cohort_id else None
        metric = self.reader.latest_quality_metric(selected.cohort_id) if selected else None
        return views.quality(cohorts=cohorts, selected=selected, metric=metric, csrf=csrf)

    def _system(self, csrf: str) -> str:
        return views.system(
            self.reader.workbench_system_status(),
            csrf=csrf,
            artifact_root=str(Path(self.settings.artifact_root).resolve()),
        )

    def _configuration(self, csrf: str) -> str:
        return views.configuration(
            config=getattr(self.service, "config", None),
            latest_runs=self.reader.history(limit=10),
            csrf=csrf,
        )


def create_app(
    *,
    service: Any,
    reader: Any,
    settings: WorkbenchSettings,
    commands: Any | None = None,
    learning: Any | None = None,
    correction_handler: Any | None = None,
    event_logger: Any | None = None,
    store_for_request: Any | None = None,
) -> Any:
    """Return a standards-compatible ASGI callable; no framework/Node build required."""
    return _App(
        service=service,
        reader=reader,
        settings=settings,
        commands=commands,
        learning=learning,
        correction_handler=correction_handler,
        event_logger=event_logger,
        store_for_request=store_for_request,
    )
