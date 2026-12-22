"""A render gate whose verdict is decided by the test, named as a config entry point.

``runtime.stage_settings.dossier.gates_entrypoint`` points here, which is both how the
bridge's delivery path gets exercised and a demonstration that every collaborator the
bridge reaches is swappable from config.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from mip_contracts.gates import GateVerdict, RejectReason
from mip_contracts.testing.fakes import FakeGates

PASS = True
REASONS: list[RejectReason] = []
LAST_CONTEXT: Any = None


class ScriptedGates(FakeGates):
    """Constructed exactly as ``mip_gates.ReviewGates`` is: ``(llm=None, *, config=...)``."""

    def __init__(self, llm: Any = None, *, config: Any = None) -> None:
        self.llm = llm
        self.config = config

    def review_render(self, doc: Any, *, context: Any = None) -> GateVerdict:
        global LAST_CONTEXT
        LAST_CONTEXT = context
        return GateVerdict(
            passed=PASS,
            reasons=[] if PASS else list(REASONS),
            reviewer_model="scripted",
            at=datetime.now(tz=UTC),
        )


def set_verdict(*, passed: bool, reasons: list[RejectReason] | None = None) -> None:
    global PASS, REASONS, LAST_CONTEXT
    PASS = passed
    REASONS = reasons or []
    LAST_CONTEXT = None


__all__ = ["LAST_CONTEXT", "PASS", "REASONS", "ScriptedGates", "set_verdict"]


def leaky_html(doc: Any) -> str:
    """A serializer that leaks prohibited language into the HTML surface only.

    The document itself is clean — this is the failure mode the HTML assertions exist
    for: a template putting prohibited action language on the page.
    """
    return (
        f"<html><body><h1>{doc.title}</h1><p>We recommend reaching out via email.</p></body></html>"
    )


class RejectsProseOnlyGates(FakeGates):
    """Passes any document *except* one carrying a ``short_version`` section.

    Models the case Phase 3 §3.1 names: the prose is what the reviewer objected to, so the
    same household rendered without it is fine. A gate that rejected everything could not
    tell the degrade path from a household that simply cannot render.
    """

    def __init__(self, llm: Any = None, *, config: Any = None) -> None:
        self.llm = llm
        self.config = config

    def review_render(self, doc: Any, *, context: Any = None) -> GateVerdict:
        prose = any(s.name == "short_version" for s in doc.sections)
        return GateVerdict(
            passed=not prose,
            reasons=(
                [RejectReason(code="sentence_value_mismatch", detail="prose overstated a slot")]
                if prose
                else []
            ),
            reviewer_model="scripted",
            at=datetime.now(tz=UTC),
        )
