"""Phase 4.6 outcomes at the operator and production-composition boundaries."""

from __future__ import annotations

import io
from datetime import UTC, datetime
from pathlib import Path

import fixture_gates
import fixture_store
import pytest

from mip_contracts.enums import Disposition, RenderKind, RenderStatus
from mip_contracts.gates import RejectReason
from mip_contracts.render import RenderDoc
from mip_orchestrator.cli import main

CONFIG = """
runtime:
  store: "fixture_store:shared_store"
  stage_settings:
    dossier:
      gates_entrypoint: "fixture_gates:ScriptedGates"
"""


@pytest.fixture(autouse=True)
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    fixture_store.reset()
    fixture_gates.set_verdict(passed=True)
    (tmp_path / "config.yaml").write_text(CONFIG)
    yield
    fixture_gates.set_verdict(passed=True)


def _run(*args: str) -> tuple[int, str]:
    out = io.StringIO()
    code = main(["--config", "config.yaml", *args], out=out)
    return code, out.getvalue()


def _delivered_digest() -> str:
    store = fixture_store.shared_store()
    render_id = store.create_draft(RenderDoc(kind=RenderKind.digest))
    store.transition(render_id, RenderStatus.review_pending, "assembler")
    store.transition(render_id, RenderStatus.review_passed, "gates")
    store.transition(render_id, RenderStatus.delivered, "delivery")
    return str(render_id)


def test_mip_correct_reaches_the_outcomes_service_and_render_state_machine() -> None:
    render_id = _delivered_digest()
    code, output = _run(
        "correct",
        render_id,
        "--disposition",
        Disposition.actioned.value,
        "--note",
        "weekly review",
    )

    assert code == 0, output
    store = fixture_store.shared_store()
    assert store.render_status(render_id) is RenderStatus.actioned
    [logged] = store.outreach_for(render_id)
    assert logged.note == "weekly review"
    assert f"actioned  {render_id}" in output


def test_mip_rejections_reports_the_reason_persisted_by_the_outer_render_bridge() -> None:
    fixture_gates.set_verdict(
        passed=False,
        reasons=[RejectReason(code="sentence_ungrounded", detail="scripted bridge rejection")],
    )
    digest_code, digest_output = _run("digest")
    assert digest_code == 1, digest_output
    store = fixture_store.shared_store()
    [render_id] = list(store.renders)

    report_code, report = _run("rejections", "--since", datetime.now(tz=UTC).date().isoformat())
    assert report_code == 0, report
    assert "sentence_ungrounded  1" in report
    assert f"render:{render_id}" in report
