from __future__ import annotations

import argparse
import io
import json

from mip_orchestrator.cli.identity_linking import cmd_identity_link


def test_identity_link_synthetic_cli_is_offline_and_labels_fixture_limits(monkeypatch) -> None:
    def forbidden_network(*args, **kwargs):
        del args, kwargs
        raise AssertionError("identity-link synthetic CLI attempted network access")

    monkeypatch.setattr("socket.create_connection", forbidden_network)
    output = io.StringIO()
    result = cmd_identity_link(
        argparse.Namespace(link_action="synthetic", page_size=3, candidate_limit=8), output
    )
    document = json.loads(output.getvalue())
    assert result == 0
    assert document["fixture_only"] is True
    assert document["receipt"]["processed_count"] == 9
    assert document["receipt"]["linked_count"] == 1
    assert document["receipt"]["held_count"] == 8
    assert "same-name-catchment" in document["scenarios"]
