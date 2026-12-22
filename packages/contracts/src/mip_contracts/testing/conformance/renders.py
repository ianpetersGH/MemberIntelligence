# ruff: noqa: F401, F403, F405, F811
"""Renders conformance checks for the split store surface."""

from __future__ import annotations

from ._shared import *  # noqa: F401,F403
from ._shared import _fact_by_id, _seeded


def check_render_state_machine(factory: StoreFactory) -> None:
    """Nothing ships from draft; nothing surfaces without ``review_passed`` (Tech §6)."""
    store, household = _seeded(factory)
    render_id = store.create_draft(RenderDoc(kind=RenderKind.dossier, household=household))
    with raises(IllegalRenderTransition):
        store.transition(render_id, RenderStatus.delivered, by="delivery")
    store.transition(render_id, RenderStatus.review_pending, by="assembler")
    store.transition(render_id, RenderStatus.review_passed, by="gates")
    store.transition(render_id, RenderStatus.delivered, by="delivery")
    assert store.render_status(render_id) is RenderStatus.delivered


__all__ = ["check_render_state_machine"]
