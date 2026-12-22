from __future__ import annotations

import io
import json
from pathlib import Path

import fixture_store
import pytest

from mip_orchestrator.cli import main

CONFIG = 'runtime:\n  store: "fixture_store:shared_store"\n'


def test_outcomes_command_exposes_empty_current_read_models_without_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    fixture_store.reset()
    (tmp_path / "config.yaml").write_text(CONFIG)
    out = io.StringIO()

    assert main(["--config", "config.yaml", "outcomes"], out=out) == 0
    document = json.loads(out.getvalue())
    assert document["counts"] == {
        "folios": 0,
        "pretour_requests": 0,
        "quarantines": 0,
        "rate_decisions": 0,
        "transitions": 0,
    }
    assert document["rate_decisions"] == document["transitions"] == []
