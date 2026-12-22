"""An LLM service named as a config entry point, for the ``--full`` path.

``mip rereview --full`` re-runs the adversarial reviewer, which means it needs a build that
*has* one. Rather than reach a provider, the test config points ``runtime.llm`` here — the
same edit an operator makes to point at a different gateway, which is the whole reason the
services are named rather than imported.
"""

from __future__ import annotations

from typing import Any

from mip_contracts.enums import TaskKind
from mip_contracts.testing import FakeLLMService

#: A clean adversarial review: no findings, so the verdict derives to a pass. Scripted
#: explicitly because ``FakeLLMService``'s default for a ``research_r*`` task is a producer
#: payload, and ``research_review`` is not a producer task.
CLEAN_REVIEW: dict[str, Any] = {"findings": [], "grounding_ok": True, "tone_ok": True}

#: Grounded short-version prose plus a clean render review — the two calls a prose-bearing
#: dossier makes. The slot is the one the seed file confirms, so the sentence is backed by a
#: resolved slot on this household and survives the grounding walk (F7.6).
PROSE_SLOT = "second_home_owner"
PROSE_SENTENCE = "The household holds a confirmed second home in the region."
GROUNDED_PROSE: dict[str, Any] = {
    "sentences": [{"text": PROSE_SENTENCE, "slot_names": [PROSE_SLOT]}]
}
CLEAN_RENDER_REVIEW: dict[str, Any] = {
    "passed": True,
    "grounding_ok": True,
    "identity_discipline_ok": True,
    "tone_ok": True,
    "unknowns_complete": True,
    "reasons": [],
    "notes": "",
}

_SERVICE: FakeLLMService | None = None


def build_config(block: dict[str, Any]) -> dict[str, Any]:
    """A pass-through where production validates a routing table."""
    return block


def service(config: Any, call_log: Any = None) -> FakeLLMService:
    global _SERVICE
    _SERVICE = FakeLLMService(
        responses={
            TaskKind.research_review: CLEAN_REVIEW,
            TaskKind.dossier_prose: GROUNDED_PROSE,
            TaskKind.render_review: CLEAN_RENDER_REVIEW,
        }
    )
    return _SERVICE


def last() -> FakeLLMService | None:
    return _SERVICE


def reset() -> None:
    global _SERVICE
    _SERVICE = None


__all__ = ["PROSE_SENTENCE", "build_config", "last", "reset", "service"]
