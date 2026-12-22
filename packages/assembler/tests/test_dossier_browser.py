"""Real-Chromium dossier and accessibility acceptance for issue #519 S6."""

from __future__ import annotations

import json
import sys
from io import BytesIO
from pathlib import Path

import pytest
from playwright.sync_api import Page, sync_playwright
from pypdf import PdfReader
from test_issue_400_hybrid_layouts import _quiet_second_profile_doc, _rich_single_profile_doc
from test_issue_519_render import _overflow_rich_doc

from mip_assembler import render_html, render_pdf
from mip_contracts.render import (
    FACTUAL_FALLBACK_NOTICE,
    RenderAssessment,
    ReviewStatus,
)

pytestmark = pytest.mark.browser

FIXTURES = Path(__file__).with_name("fixtures")
PRINT_VIEWPORT = {"width": 794, "height": 1123}
STORE_TESTS = Path(__file__).parents[2] / "store/tests"
sys.path.insert(0, str(STORE_TESTS))
from test_workbench_browser import _accessibility_issues  # noqa: E402


def _assessment(name: str = "assessment_rich.json") -> RenderAssessment:
    return RenderAssessment.model_validate(json.loads((FIXTURES / name).read_text()))


def _missing_behaviour_assessment() -> RenderAssessment:
    payload = _assessment().model_dump(mode="json")
    for dimension in payload["dimensions"]:
        if dimension["dimension"] in {"engagement", "use_case_fit"}:
            dimension.update(
                state="unavailable",
                value=None,
                confidence=0.0,
                unavailable_reason="Club systems not connected.",
                statement="This input is unavailable.",
            )
    payload["unavailable_share"] = 2 / 6
    return RenderAssessment.model_validate(payload)


def _thin_assessment() -> RenderAssessment:
    payload = _assessment("assessment_unknown.json").model_dump(mode="json")
    payload.update(
        opportunity_point=48.0,
        ranking_opportunity_point=None,
        confidence=0.2,
        completeness=1 / 6,
        unavailable_share=1 / 6,
        assessment_state="partial",
        lane="thin_evidence",
    )
    payload["dimensions"][0].update(
        state="observed",
        value=0.55,
        confidence=0.6,
        statement="One recorded capacity observation is available.",
    )
    payload["dimensions"][1].update(
        state="unavailable",
        value=None,
        confidence=0.0,
        unavailable_reason="Club systems not connected.",
        statement="Current engagement is unavailable.",
    )
    return RenderAssessment.model_validate(payload)


def _browser_cases():
    thin_base = _rich_single_profile_doc()
    thin = thin_base.model_copy(
        update={
            "assessment": _thin_assessment(),
            "sections": [thin_base.sections[index] for index in (0, 2, 3)],
        }
    )
    rich = _overflow_rich_doc(rows=9).model_copy(update={"assessment": _assessment()})
    co_primary = _quiet_second_profile_doc().model_copy(update={"assessment": _assessment()})
    missing = _rich_single_profile_doc().model_copy(
        update={"assessment": _missing_behaviour_assessment()}
    )
    factual = _rich_single_profile_doc().model_copy(
        update={
            "assessment": _assessment(),
            "review_status": ReviewStatus(
                state="factual_fallback",
                notice=FACTUAL_FALLBACK_NOTICE,
                reviewer_class="deterministic",
            ),
            "sections": [
                section
                for section in _rich_single_profile_doc().sections
                if section.name != "short_version"
            ],
        }
    )
    return {
        "thin_household": thin,
        "rich_household": rich,
        "co_primary_household": co_primary,
        "missing_behaviour_household": missing,
        "factual_fallback_household": factual,
    }


def _load_dossier(page: Page, rendered: str) -> None:
    page.emulate_media(media="print")
    page.set_content(rendered, wait_until="load")


def test_five_dossier_cases_have_zero_accessibility_issues_and_six_labelled_meters() -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport=PRINT_VIEWPORT)
        for name, doc in _browser_cases().items():
            _load_dossier(page, render_html(doc))
            assert _accessibility_issues(page) == [], name
            meters = page.locator(".dim-row .meter[aria-label]")
            assert meters.count() == 6, name
            assert all(meters.nth(index).get_attribute("aria-label") for index in range(6))
            pdf_pages = len(PdfReader(BytesIO(render_pdf(doc))).pages)
            assert pdf_pages == (1 if name == "thin_household" else 2), name
        browser.close()


def test_five_dossier_cases_have_no_print_overflow_or_external_asset_request() -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport=PRINT_VIEWPORT)
        external_requests: list[str] = []
        page.on("request", lambda request: external_requests.append(request.url))
        for name, doc in _browser_cases().items():
            external_requests.clear()
            _load_dossier(page, render_html(doc))
            assert page.evaluate(
                "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
            ), name
            assert external_requests == [], (name, external_requests)
        browser.close()
