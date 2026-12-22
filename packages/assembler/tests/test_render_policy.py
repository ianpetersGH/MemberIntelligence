"""Render-policy handoff tests for the typed contact evidence path."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from fixtures.contact_fields import CONTACT_FIELDS, effective_contact_fields_from_fixture

from mip_assembler import check_render, render_markdown
from mip_contracts.contact import DEFAULT_CLIENT_POLICY, ContactRenderPolicy
from mip_contracts.enums import RenderKind
from mip_contracts.render import RenderDoc, RenderLine, RenderSection


def _doc() -> RenderDoc:
    return RenderDoc(
        kind=RenderKind.dossier,
        household=CONTACT_FIELDS[0].household_id,
        title="Contact policy fixture",
        sections=[
            RenderSection(
                name="evidence:capacity",
                rows=[
                    RenderLine(
                        slot="capacity_band",
                        state_glyph="✓",
                        text="CONFIRMED · Reachable on 202-555-0142 per the firm directory.",
                        source_url="https://example.org/claim-phone",
                        source_date="2026-08-31",
                        provenance="research",
                    )
                ],
            )
        ],
    )


def test_contact_fixture_set_is_typed_and_attributed() -> None:
    assert [field.kind.value for field in CONTACT_FIELDS] == ["phone", "email", "email", "phone"]
    assert CONTACT_FIELDS[0].value_norm == "+12025550142"
    assert CONTACT_FIELDS[1].attribution.value == "primary_person"
    assert CONTACT_FIELDS[-1].attribution.value == "spouse"
    assert str(CONTACT_FIELDS[-1].person_id) == "person-render-spouse"

    effective = effective_contact_fields_from_fixture()
    assert {field.value for field in effective} == {"new@example.org"}
    assert all(field.source_ref != "claim-email-old" for field in effective)


@pytest.mark.parametrize(
    ("policy", "expected_passed", "expected_trace"),
    [
        (ContactRenderPolicy.redact, False, "untraceable"),
        (DEFAULT_CLIENT_POLICY, False, "claim"),
        (ContactRenderPolicy.verbatim, True, "claim"),
    ],
)
def test_check_render_contact_policy_controls_scan_and_trace(
    policy: ContactRenderPolicy,
    expected_passed: bool,
    expected_trace: str,
) -> None:
    doc = _doc()
    md = "✓ CONFIRMED · Reachable on 202-555-0142 per the firm directory."
    from mip_contracts.domain import HouseholdSnapshot, Slot
    from mip_contracts.enums import SignalFamily, SlotState

    snapshot = HouseholdSnapshot(
        household_id=doc.household,
        label="Contact policy fixture",
        slots=[
            Slot(
                household_id=doc.household,
                slot_name="capacity_band",
                family=SignalFamily.capacity,
                state=SlotState.CONFIRMED,
            )
        ],
    )
    check = check_render(doc, md, snapshot, contact_policy=policy)
    assert check.passed is expected_passed
    assert check.traces[0].kind == expected_trace
    assert any(reason.code == "contact_detail_present" for reason in check.reasons) is (
        policy is not ContactRenderPolicy.verbatim
    )


def test_check_render_default_policy_rejects_contact_outside_labelled_block() -> None:
    doc = _doc()
    md = "✓ CONFIRMED · Reachable on 202-555-0142 per the firm directory."
    from mip_contracts.domain import HouseholdSnapshot, Slot
    from mip_contracts.enums import SignalFamily, SlotState

    snapshot = HouseholdSnapshot(
        household_id=doc.household,
        label="Contact policy fixture",
        slots=[
            Slot(
                household_id=doc.household,
                slot_name="capacity_band",
                family=SignalFamily.capacity,
                state=SlotState.CONFIRMED,
            )
        ],
    )
    check = check_render(doc, md, snapshot)
    assert not check.passed
    assert any(reason.code == "contact_detail_present" for reason in check.reasons)


@pytest.mark.parametrize("policy", [ContactRenderPolicy.redact, DEFAULT_CLIENT_POLICY])
def test_current_redacted_renderer_output_remains_traceable(
    policy: ContactRenderPolicy,
) -> None:
    doc = _doc()
    md = render_markdown(doc)
    from mip_contracts.domain import HouseholdSnapshot, Slot
    from mip_contracts.enums import SignalFamily, SlotState

    snapshot = HouseholdSnapshot(
        household_id=doc.household,
        label="Contact policy fixture",
        slots=[
            Slot(
                household_id=doc.household,
                slot_name="capacity_band",
                family=SignalFamily.capacity,
                state=SlotState.CONFIRMED,
            )
        ],
    )
    check = check_render(doc, md, snapshot, contact_policy=policy)
    assert check.passed
    assert any(trace.kind == "claim" for trace in check.traces)


@pytest.mark.parametrize(
    "addition", ["\n\nCall 212-555-0188 for details.", " 212-555-0188", " jane@example.net"]
)
def test_default_policy_rejects_an_unattributed_contact_line(addition: str) -> None:
    doc = _doc()
    md = "✓ CONFIRMED · Reachable on 202-555-0142 per the firm directory." + addition
    from mip_contracts.domain import HouseholdSnapshot, Slot
    from mip_contracts.enums import SignalFamily, SlotState

    snapshot = HouseholdSnapshot(
        household_id=doc.household,
        label="Contact policy fixture",
        slots=[
            Slot(
                household_id=doc.household,
                slot_name="capacity_band",
                family=SignalFamily.capacity,
                state=SlotState.CONFIRMED,
            )
        ],
    )
    check = check_render(doc, md, snapshot)
    assert not check.passed
    assert any(trace.kind == "untraceable" for trace in check.traces)


def test_check_render_is_the_only_assembler_caller_of_contact_scan() -> None:
    root = Path(__file__).parents[1] / "src" / "mip_assembler"
    callers: list[tuple[str, str]] = []

    class CallVisitor(ast.NodeVisitor):
        def __init__(self, path: Path) -> None:
            self.path = path
            self.function_stack: list[str] = []

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.function_stack.append(node.name)
            self.generic_visit(node)
            self.function_stack.pop()

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self.function_stack.append(node.name)
            self.generic_visit(node)
            self.function_stack.pop()

        def visit_Call(self, node: ast.Call) -> None:
            if (
                isinstance(node.func, ast.Name)
                and node.func.id == "find_contact_details"
                and self.function_stack
            ):
                callers.extend([(str(self.path), self.function_stack[-1])])
            self.generic_visit(node)

    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text())
        CallVisitor(path).visit(tree)
    assert callers == [(str(root / "grounding.py"), "check_render")]
