"""Shared synchronous capture, clock, and absolute-deadline policy for providers."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from mip_contracts.retrieval import (
    RawArtifactPayload,
    RetrievalPreDispatchFailure,
    RetrievalRequest,
    RetrievalTimeout,
    effective_deadline,
)

RawCapturePort = Callable[[RawArtifactPayload], None]


class Clock(Protocol):
    """Timezone-aware wall clock used for one immutable operation deadline."""

    def now(self) -> datetime: ...


class Sleeper(Protocol):
    """Sleep port used by bounded retry and polling backoff."""

    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(tz=UTC)


class SystemSleeper:
    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


@dataclass(frozen=True)
class AbsoluteDeadline:
    """A deadline computed once, never extended by polling or a retry."""

    expires_at: datetime | None
    clock: Clock

    @classmethod
    def for_request(
        cls,
        request: RetrievalRequest,
        *,
        clock: Clock,
        fallback_seconds: float | None = None,
    ) -> AbsoluteDeadline:
        started_at = clock.now()
        expires_at = effective_deadline(request, now=started_at)
        if expires_at is None and fallback_seconds is not None:
            expires_at = started_at + timedelta(seconds=fallback_seconds)
        return cls(expires_at=expires_at, clock=clock)

    def remaining_seconds(self) -> float | None:
        if self.expires_at is None:
            return None
        return (self.expires_at - self.clock.now()).total_seconds()

    def require_pre_dispatch(self, provider: str) -> float | None:
        remaining = self.remaining_seconds()
        if remaining is not None and remaining <= 0:
            raise RetrievalPreDispatchFailure(provider, "deadline exhausted before dispatch")
        return remaining

    def require_known_run(self, provider: str, run_id: str) -> float | None:
        remaining = self.remaining_seconds()
        if remaining is not None and remaining <= 0:
            raise RetrievalTimeout(
                provider,
                "absolute deadline exhausted after task creation",
                provider_run_id=run_id,
            )
        return remaining

    def sleep_before_pre_dispatch_retry(
        self,
        *,
        provider: str,
        sleeper: Sleeper,
        requested_seconds: float,
    ) -> None:
        remaining = self.require_pre_dispatch(provider)
        if remaining is None:
            raise RetrievalPreDispatchFailure(
                provider, "safe retry requires an original absolute deadline"
            )
        delay = min(requested_seconds, remaining)
        if delay <= 0:
            self.require_pre_dispatch(provider)
        sleeper.sleep(delay)
        self.require_pre_dispatch(provider)

    def sleep_for_known_run(
        self,
        *,
        provider: str,
        run_id: str,
        sleeper: Sleeper,
        requested_seconds: float,
    ) -> None:
        remaining = self.require_known_run(provider, run_id)
        assert remaining is not None  # Task always supplies a fallback deadline.
        delay = min(requested_seconds, remaining)
        if delay <= 0:
            self.require_known_run(provider, run_id)
        sleeper.sleep(delay)
        self.require_known_run(provider, run_id)


def retry_backoff(base_seconds: float, retry_number: int) -> float:
    """Exponential retry delay; ``retry_number`` is one-based."""

    return base_seconds * (2 ** (retry_number - 1))


def retryable_get_status(status_code: int) -> bool:
    """Known transient HTTP outcomes for idempotent status/result GETs."""

    return status_code in {408, 425, 429} or 500 <= status_code <= 599


__all__ = [
    "AbsoluteDeadline",
    "Clock",
    "RawCapturePort",
    "Sleeper",
    "SystemClock",
    "SystemSleeper",
    "retry_backoff",
    "retryable_get_status",
]
