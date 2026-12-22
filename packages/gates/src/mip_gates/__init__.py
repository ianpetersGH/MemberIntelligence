"""``gates`` — the review gates and the assertion library (Architecture B.12).

**MVP step 4 depth: REAL (research) / THIN (render).**

The component renders pass-or-reject verdicts on research runs (before any claim resolves a
slot) and on assembled renders (before anything surfaces), from a **single assertion
library shared verbatim with the pre-production bench** — Functional §8's "the bench
assertions become the production gate rather than being written twice", made literal by
import rather than by discipline (Architecture E.6).

Layout::

    assertions   the library: one pure named function per hard reject (C.7 convention)
    text         the scanners and lexicons the assertions are built on — the tunable half
    rubric       the adversarial reviewer's payload, rubric and typed response
    review       ReviewGates (the C.7 protocol) + verdict persistence
    bench        the harness: the same assertions over raw `12` §4 output

What this component does **not** own: reviewer model selection (config, asserted by ``llm``
at load, F8.2b); and what happens after a verdict — ``research`` quarantines,
``assembler`` and ``delivery`` obey the render state machine through ``store``.

Two rails worth naming at the top of the module, because they are the ones a future edit
is most likely to erode:

* **Domain-based source rejection is retired.** The legacy reason code remains readable
  for historical verdicts, but current code and adversarial-review paths cannot emit it
  (#465). Hostnames remain provenance only.
* **An unreachable research reviewer holds the run.** Render outages walk the configured
  route, then retain a restricted source-backed factual projection or hold. Persisted
  depth distinguishes this from a full model review (X27).
"""

from __future__ import annotations

from mip_contracts.gates import GATE_REJECT_CODES
from mip_contracts.schemas import RESEARCH_REVIEWER_HARD_REJECTS

from . import acceptance, assertions, bench, rubric, text
from .acceptance import (
    REVIEW_ACCEPTANCE_SUITE_VERSION,
    ReviewAcceptanceCase,
    ReviewAcceptanceCaseResult,
    ReviewAcceptanceClass,
    ReviewAcceptanceResult,
    load_review_acceptance_cases,
    run_review_acceptance,
)
from .assertions import (
    ALERT_RENDER_ASSERTIONS,
    ASSERTIONS_BY_CODE,
    DEFAULT_BLOCKLIST,
    NARRATIVE_BACKING_FIELDS,
    RENDER_ASSERTIONS,
    RENDER_TEXT_ASSERTIONS,
    RESEARCH_CLAIM_ASSERTIONS,
    RESEARCH_RUN_ASSERTIONS,
    RenderContext,
    assert_html_render_compliance,
    check_alert_render,
    check_render,
    check_research_run,
)
from .bench import (
    AMBIGUOUS_FACT_ERROR,
    AmbiguousRosterFactError,
    BenchCase,
    BenchReport,
    BenchResult,
    CitationSample,
    LiveBenchReport,
    LiveBenchResult,
    assert_research_payload,
    run_bench,
    run_live_bench,
)
from .fallback import build_factual_fallback, classify_failure
from .integrity_floor import ExecutableIntegrityFloorRunner
from .replay import (
    CORPUS_FIELDS,
    CorpusEntry,
    CorpusFormatError,
    CorpusReplayReport,
    CorpusScan,
    format_replay_report,
    load_corpus,
    replay_corpus,
    scan_corpus_entry,
)
from .review import (
    ResearchReviewOutcome,
    ReviewGates,
    persist_render_verdict,
    persist_research_verdict,
    review_status_for,
)
from .rubric import RESEARCH_REVIEW_RUBRIC, ResearchReviewRequest, ResearchReviewResponse

#: The reject codes this component implements, one pure named function each. Data, so the
#: bench and CI can enumerate them without importing an implementation.
REQUIRED_ASSERTIONS: tuple[str, ...] = tuple(
    code for code in GATE_REJECT_CODES if code != "gate_not_implemented"
)

__all__ = [
    "build_factual_fallback",
    "classify_failure",
    "ASSERTIONS_BY_CODE",
    "AMBIGUOUS_FACT_ERROR",
    "ALERT_RENDER_ASSERTIONS",
    "AmbiguousRosterFactError",
    "DEFAULT_BLOCKLIST",
    "ExecutableIntegrityFloorRunner",
    "NARRATIVE_BACKING_FIELDS",
    "RENDER_ASSERTIONS",
    "RENDER_TEXT_ASSERTIONS",
    "REQUIRED_ASSERTIONS",
    "RESEARCH_CLAIM_ASSERTIONS",
    "RESEARCH_REVIEWER_HARD_REJECTS",
    "RESEARCH_REVIEW_RUBRIC",
    "RESEARCH_RUN_ASSERTIONS",
    "BenchCase",
    "BenchReport",
    "BenchResult",
    "CitationSample",
    "CORPUS_FIELDS",
    "CorpusEntry",
    "CorpusFormatError",
    "CorpusReplayReport",
    "CorpusScan",
    "LiveBenchReport",
    "LiveBenchResult",
    "RenderContext",
    "ResearchReviewOutcome",
    "ResearchReviewRequest",
    "ResearchReviewResponse",
    "ReviewGates",
    "REVIEW_ACCEPTANCE_SUITE_VERSION",
    "ReviewAcceptanceCase",
    "ReviewAcceptanceCaseResult",
    "ReviewAcceptanceClass",
    "ReviewAcceptanceResult",
    "acceptance",
    "assert_html_render_compliance",
    "check_alert_render",
    "assert_research_payload",
    "assertions",
    "bench",
    "check_render",
    "check_research_run",
    "format_replay_report",
    "load_review_acceptance_cases",
    "load_corpus",
    "persist_render_verdict",
    "persist_research_verdict",
    "review_status_for",
    "rubric",
    "run_bench",
    "run_live_bench",
    "run_review_acceptance",
    "replay_corpus",
    "scan_corpus_entry",
    "text",
]
