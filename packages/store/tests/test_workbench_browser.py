"""Real Chromium checks against the documented localhost server and worker commands."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import pytest
from playwright.sync_api import Page, sync_playwright
from test_evaluation_modes import _scenario

from mip_contracts.enums import EvaluationRunMode
from mip_store import PostgresStore

pytestmark = pytest.mark.browser


def _config(path: Path, artifact_root: Path) -> None:
    path.write_text(
        f"""
workbench:
  artifact_root: "{artifact_root}"
  lease_seconds: 5
  heartbeat_seconds: 1
ladder:
  - name: assemble
    stage_fn_entrypoint: mip_orchestrator.stages:assemble
    semantics: route
llm_profiles:
  default: low
  profiles:
    low: &profile
      routing:
        entries:
          - task: research_r2
            chain: [test/low]
    mid: *profile
    high: *profile
""".strip(),
        encoding="utf-8",
    )


@contextmanager
def _server(dsn: str, tmp_path: Path):
    config = tmp_path / "browser-config.yaml"
    _config(config, tmp_path)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    environment = {
        **os.environ,
        "MIP_PG_DSN": dsn,
        "MIP_WORKBENCH_TOKEN": "browser-token",
        "MIP_CONFIG_PATH": str(config),
    }
    process = subprocess.Popen(
        [
            str(Path(sys.executable).with_name("mip-workbench")),
            "--factory",
            "mip_orchestrator.evaluation_runtime:build_workbench_application",
            "--port",
            str(port),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=environment,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(120):
            try:
                urllib.request.urlopen(f"{base}/login", timeout=0.2).read()
                break
            except Exception:
                if process.poll() is not None:
                    raise AssertionError(process.communicate())
                time.sleep(0.05)
        else:
            raise AssertionError("documented workbench server did not bind localhost")
        yield base, environment, config
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()


def _login(page: Page, base: str) -> None:
    page.goto(f"{base}/login")
    page.get_by_label("Local token").fill("browser-token")
    page.get_by_role("button", name="Sign in").press("Enter")
    page.get_by_role("heading", name="Run Lab").wait_for()


def _accessibility_issues(page: Page) -> list[str]:
    """Small deterministic WCAG/ARIA checker run inside real Chromium in CI."""
    return page.evaluate(
        """() => {
          const issues=[];
          if(document.documentElement.lang!=='en')issues.push('document language');
          if(document.querySelectorAll('main').length!==1)issues.push('one main landmark');
          if(document.querySelectorAll('h1').length!==1)issues.push('one h1');
          const ids=[...document.querySelectorAll('[id]')].map(n=>n.id);
          if(new Set(ids).size!==ids.length)issues.push('duplicate ids');
          for(const field of document.querySelectorAll('input:not([type=hidden]),select,textarea')){
            if(field.disabled)continue;
            if(!field.labels?.length && !field.getAttribute('aria-label') && !field.getAttribute('aria-labelledby'))
              issues.push(`unlabelled ${field.name||field.id}`);
          }
          for(const button of document.querySelectorAll('button,a')){
            if(!button.textContent.trim() && !button.getAttribute('aria-label'))issues.push('unnamed control');
          }
          if(document.querySelector('[tabindex]:not([tabindex="-1"]):not([tabindex="0"])'))issues.push('positive tabindex');
          return issues;
        }"""
    )


def test_http_request_returns_after_durable_queueing_and_progress_survives_browser_restart(
    pg_store: PostgresStore,
    dsn: str,
    tmp_path: Path,
) -> None:
    with _server(dsn, tmp_path) as (base, environment, config):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context()
            page = context.new_page()
            _login(page, base)
            page.get_by_label("Display name").fill("Browser durable subject")
            page.get_by_role("button", name="Save subject").click()
            page.locator("#subject-result").filter(has_text="Subject saved:").wait_for()
            page.get_by_label("Name", exact=True).fill("Casey Browser")
            page.get_by_label("Municipality or region").fill("Alderbrook")
            page.get_by_label("Age band").fill("adult")
            page.get_by_role("button", name="Save revision").click()
            page.locator("#revision-result").filter(has_text="Revision 1 saved:").wait_for()
            page.get_by_role("button", name="Build exact preflight").click()
            page.locator("#preflight-detail").wait_for(state="visible")
            assert "outbound_payload" in page.locator("#preflight-detail").inner_text()
            started = time.monotonic()
            page.get_by_role("button", name="Queue durable run").click()
            page.wait_for_url(f"{base}/runs/*")
            assert time.monotonic() - started < 3
            run_url = page.url
            assert "Queued" in page.locator("body").inner_text()
            worker = subprocess.run(
                [
                    str(Path(sys.executable).with_name("mip")),
                    "--config",
                    str(config),
                    "evaluation-worker",
                    "--once",
                ],
                env=environment,
                text=True,
                capture_output=True,
                timeout=30,
                check=False,
            )
            assert worker.returncode == 0, worker.stdout + worker.stderr
            page.close()
            reopened = context.new_page()
            reopened.goto(run_url)
            reopened.get_by_text("Completed", exact=True).wait_for()
            assert (
                "All planned work reached a terminal result"
                in reopened.locator("body").inner_text()
            )
            assert _accessibility_issues(reopened) == []
            browser.close()


def test_core_run_lab_workflow_is_keyboard_operable_and_has_programmatic_labels_and_status(
    pg_store: PostgresStore,
    dsn: str,
    tmp_path: Path,
) -> None:
    with _server(dsn, tmp_path) as (base, _environment, _config_path):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(f"{base}/login")
            page.get_by_label("Local token").focus()
            page.keyboard.type("browser-token")
            page.keyboard.press("Enter")
            page.get_by_role("heading", name="Run Lab").wait_for()
            assert _accessibility_issues(page) == []
            confidence = page.locator("#slot-household_has_children-confidence")
            confidence.focus()
            page.keyboard.press("Meta+A" if sys.platform == "darwin" else "Control+A")
            page.keyboard.type("0.60")
            assert confidence.input_value() == "0.60"
            assert page.locator("#durable-progress").get_attribute("aria-live") == "polite"
            page.get_by_label("Display name").focus()
            page.keyboard.type("Keyboard subject")
            page.keyboard.press("Enter")
            page.locator("#subject-result").filter(has_text="Subject saved:").wait_for()
            browser.close()


def test_validation_error_preserves_safe_inputs_and_focuses_the_first_invalid_field(
    pg_store: PostgresStore,
    dsn: str,
    tmp_path: Path,
) -> None:
    with _server(dsn, tmp_path) as (base, _environment, _config_path):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page()
            _login(page, base)
            page.get_by_label("Clone source subject ID").fill("safe-local-value")
            page.get_by_role("button", name="Save subject").click()
            assert page.evaluate("document.activeElement.id") == "display-name"
            assert page.get_by_label("Clone source subject ID").input_value() == "safe-local-value"
            browser.close()


def test_result_history_and_compare_are_keyboard_operable_at_desktop_and_narrow_widths(
    pg_store: PostgresStore,
    dsn: str,
    tmp_path: Path,
) -> None:
    details = _scenario(pg_store, tmp_path)
    left, right = details[EvaluationRunMode.full], details[EvaluationRunMode.replicate]
    comparison = pg_store.compare_runs(
        (left.run.run_id, right.run.run_id), varied_dimension="cache"
    )
    with _server(dsn, tmp_path) as (base, _environment, _config_path):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            page = context.new_page()
            _login(page, base)
            for path, heading in (
                (f"/runs/{left.run.run_id}", "Evaluation result"),
                ("/history", "History"),
                (f"/compare/{comparison.comparison_id}", "Compare runs"),
            ):
                page.goto(base + path)
                page.get_by_role("heading", name=heading, exact=True).wait_for()
                assert _accessibility_issues(page) == [], path
                page.keyboard.press("Tab")
                assert page.evaluate("document.activeElement !== document.body")
            page.set_viewport_size({"width": 390, "height": 844})
            page.goto(f"{base}/compare/{comparison.comparison_id}")
            assert page.evaluate(
                "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
            )
            assert (
                page.locator(".comparison-table td").first.evaluate(
                    "node => getComputedStyle(node).display"
                )
                == "block"
            )
            assert _accessibility_issues(page) == []
            browser.close()


def test_phase61_run_lab_uses_two_thirds_workspace_and_one_third_operations_rail_at_desktop(
    pg_store: PostgresStore,
    dsn: str,
    tmp_path: Path,
) -> None:
    del pg_store
    with _server(dsn, tmp_path) as (base, _environment, _config_path):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1728, "height": 1117})
            _login(page, base)
            workspace = page.locator(".run-workspace").bounding_box()
            rail = page.locator(".operations-rail").bounding_box()
            assert workspace is not None and rail is not None
            assert 0.62 <= workspace["width"] / 1728 <= 0.66
            assert 0.34 <= rail["width"] / 1728 <= 0.38
            assert page.locator("[data-slot]").count() == 15
            assert page.locator("#system-rail-content").is_visible()
            assert page.locator("#history-rail-content").is_visible()
            browser.close()


def test_phase61_periodic_refresh_preserves_focus_dirty_values_and_current_preflight(
    pg_store: PostgresStore,
    dsn: str,
    tmp_path: Path,
) -> None:
    del pg_store
    with _server(dsn, tmp_path) as (base, _environment, _config_path):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1728, "height": 1117})
            _login(page, base)
            page.get_by_label("Display name").fill("Phase 6.1 refresh subject")
            page.get_by_role("button", name="Save subject").click()
            page.locator("#subject-result").filter(has_text="Subject saved:").wait_for()
            page.get_by_label("Name", exact=True).fill("Casey Refresh")
            page.get_by_label("Municipality or region").fill("Alderbrook")
            page.get_by_label("Age band").fill("adult")
            page.get_by_role("button", name="Save revision").click()
            page.locator("#revision-result").filter(has_text="Revision 1 saved:").wait_for()
            page.get_by_role("button", name="Build exact preflight").click()
            page.locator("#preflight-detail").wait_for(state="visible")
            dirty = page.get_by_label("Clone source subject ID")
            dirty.fill("safe-unsaved-local-value")
            dirty.focus()
            page.wait_for_timeout(5_500)
            assert page.evaluate("document.activeElement.id") == "clone-subject-id"
            assert dirty.input_value() == "safe-unsaved-local-value"
            assert page.locator("#dirty-indicator").is_visible()
            assert page.locator("#preflight-detail").is_visible()
            assert "exact preflight" in page.locator("#preflight-detail").inner_text().lower()
            browser.close()


def test_phase61_dense_console_is_keyboard_operable_at_desktop_and_narrow_widths(
    pg_store: PostgresStore,
    dsn: str,
    tmp_path: Path,
) -> None:
    del pg_store
    with _server(dsn, tmp_path) as (base, _environment, _config_path):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1728, "height": 1117})
            _login(page, base)
            page.get_by_label("New").focus()
            page.keyboard.press("ArrowRight")
            assert page.get_by_label("Clone seed").is_checked()
            page.keyboard.press("ArrowLeft")
            assert page.get_by_label("New").is_checked()
            page.get_by_label("Display name").focus()
            page.keyboard.type("Keyboard dense console")
            page.keyboard.press("Enter")
            page.locator("#subject-result").filter(has_text="Subject saved:").wait_for()
            page.set_viewport_size({"width": 390, "height": 844})
            page.reload()
            page.get_by_role("heading", name="Run Lab").wait_for()
            page.keyboard.press("Tab")
            assert page.evaluate("document.activeElement !== document.body")
            assert _accessibility_issues(page) == []
            browser.close()


def test_phase61_dense_console_has_no_document_overflow_at_supported_breakpoints(
    pg_store: PostgresStore,
    dsn: str,
    tmp_path: Path,
) -> None:
    del pg_store
    with _server(dsn, tmp_path) as (base, _environment, _config_path):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page()
            for width, height in ((1728, 1117), (1440, 900), (1100, 800), (700, 900), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                if not page.url.startswith(base):
                    _login(page, base)
                else:
                    page.goto(base)
                page.get_by_role("heading", name="Run Lab").wait_for()
                assert page.evaluate(
                    "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
                ), width
            browser.close()


def test_phase61_composite_page_makes_no_external_asset_or_provider_probe_requests(
    pg_store: PostgresStore,
    dsn: str,
    tmp_path: Path,
) -> None:
    del pg_store
    with _server(dsn, tmp_path) as (base, _environment, _config_path):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1728, "height": 1117})
            requests: list[str] = []
            page.on("request", lambda request: requests.append(request.url))
            _login(page, base)
            page.wait_for_timeout(5_500)
            assert requests
            assert all(url.startswith(base) for url in requests), requests
            assert not any(
                marker in url.lower()
                for url in requests
                for marker in ("fonts.", "googleapis", "cdn", "analytics", "provider")
            )
            browser.close()
