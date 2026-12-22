from __future__ import annotations

import pytest

from mip_gates import assert_html_render_compliance


@pytest.mark.parametrize(
    ("html", "code"),
    [
        (
            "<p>We recommend reaching out via email.</p>",
            "render_contains_recommended_action",
        ),
    ],
)
def test_html_render_scanner_complements_the_render_registry(html: str, code: str) -> None:
    assert code in {reason.code for reason in assert_html_render_compliance(html)}
