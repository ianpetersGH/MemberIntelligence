"""Durable recorded LLM for the two-process ``mip bench`` audit.

Loaded only by a test config through the same runtime entry-point seam as a live LLM.  The
research adapter and gate remain the production implementations.
"""

from __future__ import annotations

from typing import Any

from mip_contracts.enums import TaskKind
from mip_contracts.testing import FakeLLMService

_REVIEW_PASS = {
    "findings": [],
    "grounding_ok": True,
    "identity_discipline_ok": True,
    "tone_ok": True,
    "unknowns_complete": True,
    "notes": "recorded two-process bench pass",
}


class DurableRecordedLLM(FakeLLMService):
    """Golden responses whose synthetic calls use the normal durable call-log sink."""

    def __init__(self, config: Any, call_log: Any = None) -> None:
        super().__init__(
            responses={TaskKind.research_review: _REVIEW_PASS},
            model=config.chain_for(TaskKind.research_r2)[0],
            reviewer_model=config.chain_for(TaskKind.research_review)[0],
        )
        self._durable_sink = call_log

    def complete(self, *args: Any, **kwargs: Any) -> Any:
        before = len(self._log)
        try:
            return super().complete(*args, **kwargs)
        finally:
            if self._durable_sink is not None:
                for entry in self._log[before:]:
                    self._durable_sink.record_call(entry)


def recorded_llm(config: Any, *, call_log: Any = None) -> DurableRecordedLLM:
    return DurableRecordedLLM(config, call_log=call_log)
