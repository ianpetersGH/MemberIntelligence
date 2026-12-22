"""Tests for the pure retrieval contact-token redaction primitive."""

from __future__ import annotations

import ast
from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st

from mip_contracts.privacy import find_contact_details, redact_contact_details
from mip_contracts.retrieval import QuarantineRule
from mip_retrieval.redaction import RedactedSpan, RedactionResult, redact_contact_tokens

_SRC = Path(__file__).resolve().parents[1] / "src" / "mip_retrieval"
_MARKER = "[contact detail removed]"
_PHONE = "(555) 123-4567"
_EMAIL = "jane.doe@acme.com"


def test_one_email_is_replaced_and_the_sentence_survives() -> None:
    result = redact_contact_tokens(f"The profile lists {_EMAIL} for press inquiries.")

    assert result.text == f"The profile lists {_MARKER} for press inquiries."
    assert len(result.spans) == 1
    span = result.spans[0]
    assert isinstance(span, RedactedSpan)
    assert span.rule is QuarantineRule.email
    assert (span.start, span.end) == (18, 18 + len(_EMAIL))
    assert _EMAIL not in repr(span)


def test_multiple_and_repeated_values_keep_original_offset_order() -> None:
    text = f"Email {_EMAIL}; call 555-0142; email {_EMAIL} again."

    result = redact_contact_tokens(text)

    assert result.text == f"Email {_MARKER}; call {_MARKER}; email {_MARKER} again."
    assert [(span.start, span.end, span.rule) for span in result.spans] == [
        (6, 6 + len(_EMAIL), QuarantineRule.email),
        (30, 30 + len("555-0142"), QuarantineRule.phone),
        (46, 46 + len(_EMAIL), QuarantineRule.email),
    ]
    assert result.spans[0].digest == result.spans[2].digest
    assert _EMAIL not in repr(result.spans)
    assert "555-0142" not in repr(result.spans)


def test_overlapping_phone_forms_are_collapsed_by_shared_scanner() -> None:
    result = redact_contact_tokens("Call 917-555-0142 now.")

    assert result.text == f"Call {_MARKER} now."
    assert len(result.spans) == 1
    assert result.spans[0].rule is QuarantineRule.phone
    assert result.spans[0].end - result.spans[0].start == len("917-555-0142")


def test_contact_like_text_inside_url_is_excluded_but_same_token_outside_is_redacted() -> None:
    text = "See https://example.test/contact?phone=555-0142 and call 555-0142."

    result = redact_contact_tokens(text)

    assert result.text == f"See https://example.test/contact?phone=555-0142 and call {_MARKER}."
    assert len(result.spans) == 1
    assert find_contact_details(result.text) == []


def test_substring_occurrence_before_the_reported_phone_is_not_redacted() -> None:
    text = "1555-0142; call 555-0142."

    result = redact_contact_tokens(text)

    assert result.text == f"1555-0142; call {_MARKER}."
    assert [(span.start, span.end) for span in result.spans] == [(16, 16 + len("555-0142"))]


def test_adjacent_contacts_use_canonical_detector_offsets() -> None:
    for text in ("555-0142+1 917-555-0142", "abc@xyz.com1abc@xyz.com"):
        result = redact_contact_tokens(text)

        assert result.text == redact_contact_details(text, replacement=_MARKER)
        assert find_contact_details(result.text) == []
        assert len(result.spans) == len(find_contact_details(text))


def test_address_is_admitted_and_a_value_only_contact_becomes_marker() -> None:
    address = "The property is at 742 Evergreen Terrace."
    address_result = redact_contact_tokens(address)
    phone_result = redact_contact_tokens(_PHONE)

    assert address_result == RedactionResult(text=address, spans=())
    assert phone_result.text == _MARKER
    assert phone_result.spans[0].start == 0
    assert phone_result.spans[0].end == len(_PHONE)


@st.composite
def _text_with_a_contact(draw: st.DrawFn) -> str:
    noise = st.characters(blacklist_characters="@0123456789.-+_")
    prefix = draw(st.text(alphabet=noise, max_size=100))
    suffix = draw(st.text(alphabet=noise, max_size=100))
    token = draw(st.sampled_from((_EMAIL, _PHONE, "555-0142")))
    return f"{prefix} {token} {suffix}"


@given(_text_with_a_contact())
def test_redacted_text_contains_no_contact_details_reported_by_the_scanner(text: str) -> None:
    details = find_contact_details(text)
    result = redact_contact_tokens(text)

    assert details
    assert find_contact_details(result.text) == []
    assert len(result.spans) == len(details)


def test_redaction_module_performs_no_io() -> None:
    """The primitive imports only pure helpers and cannot persist or call a network."""

    tree = ast.parse((_SRC / "redaction.py").read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imported.add(node.module.split(".")[0])
    assert imported <= {"__future__", "dataclasses", "hashlib", "mip_contracts"}
    forbidden_call_names = {"open", "socket", "getenv", "environ", "urlopen"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in forbidden_call_names, node.func.id
